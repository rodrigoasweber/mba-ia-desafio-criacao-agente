"""Acesso ao regulamento por capítulo (Garantia 4).

O texto completo nunca é entregue a nenhum agente de uma vez: o especialista
recebe só o índice (títulos) e lê um capítulo por chamada de tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from . import config


@dataclass(frozen=True)
class Capitulo:
    numero: int
    titulo: str
    texto: str


_ROMANOS = {"I": 1, "V": 5, "X": 10, "L": 50}


def _romano(s: str) -> int:
    total = 0
    for i, c in enumerate(s):
        v = _ROMANOS[c]
        total += -v if i + 1 < len(s) and _ROMANOS[s[i + 1]] > v else v
    return total


@lru_cache(maxsize=1)
def capitulos() -> tuple[Capitulo, ...]:
    texto = (config.DADOS_DIR / "regulamento.md").read_text(encoding="utf-8")
    partes = re.split(r"(?m)^## ", texto)[1:]
    caps = []
    for parte in partes:
        cabecalho, _, corpo = parte.partition("\n")
        m = re.match(r"Capítulo ([IVXL]+):\s*(.+)", cabecalho.strip())
        if not m:
            continue
        caps.append(Capitulo(_romano(m.group(1)), m.group(2).strip(), corpo.strip()))
    return tuple(caps)


def indice() -> str:
    return "\n".join(f"{c.numero}. {c.titulo}" for c in capitulos())


def capitulo(numero: int) -> Capitulo | None:
    return next((c for c in capitulos() if c.numero == numero), None)
