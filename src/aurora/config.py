"""Caminhos e configuração lidos do ambiente (.env)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parents[2]
load_dotenv(RAIZ / ".env")

DADOS_DIR = RAIZ / "dados"
VAR_DIR = Path(os.getenv("AURORA_VAR_DIR", RAIZ / "var"))
DB_DADOS = VAR_DIR / "aurora.db"
DB_SESSOES = VAR_DIR / "sessoes.db"

APP_NAME = "residencial_aurora"
MODELO = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
MODELO_REGULAMENTO = os.getenv("GEMINI_MODEL_REGULAMENTO", MODELO)

HOST = os.getenv("API_HOST", "127.0.0.1")
PORTA = int(os.getenv("API_PORT", "8000"))
