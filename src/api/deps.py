"""Dependencias de la API: reloj y conexion SQLite por request."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from src.dominio.clock import Clock, make_clock
from src.infra import repositorio

_DB_POR_DEFECTO = Path(__file__).resolve().parents[2] / "db" / "urgencia.db"

_clock: Clock | None = None


def get_clock() -> Clock:
    global _clock
    if _clock is None:
        _clock = make_clock()
    return _clock


def set_clock(clock: Clock) -> None:
    global _clock
    _clock = clock


def get_db_path() -> Path:
    return Path(os.environ.get("URGENCIA_DB", str(_DB_POR_DEFECTO)))


_conector = None


def get_conector():
    global _conector
    if _conector is None:
        from src.conector.camas import ConectorCamas

        _conector = ConectorCamas(
            base_url=os.environ.get("CAMAS_BASE_URL", "http://127.0.0.1:8001"),
            clock=get_clock(),
            timeout=float(os.environ.get("CAMAS_TIMEOUT", "3.0")),
        )
    return _conector


def set_conector(conector) -> None:
    global _conector
    _conector = conector


def get_conn():
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = repositorio.conectar(path)
    try:
        yield conn
    finally:
        conn.close()
