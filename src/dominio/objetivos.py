"""Tiempos objetivo por categoria, leidos desde data/tiempos_objetivo.json."""
from __future__ import annotations

import json
from pathlib import Path

_RUTA_POR_DEFECTO = (
    Path(__file__).resolve().parents[2] / "data" / "tiempos_objetivo.json"
)


def cargar_objetivos(ruta: str | Path | None = None) -> dict[int, int]:
    path = Path(ruta) if ruta is not None else _RUTA_POR_DEFECTO
    with open(path, encoding="utf-8") as f:
        datos = json.load(f)
    return {int(cat[1:]): int(minutos) for cat, minutos in datos["objetivo"].items()}


OBJETIVOS: dict[int, int] = cargar_objetivos()
