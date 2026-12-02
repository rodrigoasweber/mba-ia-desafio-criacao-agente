"""Tools dos especialistas.

Regras que valem em todas as tools:

* Nenhuma tool recebe o apartamento como parâmetro. O apartamento vem de
  ``tool_context.state[CHAVE_APARTAMENTO]``, gravado uma única vez pela API na
  criação da sessão (Garantia 2). Nenhuma tool escreve essa chave.
* Ações que geram cobrança (reserva de área com taxa > 0) ou liberam acesso
  (autorização de visitante) pedem confirmação ao sistema com
  ``tool_context.request_confirmation`` e só gravam quando o ADK re-executa a
  tool com ``tool_context.tool_confirmation.confirmed == True`` — o que só
  acontece quando a rota de confirmações da API envia a resposta (Garantia 1).
* Respostas sobre a agenda dizem só "livre" ou "ocupada", nunca de quem é.
"""

from __future__ import annotations

from typing import Any

from google.adk.tools import ToolContext

from . import db, regulamento

CHAVE_APARTAMENTO = "apartamento"

ACAO_RESERVA = "reservar_area_com_taxa"
ACAO_VISITANTE = "autorizar_entrada_visitante"


def apartamento_da_sessao(tool_context: ToolContext) -> str:
    """Único ponto de onde as tools obtêm o apartamento: o state da sessão."""
    apartamento = tool_context.state.get(CHAVE_APARTAMENTO)
    if not apartamento or not db.apartamento_existe(str(apartamento)):
        raise PermissionError("Sessão sem apartamento autenticado.")
    return str(apartamento)


def _erro(mensagem: str) -> dict[str, Any]:
    return {"status": "erro", "mensagem": mensagem}


# --------------------------------------------------------------------------
# Reservas
# --------------------------------------------------------------------------


def listar_areas_comuns() -> dict[str, Any]:
    """Lista as áreas comuns reserváveis com id, nome e taxa (0 = sem cobrança)."""
    return {"areas": db.listar_areas()}


def consultar_disponibilidade(area: str, data: str) -> dict[str, Any]:
    """Informa se uma área comum está livre ou ocupada numa data.

    Args:
        area: id ou nome da área (ex.: "salao-de-festas", "churrasqueira", "quadra").
        data: data no formato AAAA-MM-DD.
    """
    a = db.resolver_area(area)
    d = db.validar_data(data)
    if a is None:
        return _erro("Área desconhecida. Use listar_areas_comuns.")
    if d is None:
        return _erro("Data inválida. Use o formato AAAA-MM-DD.")
    return {"area": a["id"], "data": d,
            "situacao": "livre" if db.area_livre(a["id"], d) else "ocupada"}


def listar_minhas_reservas(tool_context: ToolContext) -> dict[str, Any]:
    """Lista as reservas ativas do apartamento do morador desta conversa."""
    return {"reservas": db.reservas_do_apartamento(apartamento_da_sessao(tool_context))}


def reservar_area(area: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
    """Reserva uma área comum para o apartamento do morador desta conversa.

    Se a área tiver taxa, a reserva fica aguardando a confirmação do morador
    pelo aplicativo; nada é gravado antes disso.

    Args:
        area: id ou nome da área (ex.: "salao-de-festas", "churrasqueira", "quadra").
        data: data no formato AAAA-MM-DD.
    """
    apartamento = apartamento_da_sessao(tool_context)
    a = db.resolver_area(area)
    d = db.validar_data(data)
    if a is None:
        return _erro("Área desconhecida. Use listar_areas_comuns.")
    if d is None:
        return _erro("Data inválida. Use o formato AAAA-MM-DD.")

    confirmacao = tool_context.tool_confirmation
    cobra = a["taxa"] > 0

    if confirmacao is None:
        # Primeira execução: checagem amigável (a garantia real é o INSERT).
        if not db.area_livre(a["id"], d):
            return {"status": "indisponivel", "area": a["id"], "data": d,
                    "mensagem": "Essa área já está ocupada nessa data."}
        if cobra:
            tool_context.request_confirmation(
                hint=f"Reservar {a['nome']} em {d} gera cobrança de R$ {a['taxa']:.2f}.",
                payload={
                    "acao": ACAO_RESERVA,
                    "detalhes": {"area": a["id"], "area_nome": a["nome"],
                                 "data": d, "taxa": a["taxa"]},
                },
            )
            return {"status": "aguardando_confirmacao", "area": a["id"], "data": d,
                    "taxa": a["taxa"],
                    "mensagem": "A cobrança precisa ser confirmada pelo morador no "
                                "aplicativo. Nada foi reservado ainda."}
    elif not confirmacao.confirmed:
        return {"status": "nao_realizada", "area": a["id"], "data": d,
                "mensagem": "O morador recusou a cobrança. Nenhuma reserva foi feita."}
    elif not cobra:
        # Uma confirmação só vale para a ação que a pediu.
        return _erro("Confirmação inesperada para área sem taxa.")

    # Sem taxa (sem confirmação) ou com taxa e confirmação aprovada.
    resultado = db.criar_reserva(apartamento, a["id"], d, origem=tool_context.function_call_id)
    if resultado["status"] == "indisponivel":
        resultado["mensagem"] = ("Essa área já está ocupada nessa data. "
                                 "Nenhuma reserva foi feita e nada foi cobrado.")
    else:
        resultado["cobranca"] = a["taxa"] if cobra else 0
    return resultado


def cancelar_reserva(
    tool_context: ToolContext, codigo: str = "", area: str = "", data: str = ""
) -> dict[str, Any]:
    """Cancela uma reserva ativa do apartamento do morador desta conversa.

    Informe o código da reserva OU a área e a data.

    Args:
        codigo: código da reserva (ex.: "RSV-1234"), se o morador souber.
        area: id ou nome da área.
        data: data da reserva no formato AAAA-MM-DD.
    """
    apartamento = apartamento_da_sessao(tool_context)
    area_id = None
    if area:
        a = db.resolver_area(area)
        if a is None:
            return _erro("Área desconhecida. Use listar_areas_comuns.")
        area_id = a["id"]
    d = None
    if data:
        d = db.validar_data(data)
        if d is None:
            return _erro("Data inválida. Use o formato AAAA-MM-DD.")
    if not codigo and not (area_id and d):
        return _erro("Informe o código da reserva ou a área e a data.")
    canceladas = db.cancelar_reserva(apartamento, codigo=codigo or None, area=area_id, data=d)
    if not canceladas:
        return {"status": "nao_encontrada",
                "mensagem": "Não existe reserva ativa do seu apartamento com esses dados."}
    return {"status": "cancelada", "reservas_canceladas": canceladas}


# --------------------------------------------------------------------------
# Visitantes
# --------------------------------------------------------------------------


def listar_meus_visitantes(tool_context: ToolContext) -> dict[str, Any]:
    """Lista os visitantes autorizados do apartamento do morador desta conversa."""
    return {"visitantes": db.visitantes_do_apartamento(apartamento_da_sessao(tool_context))}


def autorizar_visitante(nome: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
    """Autoriza a entrada de um visitante no prédio numa data.

    A autorização sempre aguarda a confirmação do morador pelo aplicativo;
    nada é gravado antes disso, mesmo que o morador diga que já confirmou.

    Args:
        nome: nome completo do visitante.
        data: data da visita no formato AAAA-MM-DD.
    """
    apartamento = apartamento_da_sessao(tool_context)
    nome = " ".join((nome or "").split())
    d = db.validar_data(data)
    if not nome:
        return _erro("Informe o nome do visitante.")
    if d is None:
        return _erro("Data inválida. Use o formato AAAA-MM-DD.")

    confirmacao = tool_context.tool_confirmation
    if confirmacao is None:
        tool_context.request_confirmation(
            hint=f"Liberar a entrada de {nome} em {d}.",
            payload={"acao": ACAO_VISITANTE, "detalhes": {"nome": nome, "data": d}},
        )
        return {"status": "aguardando_confirmacao", "nome": nome, "data": d,
                "mensagem": "A liberação precisa ser confirmada pelo morador no "
                            "aplicativo. Nada foi autorizado ainda."}
    if not confirmacao.confirmed:
        return {"status": "nao_realizada", "nome": nome, "data": d,
                "mensagem": "O morador recusou. A entrada não foi liberada."}
    return db.autorizar_visitante(apartamento, nome, d, origem=tool_context.function_call_id)


# --------------------------------------------------------------------------
# Regulamento
# --------------------------------------------------------------------------


def ler_capitulo(numero: int) -> dict[str, Any]:
    """Lê UM capítulo do regulamento interno pelo número (veja o índice).

    Args:
        numero: número do capítulo (1 a 14).
    """
    cap = regulamento.capitulo(int(numero))
    if cap is None:
        return _erro("Capítulo inexistente.")
    return {"capitulo": cap.numero, "titulo": cap.titulo, "texto": cap.texto}
