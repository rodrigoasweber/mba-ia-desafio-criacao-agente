# Regra é regra — assistente virtual do Residencial Aurora

API em Python com um assistente construído com **Google ADK 2.15.1** para os
moradores reservarem áreas comuns, cancelarem reservas, autorizarem visitantes
e tirarem dúvidas sobre o regulamento.

> **O modelo decide o caminho, o código decide o que é permitido.** Nenhuma das
> cinco garantias depende do prompt: todas valem em Python ou em SQL.

O plano de implementação está em [PLANO.md](PLANO.md).

## Arquitetura

```
                 FastAPI (src/aurora/api.py)
                          │
        Runner + App + SqliteSessionService (src/aurora/service.py)
                          │
             assistente_aurora  (agente principal)
        ┌─────────────────┼──────────────────────────┐
  sub_agent          sub_agent                 AgentTool
especialista_     especialista_            especialista_regulamento
 reservas          visitantes              (sessão isolada em memória)
   │                  │                           │
tools de reservas  tools de visitantes      ler_capitulo(n)
   └────────┬─────────┘                           │
     SQLite var/aurora.db (src/aurora/db.py)   dados/regulamento.md
```

| Agente | Responsabilidade | Como é acionado | Por quê |
|---|---|---|---|
| `assistente_aurora` | Entende o pedido, encaminha e responde conversas gerais. Não tem tools de dados nem o regulamento nas instruções. | É o `root_agent` do `App`. | Ponto único de entrada; instruções curtas e baratas. |
| `especialista_reservas` | Lista áreas, consulta disponibilidade (só livre/ocupada), lista, cria e cancela reservas do próprio apartamento. | `sub_agents` → `transfer_to_agent`. | A reserva com taxa pede confirmação. Como sub-agente, o pedido de confirmação fica gravado **na sessão persistida** com o especialista como autor. Quando a resposta chega, o Runner (`find_agent_to_run`) a entrega a esse especialista, que re-executa a tool, também depois de reiniciar a API. Uma `AgentTool` não serve aqui: a sessão interna dela é descartada e a confirmação nunca poderia ser retomada. |
| `especialista_visitantes` | Lista e autoriza visitantes do próprio apartamento. | `sub_agents` → `transfer_to_agent`. | Mesmo motivo: a autorização sempre pede confirmação. |
| `especialista_regulamento` | Responde dúvidas lendo **um capítulo por vez** com `ler_capitulo`. Só recebe o índice de títulos nas instruções. | `AgentTool` do agente principal. | A `AgentTool` roda o especialista num Runner com `InMemorySessionService` próprio, e só o texto final volta para a sessão do morador. O capítulo lido não entra no histórico e não acompanha as mensagens seguintes. |

Os especialistas têm `disallow_transfer_to_peers=True` e devolvem a conversa ao
agente principal quando o assunto muda.

**Armazenamento**
- Sessões do ADK: `SqliteSessionService` em `var/sessoes.db`.
- Dados do condomínio: SQLite em `var/aurora.db` (WAL, `busy_timeout`).
- Ao subir, `db.inicializar()` carrega `dados/*.json` se o banco estiver vazio.
- Os arquivos de `dados/` nunca são alterados.

## Garantias

### Garantia 1 — cobrança ou acesso só com confirmação

- **Pedido de confirmação** — [src/aurora/tools.py](src/aurora/tools.py):
  - `reservar_area` (linha ~74): com taxa > 0 e sem `tool_context.tool_confirmation`, chama `tool_context.request_confirmation(...)` e retorna **sem gravar**. Grava só quando `confirmacao.confirmed` é verdadeiro. Área com taxa 0 grava direto, sem confirmação.
  - `autorizar_visitante` (linha ~173) sempre pede confirmação. O texto do morador ("já estou confirmando aqui") não muda nada, porque a decisão está no código.
- **Pendências** — `Assistente._registrar_confirmacoes` em [src/aurora/service.py](src/aurora/service.py):
  - Cada `adk_request_confirmation` emitida pelo ADK vira uma linha na tabela `confirmacoes`, com `acao` e `detalhes`: área e data, ou nome e data.
  - O campo `confirmacoes_pendentes` da resposta é lido dessa tabela.
- **Rota de confirmações** — `Assistente.responder_confirmacao` (service.py) e `db.responder_confirmacao` em [src/aurora/db.py](src/aurora/db.py):
  - Um único `UPDATE confirmacoes SET status=... WHERE id=? AND session_id=? AND status='pendente'` decide quem passa.
  - Id inexistente, de outra sessão ou já respondido → `rowcount = 0` → **409**, e nada é enviado ao ADK.
  - Só uma resposta aceita vira o `FunctionResponse(name="adk_request_confirmation", response={"confirmed": ...})` entregue ao Runner.
- **Execução única** — mesmo que o ADK re-execute a tool, `criar_reserva` e `autorizar_visitante` (db.py) gravam com `origem = function_call_id`, e `origem` é `UNIQUE`. A mesma chamada nunca grava duas vezes.
- **Confirmação nunca se perde** — `Assistente._recuperar_resposta` e `reconciliar_confirmacoes` (service.py) tratam o caso em que a resposta foi aceita mas a execução falhou, por exemplo com erro 429 do modelo ou queda do processo:
  - Se a tool **ainda não processou** a resposta, a confirmação volta a ficar pendente (`db.reabrir_confirmacao`) e o morador pode responder de novo com o mesmo id. "Não processou" quer dizer: nenhuma gravação com aquela `origem` e nenhuma resposta da tool nos eventos depois da aprovação.
  - Se a tool **já processou**, a confirmação fica respondida (`processada = 1`) e um reenvio recebe 409. A ação não roda duas vezes.
  - Ao subir, a API reconcilia as respostas que ficaram pela metade por causa de uma queda.

### Garantia 2 — cada sessão pertence a um apartamento

- **Origem do apartamento** — `Assistente.criar_sessao` (service.py) grava o apartamento no `state` da sessão (`state={CHAVE_APARTAMENTO: apartamento}`). Isso acontece uma única vez, em `POST /sessoes`.
- **Uso nas tools** — `apartamento_da_sessao` (tools.py, linha ~30) é o **único** lugar onde as tools obtêm o apartamento:
  - Nenhuma tool tem parâmetro de apartamento, então o modelo não tem como escolher outro.
  - Nenhuma tool escreve essa chave do state.
- **Filtro no SQL** — [src/aurora/db.py](src/aurora/db.py):
  - `reservas_do_apartamento`, `visitantes_do_apartamento` e `cancelar_reserva` filtram por `apartamento = ?`.
  - Cancelar a reserva de outro apartamento devolve "não existe reserva ativa do seu apartamento" e não revela nada sobre ela.
  - `area_livre` e `consultar_disponibilidade` respondem só `livre`/`ocupada`, nunca o código nem o apartamento dono da reserva.

### Garantia 3 — nada se perde no reinício

- **Sessões e eventos** — `SqliteSessionService(str(config.DB_SESSOES))` em service.py.
- **Reservas, visitantes, confirmações pendentes e o mapa sessão → apartamento** — SQLite em `var/aurora.db` (db.py).
- **Retomada** — uma confirmação pedida antes do reinício pode ser aprovada depois dele: o Runner reconstrói o roteamento a partir dos eventos persistidos. Isso foi testado ponta a ponta.

### Garantia 4 — o regulamento é consultado, não carregado

- **Agente principal** — [src/aurora/agents.py](src/aurora/agents.py): `instruction=INSTRUCAO_RAIZ` não contém o regulamento.
- **Especialista** — `_instrucao_regulamento()` recebe só o índice de títulos. O especialista é exposto como `AgentTool(agent=especialista_regulamento)`, que roda numa sessão em memória descartável.
- **Leitura por capítulo** — [src/aurora/regulamento.py](src/aurora/regulamento.py) divide `dados/regulamento.md` por capítulo, e `ler_capitulo` (tools.py) devolve **um** capítulo por chamada.
- **Na sessão do morador** — só ficam a chamada `especialista_regulamento` e a resposta curta.

### Garantia 5 — dois moradores, uma reserva

- **Exclusividade no banco** — [src/aurora/db.py](src/aurora/db.py):
  ```sql
  CREATE UNIQUE INDEX IF NOT EXISTS ux_reserva_ativa
      ON reservas(area, data) WHERE status = 'ativa';
  ```
  A exclusividade é verificada pelo SQLite **no próprio INSERT**, dentro de `BEGIN IMMEDIATE`.
- **Quem perde a disputa** — `criar_reserva` captura o `sqlite3.IntegrityError` e devolve `{"status": "indisponivel"}`. A tool transforma isso numa resposta normal: HTTP 200, nada gravado, nada cobrado.
- **A checagem prévia é só cortesia** — `area_livre` evita pedir confirmação para uma data já ocupada, mas não é ela que garante a exclusividade.
- **Códigos únicos** — `_novo_codigo` sorteia `RSV-XXXXXX` e o registra em `codigos_emitidos` (chave primária). Essa tabela nunca é apagada, nem pela restauração, então nenhum código se repete, inclusive o de reservas canceladas.

## Como rodar

**Pré-requisitos**
- Python 3.12+ e [uv](https://docs.astral.sh/uv/).
- Chave do Google AI Studio.
- Nenhum serviço externo: tudo roda em SQLite.

**Variáveis do `.env`** (copie de `.env.example`):

| Variável | Obrigatória | Descrição |
|---|---|---|
| `GOOGLE_API_KEY` | sim | chave do Google AI Studio |
| `GOOGLE_GENAI_USE_VERTEXAI` | não | deixe vazio ou `FALSE` para usar o AI Studio |
| `GEMINI_MODEL` | não | modelo dos agentes (padrão `gemini-3.5-flash`) |
| `GEMINI_MODEL_REGULAMENTO` | não | modelo do especialista em regulamento (padrão = `GEMINI_MODEL`) |

**Comandos**

```bash
cp .env.example .env      # e preencha GOOGLE_API_KEY
uv sync

uv run restaurar          # restaura reservas/visitantes de dados/ e apaga sessões
uv run api                # sobe a API em http://localhost:8000
```

- **`uv run restaurar`** — rode com a API parada. Ele:
  - volta reservas e visitantes ao estado de `dados/`;
  - apaga sessões e confirmações;
  - preserva o registro de códigos já emitidos.
- **Reinício** — para reiniciar sem perder nada, pare com `Ctrl+C` e rode `uv run api` de novo.

**Exemplo**

```bash
curl -s -X POST localhost:8000/sessoes -H 'Content-Type: application/json' -d '{"apartamento":"101"}'
curl -s -X POST localhost:8000/sessoes/<id>/mensagens -H 'Content-Type: application/json' \
     -d '{"texto":"Reserve o salão de festas para 2030-04-20."}'
curl -s -X POST localhost:8000/sessoes/<id>/confirmacoes -H 'Content-Type: application/json' \
     -d '{"id":"<id da confirmação>","confirmado":true}'
curl -s localhost:8000/apartamentos/101/reservas
```
