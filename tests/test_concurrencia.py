"""Concurrencia: 20 hilos, mismo event_id, base SQLite en archivo."""
import json
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from src.api.deps import set_clock
from src.api.main import app
from src.dominio.clock import FixedClock
from datetime import datetime


def test_20_hilos_mismo_event_id(tmp_path, monkeypatch):
    monkeypatch.setenv("URGENCIA_DB", str(tmp_path / "conc.db"))
    set_clock(FixedClock(datetime(2026, 12, 16, 12, 0)))
    client = TestClient(app)

    evento = {
        "event_id": "EV-CONC",
        "paciente_id": "PAC-CONC",
        "tipo": "llegada",
        "fecha_hora": "2026-12-16T06:00",
    }

    def enviar(_):
        r = client.post("/eventos", json=evento)
        assert r.status_code == 200, r.text
        return r.json()

    with ThreadPoolExecutor(max_workers=20) as pool:
        respuestas = list(pool.map(enviar, range(20)))

    aceptados = sum(1 for r in respuestas if r["aceptados"] == 1)
    duplicados = sum(1 for r in respuestas if r["duplicados"] == 1)
    assert aceptados == 1
    assert duplicados == 19

    # una sola fila en eventos
    import sqlite3

    conn = sqlite3.connect(str(tmp_path / "conc.db"))
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM eventos WHERE event_id = 'EV-CONC'"
        ).fetchone()[0]
        assert n == 1
    finally:
        conn.close()
