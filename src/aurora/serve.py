"""Comando `uv run api`: sobe a API em http://localhost:8000."""

from __future__ import annotations

import logging

import uvicorn

from . import config


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    uvicorn.run("aurora.main:app", host=config.HOST, port=config.PORTA)


if __name__ == "__main__":
    main()
