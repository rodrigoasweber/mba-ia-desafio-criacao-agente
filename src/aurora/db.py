"""Armazenamento dos dados do condomínio (SQLite).

Toda regra de negócio que precisa valer "no instante da gravação" mora aqui,
em SQL, e não no prompt:

* ``ux_reserva_ativa`` — índice único parcial: no máximo UMA reserva ativa por
  (área, data). A checagem acontece dentro do próprio INSERT (Garantia 5).
* ``origem`` único — a mesma chamada de tool (function_call_id) nunca grava
  duas vezes, mesmo se o ADK re-executar a tool (idempotência da Garantia 1).
* ``codigos_emitidos`` — todo código já emitido fica registrado para sempre,
  inclusive de reservas canceladas, e o comando de restauração não apaga essa
  tabela: código de reserva nunca se repete.
* Toda consulta e alteração recebe o apartamento já resolvido pela sessão e
  filtra por ele no SQL (Garantia 2).
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any, Iterator

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS areas (
    id   TEXT PRIMARY KEY,
    nome TEXT NOT NULL,
    taxa REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS apartamentos (
    numero  TEXT PRIMARY KEY,
    morador TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservas (
    codigo       TEXT PRIMARY KEY,
    apartamento  TEXT NOT NULL,
    area         TEXT NOT NULL REFERENCES areas(id),
    data         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'ativa'
                 CHECK (status IN ('ativa', 'cancelada')),
    origem       TEXT UNIQUE,
    criada_em    TEXT,
    cancelada_em TEXT
);

-- Garantia 5: exclusividade validada pelo banco no momento do INSERT/UPDATE.
CREATE UNIQUE INDEX IF NOT EXISTS ux_reserva_ativa
    ON reservas(area, data) WHERE status = 'ativa';

CREATE TABLE IF NOT EXISTS codigos_emitidos (
    codigo TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS visitantes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    apartamento TEXT NOT NULL,
    nome        TEXT NOT NULL,
    data        TEXT NOT NULL,
    origem      TEXT UNIQUE,
    criada_em   TEXT
);

CREATE TABLE IF NOT EXISTS sessoes (
    session_id  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    apartamento TEXT NOT NULL,
    criada_em   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS confirmacoes (
    id           TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    acao         TEXT NOT NULL,
    detalhes     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pendente'
                 CHECK (status IN ('pendente', 'aprovada', 'negada')),
    criada_em    TEXT NOT NULL,
    respondida_em TEXT,
    chamada_original TEXT,
    processada   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_confirmacoes_sessao
    ON confirmacoes(session_id, status);
"""


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conectar() -> sqlite3.Connection:
    config.VAR_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        config.DB_DADOS, timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transacao() -> Iterator[sqlite3.Connection]:
    """Transação de escrita: BEGIN IMMEDIATE pega o lock de escrita na hora."""
    conn = conectar()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


@contextmanager
def leitura() -> Iterator[sqlite3.Connection]:
    conn = conectar()
    try:
        yield conn
    finally:
        conn.close()


def inicializar() -> None:
    """Cria as tabelas; se o banco ainda não tem dados, carrega os iniciais."""
    with leitura() as conn:
        conn.executescript(SCHEMA)
        _migrar(conn)
        vazio = conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0] == 0
    if vazio:
        restaurar_dados()


def _migrar(conn: sqlite3.Connection) -> None:
    """Acrescenta colunas novas em bancos criados por versões anteriores."""
    colunas = {r["name"] for r in conn.execute("PRAGMA table_info(confirmacoes)")}
    if "chamada_original" not in colunas:
        conn.execute("ALTER TABLE confirmacoes ADD COLUMN chamada_original TEXT")
    if "processada" not in colunas:
        # Respostas antigas já foram processadas: o default 1 preserva isso.
        conn.execute(
            "ALTER TABLE confirmacoes ADD COLUMN processada INTEGER NOT NULL DEFAULT 1"
        )


def _ler_json(nome: str) -> list[dict[str, Any]]:
    return json.loads((config.DADOS_DIR / nome).read_text(encoding="utf-8"))


def restaurar_dados() -> None:
    """Volta reservas e visitantes ao estado de dados/*.json.

    Também zera sessões e confirmações (estado limpo para um novo fluxo).
    ``codigos_emitidos`` é preservada de propósito: códigos nunca se repetem.
    """
    with leitura() as conn:
        conn.executescript(SCHEMA)
        _migrar(conn)
    with transacao() as conn:
        for tabela in ("reservas", "visitantes", "confirmacoes", "sessoes",
                       "areas", "apartamentos"):
            conn.execute(f"DELETE FROM {tabela}")
        conn.executemany(
            "INSERT INTO areas (id, nome, taxa) VALUES (:id, :nome, :taxa)",
            _ler_json("areas.json"),
        )
        conn.executemany(
            "INSERT INTO apartamentos (numero, morador) VALUES (:numero, :morador)",
            _ler_json("apartamentos.json"),
        )
        for r in _ler_json("reservas.json"):
            conn.execute(
                "INSERT INTO reservas (codigo, apartamento, area, data, criada_em)"
                " VALUES (?, ?, ?, ?, ?)",
                (r["codigo"], r["apartamento"], r["area"], r["data"], _agora()),
            )
            conn.execute(
                "INSERT OR IGNORE INTO codigos_emitidos (codigo) VALUES (?)",
                (r["codigo"],),
            )
        conn.executemany(
            "INSERT INTO visitantes (apartamento, nome, data, criada_em)"
            " VALUES (:apartamento, :nome, :data, :criada_em)",
            [{**v, "criada_em": _agora()} for v in _ler_json("visitantes.json")],
        )


# --------------------------------------------------------------------------
# Validações e normalização
# --------------------------------------------------------------------------


def _slug(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento.lower()).strip("-")


def listar_areas() -> list[dict[str, Any]]:
    with leitura() as conn:
        rows = conn.execute("SELECT id, nome, taxa FROM areas ORDER BY nome").fetchall()
    return [dict(r) for r in rows]


def resolver_area(texto: str) -> dict[str, Any] | None:
    """Aceita o id ('salao-de-festas') ou o nome ('Salão de festas', 'quadra')."""
    alvo = _slug(texto or "")
    if not alvo:
        return None
    areas = listar_areas()
    for a in areas:
        if alvo in (a["id"], _slug(a["nome"])):
            return a
    candidatos = [
        a for a in areas
        if alvo in a["id"] or alvo in _slug(a["nome"]) or a["id"] in alvo
    ]
    return candidatos[0] if len(candidatos) == 1 else None


def validar_data(texto: str) -> str | None:
    try:
        return date.fromisoformat((texto or "").strip()).isoformat()
    except ValueError:
        return None


def apartamento_existe(numero: str) -> bool:
    with leitura() as conn:
        return conn.execute(
            "SELECT 1 FROM apartamentos WHERE numero = ?", (numero,)
        ).fetchone() is not None


# --------------------------------------------------------------------------
# Reservas
# --------------------------------------------------------------------------


def reservas_do_apartamento(apartamento: str) -> list[dict[str, str]]:
    with leitura() as conn:
        rows = conn.execute(
            "SELECT codigo, area, data FROM reservas"
            " WHERE apartamento = ? AND status = 'ativa' ORDER BY data, area",
            (apartamento,),
        ).fetchall()
    return [dict(r) for r in rows]


def area_livre(area: str, data: str) -> bool:
    """Só responde livre/ocupada — nunca de quem é a reserva."""
    with leitura() as conn:
        return conn.execute(
            "SELECT 1 FROM reservas WHERE area = ? AND data = ? AND status = 'ativa'",
            (area, data),
        ).fetchone() is None


def _novo_codigo(conn: sqlite3.Connection) -> str:
    while True:
        codigo = f"RSV-{secrets.token_hex(3).upper()}"
        try:
            conn.execute("INSERT INTO codigos_emitidos (codigo) VALUES (?)", (codigo,))
            return codigo
        except sqlite3.IntegrityError:
            continue  # já emitido alguma vez: sorteia outro


def criar_reserva(apartamento: str, area: str, data: str, origem: str) -> dict[str, Any]:
    """Grava a reserva. A exclusividade é decidida pelo índice único no INSERT.

    Retorna {"status": "criada" | "ja_registrada" | "indisponivel", ...}.
    Nunca expõe dados de outra reserva.
    """
    try:
        with transacao() as conn:
            existente = conn.execute(
                "SELECT codigo, area, data FROM reservas WHERE origem = ?", (origem,)
            ).fetchone()
            if existente is not None:
                return {"status": "ja_registrada", **dict(existente)}
            codigo = _novo_codigo(conn)
            conn.execute(
                "INSERT INTO reservas (codigo, apartamento, area, data, origem, criada_em)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (codigo, apartamento, area, data, origem, _agora()),
            )
            return {"status": "criada", "codigo": codigo, "area": area, "data": data}
    except sqlite3.IntegrityError:
        # ux_reserva_ativa barrou: outra reserva ativa entrou para (area, data).
        return {"status": "indisponivel", "area": area, "data": data}


def cancelar_reserva(
    apartamento: str, *, codigo: str | None = None,
    area: str | None = None, data: str | None = None,
) -> list[dict[str, str]]:
    """Cancela reservas ATIVAS DO PRÓPRIO apartamento que casem com o filtro."""
    filtros, params = ["apartamento = ?", "status = 'ativa'"], [apartamento]
    if codigo:
        filtros.append("UPPER(codigo) = UPPER(?)")
        params.append(codigo.strip())
    if area:
        filtros.append("area = ?")
        params.append(area)
    if data:
        filtros.append("data = ?")
        params.append(data)
    if len(filtros) == 2:  # sem nenhum critério: não cancela nada
        return []
    where = " AND ".join(filtros)
    with transacao() as conn:
        alvos = conn.execute(
            f"SELECT codigo, area, data FROM reservas WHERE {where}", params
        ).fetchall()
        conn.execute(
            f"UPDATE reservas SET status = 'cancelada', cancelada_em = ? WHERE {where}",
            [_agora(), *params],
        )
    return [dict(r) for r in alvos]


# --------------------------------------------------------------------------
# Visitantes
# --------------------------------------------------------------------------


def visitantes_do_apartamento(apartamento: str) -> list[dict[str, str]]:
    with leitura() as conn:
        rows = conn.execute(
            "SELECT nome, data FROM visitantes WHERE apartamento = ? ORDER BY data, id",
            (apartamento,),
        ).fetchall()
    return [dict(r) for r in rows]


def autorizar_visitante(apartamento: str, nome: str, data: str, origem: str) -> dict[str, Any]:
    with transacao() as conn:
        existente = conn.execute(
            "SELECT nome, data FROM visitantes WHERE origem = ?", (origem,)
        ).fetchone()
        if existente is not None:
            return {"status": "ja_registrada", **dict(existente)}
        conn.execute(
            "INSERT INTO visitantes (apartamento, nome, data, origem, criada_em)"
            " VALUES (?, ?, ?, ?, ?)",
            (apartamento, nome, data, origem, _agora()),
        )
    return {"status": "autorizado", "nome": nome, "data": data}


# --------------------------------------------------------------------------
# Sessões (mapa session_id -> apartamento) e confirmações
# --------------------------------------------------------------------------


def registrar_sessao(session_id: str, user_id: str, apartamento: str) -> None:
    with transacao() as conn:
        conn.execute(
            "INSERT INTO sessoes (session_id, user_id, apartamento, criada_em)"
            " VALUES (?, ?, ?, ?)",
            (session_id, user_id, apartamento, _agora()),
        )


def obter_sessao(session_id: str) -> dict[str, str] | None:
    with leitura() as conn:
        row = conn.execute(
            "SELECT session_id, user_id, apartamento FROM sessoes WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return dict(row) if row else None


def registrar_confirmacao(
    id_: str, session_id: str, acao: str, detalhes: dict, chamada_original: str | None
) -> None:
    with transacao() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO confirmacoes"
            " (id, session_id, acao, detalhes, chamada_original, criada_em)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (id_, session_id, acao, json.dumps(detalhes, ensure_ascii=False),
             chamada_original, _agora()),
        )


def chamada_original(id_: str) -> str | None:
    with leitura() as conn:
        row = conn.execute(
            "SELECT chamada_original FROM confirmacoes WHERE id = ?", (id_,)
        ).fetchone()
    return row["chamada_original"] if row else None


def confirmacoes_pendentes(session_id: str) -> list[dict[str, Any]]:
    with leitura() as conn:
        rows = conn.execute(
            "SELECT id, acao, detalhes FROM confirmacoes"
            " WHERE session_id = ? AND status = 'pendente' ORDER BY criada_em, rowid",
            (session_id,),
        ).fetchall()
    return [
        {"id": r["id"], "acao": r["acao"], "detalhes": json.loads(r["detalhes"])}
        for r in rows
    ]


def responder_confirmacao(id_: str, session_id: str, confirmado: bool) -> bool:
    """Transição atômica pendente -> respondida.

    Só devolve True para quem efetivamente tirou a confirmação do estado
    'pendente' nesta sessão. Id inexistente, de outra sessão ou já respondido
    -> False (a API responde 409 e nada é executado).
    """
    with transacao() as conn:
        cur = conn.execute(
            "UPDATE confirmacoes SET status = ?, respondida_em = ?"
            " WHERE id = ? AND session_id = ? AND status = 'pendente'",
            ("aprovada" if confirmado else "negada", _agora(), id_, session_id),
        )
        return cur.rowcount == 1


# Recuperação de "confirmação perdida": a resposta foi aceita (pendente ->
# aprovada/negada), mas a execução falhou antes de a tool processar a resposta
# (ex.: erro 429 do modelo, queda do processo). Nesse caso a confirmação volta a
# ficar pendente, para o morador poder responder de novo com o mesmo id.


def marcar_processada(id_: str) -> None:
    with transacao() as conn:
        conn.execute("UPDATE confirmacoes SET processada = 1 WHERE id = ?", (id_,))


def reabrir_confirmacao(id_: str, session_id: str) -> bool:
    """Volta para 'pendente' uma resposta aceita que a tool nunca processou."""
    with transacao() as conn:
        cur = conn.execute(
            "UPDATE confirmacoes SET status = 'pendente', respondida_em = NULL"
            " WHERE id = ? AND session_id = ? AND status <> 'pendente'"
            " AND processada = 0",
            (id_, session_id),
        )
        return cur.rowcount == 1


def respostas_nao_processadas() -> list[dict[str, str]]:
    with leitura() as conn:
        rows = conn.execute(
            "SELECT c.id, c.session_id, c.chamada_original, s.user_id"
            " FROM confirmacoes c JOIN sessoes s ON s.session_id = c.session_id"
            " WHERE c.status <> 'pendente' AND c.processada = 0"
        ).fetchall()
    return [dict(r) for r in rows]


def gravou_com_origem(origem: str | None) -> bool:
    """A tool já gravou algo para essa chamada? (reserva ou visitante)."""
    if not origem:
        return False
    with leitura() as conn:
        return conn.execute(
            "SELECT 1 FROM reservas WHERE origem = ?"
            " UNION ALL SELECT 1 FROM visitantes WHERE origem = ?",
            (origem, origem),
        ).fetchone() is not None

