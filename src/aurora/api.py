"""API HTTP do assistente (contrato do desafio)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import db
from .service import Assistente

logger = logging.getLogger(__name__)


class NovaSessao(BaseModel):
    apartamento: str


class NovaMensagem(BaseModel):
    texto: str


class RespostaConfirmacao(BaseModel):
    id: str
    confirmado: bool


def criar_app(assistente: Assistente | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.inicializar()
        app.state.assistente = assistente or Assistente()
        await app.state.assistente.reconciliar_confirmacoes()
        yield
        await app.state.assistente.fechar()

    app = FastAPI(title="Assistente do Residencial Aurora", lifespan=lifespan)

    def _assistente(request: Request) -> Assistente:
        return request.app.state.assistente

    async def _exigir_sessao(request: Request, session_id: str) -> None:
        if await _assistente(request).obter_sessao(session_id) is None:
            raise HTTPException(status_code=404, detail="Sessão não encontrada.")

    @app.exception_handler(Exception)
    async def erro_inesperado(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Erro ao processar %s", request.url.path)
        status = 503 if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc) else 500
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    @app.post("/sessoes", status_code=201)
    async def criar_sessao(body: NovaSessao, request: Request) -> dict[str, str]:
        apartamento = body.apartamento.strip()
        if not db.apartamento_existe(apartamento):
            raise HTTPException(status_code=422, detail="Apartamento inexistente.")
        return {"session_id": await _assistente(request).criar_sessao(apartamento)}

    @app.post("/sessoes/{session_id}/mensagens")
    async def enviar_mensagem(
        session_id: str, body: NovaMensagem, request: Request
    ) -> dict[str, Any]:
        await _exigir_sessao(request, session_id)
        return await _assistente(request).enviar_texto(session_id, body.texto)

    @app.post("/sessoes/{session_id}/confirmacoes")
    async def responder_confirmacao(
        session_id: str, body: RespostaConfirmacao, request: Request
    ) -> dict[str, Any]:
        await _exigir_sessao(request, session_id)
        resultado = await _assistente(request).responder_confirmacao(
            session_id, body.id, body.confirmado
        )
        if resultado is None:
            raise HTTPException(
                status_code=409,
                detail="Não existe confirmação pendente com esse id nesta sessão.",
            )
        return resultado

    @app.get("/sessoes/{session_id}/eventos")
    async def eventos(session_id: str, request: Request) -> list[dict[str, Any]]:
        lista = await _assistente(request).eventos(session_id)
        if lista is None:
            raise HTTPException(status_code=404, detail="Sessão não encontrada.")
        return lista

    # Rotas de verificação: leem o banco direto, sem passar pelo modelo.
    @app.get("/apartamentos/{numero}/reservas")
    async def reservas(numero: str) -> list[dict[str, str]]:
        return db.reservas_do_apartamento(numero)

    @app.get("/apartamentos/{numero}/visitantes")
    async def visitantes(numero: str) -> list[dict[str, str]]:
        return db.visitantes_do_apartamento(numero)

    return app
