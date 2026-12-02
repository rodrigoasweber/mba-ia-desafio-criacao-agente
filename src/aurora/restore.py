"""Comando `uv run restaurar`: volta reservas e visitantes ao estado de dados/.

Também apaga as sessões (ADK) e as confirmações, para um fluxo limpo.
Rode com a API parada.
"""

from __future__ import annotations

from . import config, db


def main() -> None:
    db.restaurar_dados()
    for sufixo in ("", "-wal", "-shm", "-journal"):
        caminho = config.DB_SESSOES.with_name(config.DB_SESSOES.name + sufixo)
        caminho.unlink(missing_ok=True)
    print("Dados restaurados a partir de dados/ e sessões apagadas.")


if __name__ == "__main__":
    main()
