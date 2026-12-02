"""Execução do assistente: Runner + App + sessão persistida + confirmações."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from google.adk.agents import BaseAgent
from google.adk.apps import App
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import Session
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from . import config, db
from .agents import criar_agente_raiz
from .tools import CHAVE_APARTAMENTO

logger = logging.getLogger(__name__)

# Nome da function call que o ADK emite quando uma tool pede confirmação.
REQUEST_CONFIRMATION = "adk_request_confirmation"


class Assistente:
    def __init__(self, agente: BaseAgent | None = None) -> None:
        config.VAR_DIR.mkdir(parents=True, exist_ok=True)
        self.session_service = SqliteSessionService(str(config.DB_SESSOES))
        self.app = App(name=config.APP_NAME, root_agent=agente or criar_agente_raiz())
        self.runner = Runner(app=self.app, session_service=self.session_service)
        # Uma execução por vez em cada sessão (sessões diferentes rodam em paralelo).
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def fechar(self) -> None:
        await self.runner.close()

    # ------------------------------------------------------------------ sessões

    async def criar_sessao(self, apartamento: str) -> str:
        user_id = f"apto-{apartamento}"
        # Garantia 2: o apartamento entra no state UMA vez, aqui, pela API.
        sessao = await self.session_service.create_session(
            app_name=config.APP_NAME,
            user_id=user_id,
            state={CHAVE_APARTAMENTO: apartamento},
        )
        db.registrar_sessao(sessao.id, user_id, apartamento)
        return sessao.id

    async def obter_sessao(self, session_id: str) -> Session | None:
        registro = db.obter_sessao(session_id)
        if registro is None:
            return None
        return await self.session_service.get_session(
            app_name=config.APP_NAME, user_id=registro["user_id"], session_id=session_id
        )

    async def eventos(self, session_id: str) -> list[dict[str, Any]] | None:
        sessao = await self.obter_sessao(session_id)
        if sessao is None:
            return None
        return [
            e.model_dump(mode="json", by_alias=True, exclude_none=True)
            for e in sessao.events
        ]

    # ------------------------------------------------------------------ execução

    async def enviar_texto(self, session_id: str, texto: str) -> dict[str, Any]:
        mensagem = types.Content(role="user", parts=[types.Part.from_text(text=texto)])
        return await self._executar(session_id, mensagem)

    async def responder_confirmacao(
        self, session_id: str, confirmacao_id: str, confirmado: bool
    ) -> dict[str, Any] | None:
        """Devolve None quando não há confirmação pendente com esse id (-> 409)."""
        async with self._locks[session_id]:
            # Transição atômica no banco: só UMA resposta passa por confirmação.
            if not db.responder_confirmacao(confirmacao_id, session_id, confirmado):
                return None
            # A resposta chega ao ADK como FunctionResponse do usuário para a
            # chamada adk_request_confirmation; o Runner a entrega ao agente que
            # pediu a confirmação, que re-executa a tool com tool_confirmation.
            mensagem = types.Content(
                role="user",
                parts=[types.Part(function_response=types.FunctionResponse(
                    id=confirmacao_id,
                    name=REQUEST_CONFIRMATION,
                    response={"confirmed": bool(confirmado)},
                ))],
            )
            try:
                resultado = await self._executar_sem_lock(session_id, mensagem)
            except BaseException:
                # Inclui CancelledError (cliente caiu, Ctrl+C no meio da execução).
                await self._recuperar_resposta(session_id, confirmacao_id)
                raise
            db.marcar_processada(confirmacao_id)
            return resultado

    # ------------------------------------------------- confirmação perdida

    async def _tool_processou(self, session_id: str, confirmacao_id: str) -> bool:
        """A tool original já recebeu a resposta do morador?

        Sim se (a) já gravou algo com origem = id da chamada original, ou
        (b) há uma resposta dessa chamada nos eventos DEPOIS da resposta de
        confirmação enviada pelo usuário (antes dela só existe o placeholder
        "requires confirmation").
        """
        original = db.chamada_original(confirmacao_id)
        if db.gravou_com_origem(original):
            return True
        sessao = await self.obter_sessao(session_id)
        if sessao is None or not original:
            return False
        respondida = False
        for evento in sessao.events:
            respostas = evento.get_function_responses()
            if evento.author == "user":
                if any(r.id == confirmacao_id for r in respostas):
                    respondida = True
            elif respondida and any(r.id == original for r in respostas):
                return True
        return False

    async def _recuperar_resposta(self, session_id: str, confirmacao_id: str) -> None:
        try:
            if await self._tool_processou(session_id, confirmacao_id):
                db.marcar_processada(confirmacao_id)
            elif db.reabrir_confirmacao(confirmacao_id, session_id):
                logger.warning(
                    "Execução falhou antes de processar a confirmação %s; ela "
                    "voltou a ficar pendente.", confirmacao_id,
                )
        except Exception:  # a recuperação nunca deve mascarar o erro original
            logger.exception("Falha ao recuperar a confirmação %s", confirmacao_id)

    async def reconciliar_confirmacoes(self) -> None:
        """Na subida da API: trata respostas interrompidas por queda do processo."""
        for c in db.respostas_nao_processadas():
            await self._recuperar_resposta(c["session_id"], c["id"])

    async def _executar(self, session_id: str, mensagem: types.Content) -> dict[str, Any]:
        async with self._locks[session_id]:
            return await self._executar_sem_lock(session_id, mensagem)

    async def _executar_sem_lock(
        self, session_id: str, mensagem: types.Content
    ) -> dict[str, Any]:
        registro = db.obter_sessao(session_id)
        assert registro is not None
        textos: list[str] = []
        async for evento in self.runner.run_async(
            user_id=registro["user_id"], session_id=session_id, new_message=mensagem
        ):
            self._registrar_confirmacoes(session_id, evento)
            textos.extend(self._textos(evento))
        return {
            "resposta": "\n".join(textos).strip(),
            "confirmacoes_pendentes": db.confirmacoes_pendentes(session_id),
        }

    @staticmethod
    def _textos(evento: Event) -> list[str]:
        if evento.author == "user" or evento.partial or not evento.content:
            return []
        return [
            p.text for p in (evento.content.parts or [])
            if p.text and not p.thought
        ]

    @staticmethod
    def _registrar_confirmacoes(session_id: str, evento: Event) -> None:
        """Toda adk_request_confirmation emitida vira uma pendência da sessão."""
        for chamada in evento.get_function_calls():
            if chamada.name != REQUEST_CONFIRMATION or not chamada.id:
                continue
            args = chamada.args or {}
            original = args.get("originalFunctionCall") or {}
            payload = (args.get("toolConfirmation") or {}).get("payload") or {}
            acao = payload.get("acao") or original.get("name") or "acao"
            detalhes = payload.get("detalhes") or original.get("args") or {}
            db.registrar_confirmacao(
                chamada.id, session_id, acao, detalhes, original.get("id")
            )
