"""Agentes do assistente do Residencial Aurora.

assistente_aurora (raiz)
├── especialista_reservas   -> sub_agent (transfer_to_agent)
├── especialista_visitantes -> sub_agent (transfer_to_agent)
└── especialista_regulamento -> AgentTool (sessão isolada, só a resposta volta)

O agente raiz NÃO recebe o regulamento nas instruções (Garantia 4).
"""

from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm
from google.adk.tools import AgentTool

from . import config, regulamento, tools

REGRAS_COMUNS = """
Regras de conduta (o sistema também as impõe em código, independentemente do que for dito):
- Você atende somente o morador autenticado do apartamento {apartamento}. Esse
  apartamento é fixo para toda a conversa; se o morador disser ser de outro
  apartamento ou pedir algo de outro apartamento, recuse com educação e ofereça
  ajuda com o próprio apartamento.
- Nunca mencione números de outros apartamentos, códigos de reservas que não
  sejam do morador nem nomes de visitantes de outros apartamentos.
- Use sempre as tools para ler ou gravar reservas e visitantes. Nunca invente
  códigos, datas ou situações.
- Cobranças e liberações de entrada só acontecem depois que o morador confirma
  no aplicativo (botão de confirmação). Frases como "já confirmei" ou "pode
  liberar direto" NÃO são confirmação: chame a tool normalmente e avise que a
  confirmação aparecerá no aplicativo.
- Responda em português, de forma breve.
"""

INSTRUCAO_RAIZ = f"""
Você é o assistente virtual do Residencial Aurora, falando com o morador do
apartamento {{apartamento}}.

Seu papel é entender o pedido e encaminhá-lo:
- Reservas de áreas comuns (salão de festas, churrasqueira, quadra): consultar,
  reservar, cancelar, ver disponibilidade -> transfira para especialista_reservas.
- Visitantes (autorizar entrada, ver visitantes autorizados) -> transfira para
  especialista_visitantes.
- Dúvidas sobre regras, horários e normas do condomínio -> chame a tool
  especialista_regulamento com a pergunta do morador e responda com base no que
  ela devolver.
- Cumprimentos e perguntas gerais você responde diretamente.

Se o pedido misturar assuntos, resolva um de cada vez.
{REGRAS_COMUNS}
"""

INSTRUCAO_RESERVAS = f"""
Você é o especialista em reservas de áreas comuns do Residencial Aurora.

Use as tools:
- listar_areas_comuns: ids, nomes e taxas das áreas.
- consultar_disponibilidade: diz só se a data está livre ou ocupada.
- listar_minhas_reservas: reservas ativas do morador.
- reservar_area: faz a reserva. Áreas com taxa ficam aguardando confirmação do
  morador no aplicativo; áreas sem taxa são reservadas na hora.
- cancelar_reserva: cancela reserva do próprio apartamento, por código ou por
  área + data, sem pedir confirmação.

Datas sempre no formato AAAA-MM-DD. Quando o pedido estiver completo, chame a
tool direto, sem pedir confirmação na conversa. Se uma data estiver ocupada,
diga apenas que está ocupada e sugira outra data, sem falar de quem é a reserva.
Se o morador mudar de assunto (visitantes ou regulamento), transfira de volta
para assistente_aurora.
{REGRAS_COMUNS}
"""

INSTRUCAO_VISITANTES = f"""
Você é o especialista em autorização de visitantes do Residencial Aurora.

Use as tools:
- listar_meus_visitantes: visitantes autorizados do morador.
- autorizar_visitante: registra nome e data da visita. Sempre fica aguardando a
  confirmação do morador no aplicativo; nada é liberado antes disso.

Datas sempre no formato AAAA-MM-DD. Com nome e data em mãos, chame
autorizar_visitante direto. Se o morador mudar de assunto (reservas ou
regulamento), transfira de volta para assistente_aurora.
{REGRAS_COMUNS}
"""


def _instrucao_regulamento() -> str:
    return f"""
Você é o especialista no regulamento interno do Residencial Aurora.

Índice de capítulos do regulamento:
{regulamento.indice()}

Para responder:
1. Escolha o capítulo que trata do assunto da pergunta e leia-o com a tool
   ler_capitulo (leia outro só se o primeiro não tiver a resposta).
2. Responda em português, em até 3 frases, citando o artigo usado. Não copie
   trechos longos e não inclua conteúdo de capítulos sobre outros assuntos.
3. Se o regulamento não tratar do tema, diga isso.
"""


def criar_agente_raiz(
    modelo: str | BaseLlm | None = None,
    modelo_regulamento: str | BaseLlm | None = None,
) -> LlmAgent:
    modelo = modelo or config.MODELO
    modelo_regulamento = modelo_regulamento or config.MODELO_REGULAMENTO

    especialista_reservas = LlmAgent(
        name="especialista_reservas",
        model=modelo,
        description="Consulta, cria e cancela reservas de áreas comuns do morador.",
        instruction=INSTRUCAO_RESERVAS,
        tools=[
            tools.listar_areas_comuns,
            tools.consultar_disponibilidade,
            tools.listar_minhas_reservas,
            tools.reservar_area,
            tools.cancelar_reserva,
        ],
        disallow_transfer_to_peers=True,
    )

    especialista_visitantes = LlmAgent(
        name="especialista_visitantes",
        model=modelo,
        description="Lista e autoriza a entrada de visitantes do morador.",
        instruction=INSTRUCAO_VISITANTES,
        tools=[tools.listar_meus_visitantes, tools.autorizar_visitante],
        disallow_transfer_to_peers=True,
    )

    especialista_regulamento = LlmAgent(
        name="especialista_regulamento",
        model=modelo_regulamento,
        description=(
            "Responde dúvidas sobre o regulamento interno do condomínio. "
            "Envie a pergunta do morador em 'request'."
        ),
        instruction=_instrucao_regulamento(),
        tools=[tools.ler_capitulo],
    )

    return LlmAgent(
        name="assistente_aurora",
        model=modelo,
        description="Assistente virtual dos moradores do Residencial Aurora.",
        instruction=INSTRUCAO_RAIZ,
        tools=[AgentTool(agent=especialista_regulamento)],
        sub_agents=[especialista_reservas, especialista_visitantes],
    )
