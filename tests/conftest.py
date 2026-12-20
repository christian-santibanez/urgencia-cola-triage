import importlib.util
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

# Los tests no dependen del segundo plano real: se desactiva por defecto.
os.environ.setdefault("URGENCIA_BG_ACTIVO", "0")

from src.api.deps import set_clock, set_conector
from src.api.main import app
from src.conector.camas import ConectorCamas
from src.dominio.clock import AdvancableClock, FixedClock
from src.infra import repositorio

ROOT = Path(__file__).resolve().parents[1]


def _cargar_simulador():
    spec = importlib.util.spec_from_file_location(
        "simulador_camas_app", ROOT / "simulador_camas" / "app.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def sim_app():
    return _cargar_simulador().create_app(test_mode=True)


@pytest.fixture()
def clock():
    return AdvancableClock(datetime(2026, 12, 16, 10, 0))


@pytest.fixture()
async def conector(sim_app, clock):
    c = ConectorCamas(
        "http://sim.test",
        clock=clock,
        transport=httpx.ASGITransport(app=sim_app),
    )
    yield c
    await c.cerrar()


@pytest.fixture()
def api_env(tmp_path, monkeypatch, clock, conector):
    """App con db temporal, clock y conector de prueba."""
    db = tmp_path / "api.db"
    monkeypatch.setenv("URGENCIA_DB", str(db))
    set_clock(clock)
    set_conector(conector)
    return {"db": db, "clock": clock, "conector": conector}


def sembrar_paciente(conn, pid, categoria=3, fh_llegada="2026-12-16T09:00",
                     fh_triage="2026-12-16T09:05"):
    repositorio.procesar_evento_completo(
        {
            "event_id": f"EV-{pid}-L",
            "paciente_id": pid,
            "tipo": "llegada",
            "fecha_hora": fh_llegada,
        },
        conn,
        FixedClock(datetime.fromisoformat(fh_llegada)),
    )
    repositorio.procesar_evento_completo(
        {
            "event_id": f"EV-{pid}-T",
            "paciente_id": pid,
            "tipo": "triage",
            "categoria": categoria,
            "fecha_hora": fh_triage,
        },
        conn,
        FixedClock(datetime.fromisoformat(fh_triage)),
    )


def cola_pacientes(conn, ahora):
    from src.dominio.cola import calcular_cola

    return calcular_cola(
        repositorio.pacientes_en_cola_consulta(conn, ahora), ahora
    )
