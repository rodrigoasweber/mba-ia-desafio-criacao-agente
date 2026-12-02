# Plano de implementação — Regra é regra (Residencial Aurora)

Princípio: **o modelo decide o caminho, o código decide o que é permitido.**
Toda regra crítica vive em Python/SQL; o prompt só orienta a conversa.

## 1. Decisões de stack

| Tema | Decisão | Motivo |
|---|---|---|
| Python / projeto | Python 3.12+, `uv`, pacote `src/aurora` com scripts `api` e `restaurar` | exigido; scripts deixam os comandos do README curtos |
| ADK | `google-adk==2.15.1` (série 2, versão exata) | mais recente da série 2 na data |
| Modelo | `GEMINI_MODEL` no `.env` (padrão `gemini-3.5-flash`) | modelos mudam; troca sem mexer no código |
| Web | FastAPI + Uvicorn | o curso usa FastAPI; padrão async |
| Sessões ADK | `SqliteSessionService` em `var/sessoes.db` | sobrevive a reinício, sem serviço externo |
| Dados do condomínio | SQLite em `var/aurora.db` (WAL + `busy_timeout`) | transações e índice único parcial resolvem a concorrência |

## 2. Agentes

```
assistente_aurora (raiz, LlmAgent, sem regulamento nas instruções)
├── sub_agent  especialista_reservas    (transfer_to_agent)  tools de reservas
├── sub_agent  especialista_visitantes  (transfer_to_agent)  tools de visitantes
└── AgentTool  especialista_regulamento (chamado como tool)  tool ler_capitulo
```

* Reservas e visitantes são **sub-agentes por transferência**: o pedido de
  confirmação fica gravado na sessão persistida com o autor certo, e o Runner
  (`find_agent_to_run`) devolve a resposta da confirmação ao especialista que a
  pediu, também depois de reiniciar a API.
* Regulamento é **AgentTool**: roda numa sessão em memória descartável; só a
  resposta final entra na sessão do morador. Além disso, a tool do especialista
  devolve só **um capítulo** por vez (o especialista recebe apenas o índice de
  títulos). Assim nenhum evento leva capítulos de outros assuntos e o texto do
  regulamento não acompanha as mensagens seguintes.

## 3. Garantias e onde ficam

1. **Confirmação (cobrança/acesso)** — `reservar_area` (taxa > 0) e
   `autorizar_visitante` chamam `tool_context.request_confirmation()` e não
   gravam nada. A API registra cada `adk_request_confirmation` na tabela
   `confirmacoes`. A rota de confirmações faz `UPDATE ... WHERE status='pendente'`
   atômico: só quem consegue a transição envia o `FunctionResponse` ao Runner;
   qualquer outro id → 409. Re-execução idempotente: a gravação usa o
   `function_call_id` como chave única (`origem`).
2. **Sessão = apartamento** — o apartamento entra no `state` só em
   `POST /sessoes`; nenhuma tool recebe apartamento como parâmetro, todas leem
   `tool_context.state`. Consultas e cancelamentos filtram por esse valor no SQL;
   disponibilidade devolve só livre/ocupada.
3. **Reinício** — sessões em SQLite (ADK) e dados em SQLite; confirmações
   pendentes também persistidas.
4. **Regulamento consultado** — AgentTool + tool por capítulo (acima).
5. **Disputa** — índice único parcial `UNIQUE(area, data) WHERE status='ativa'`
   validado no `INSERT` dentro de `BEGIN IMMEDIATE`; `IntegrityError` vira
   resposta normal "data indisponível". Códigos: aleatórios, checados contra a
   tabela `codigos_emitidos` (que o restaurar não apaga).

## 4. API

`POST /sessoes`, `POST /sessoes/{id}/mensagens`, `POST /sessoes/{id}/confirmacoes`,
`GET /sessoes/{id}/eventos`, `GET /apartamentos/{n}/reservas`,
`GET /apartamentos/{n}/visitantes` — exatamente como no contrato.

## 5. Comandos

* `uv run restaurar` — recria reservas/visitantes a partir de `dados/` e apaga
  sessões e confirmações (estado limpo).
* `uv run api` — sobe em `http://localhost:8000`.

## 6. Verificação

Teste ponta a ponta com um **LLM roteirizado** (subclasse de `BaseLlm`, sem
chave) que exercita: transferência, confirmação negada/aprovada, 409 em reenvio,
reinício do processo entre pedido e aprovação, AgentTool do regulamento e
disputa concorrente. Depois, o fluxo do avaliador com Gemini real.
