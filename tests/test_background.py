"""Tests de src/api/background.py (T-18) con AdvancableClock."""
import asyncio
import os
import sqlite3
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api import background
from src.api.deps import set_clock, set_conector
from src.api.main import app
from src.api.routers.box import ahora_seg
from src.conector.camas import ConectorCamas
from src.dominio.clock import AdvancableClock
from src.infra import repositorio
from tests.conftest import sembrar_paciente
from tests.test_box import (
    BASE,
    _api_client,
    _consultar,
    _post_control,
    _sembrar_varios,
)
from tests.test_conector import CountingTransport


def _conn(db):
    return repositorio.conectar(db)


def _insertar_pendiente(conn, pid, intentos, proximo):
    conn.execute(
        "INSERT INTO asignaciones_box"
        " (paciente_id, estado, clave_idempotencia, event_id_inicio,"
        "  intentos, proximo_reintento)"
        " VALUES (?, 'pendiente_box', ?, ?, ?, ?)",
        (pid, f"box:{pid}", f"SYS-INICIO-{pid}", intentos, proximo),
    )


def _fila(conn, pid):
    fila = conn.execute(
        "SELECT estado, intentos, proximo_reintento FROM asignaciones_box"
        " WHERE paciente_id = ? ORDER BY id DESC LIMIT 1", (pid,)
    ).fetchone()
    return dict(fila) if fila else None


def _fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _conector_contado(sim_app, clock):
    transport = CountingTransport(httpx.ASGITransport(app=sim_app))
    return ConectorCamas(BASE, clock=clock, transport=transport), transport


# ── 1. antes de proximo_reintento no llama; al avanzar, asigna ───────────────


async def test_no_llama_antes_de_proximo(sim_app, clock, tmp_path):
    conector, transport = _conector_contado(sim_app, clock)
    db = tmp_path / "bg1.db"
    conn = _conn(db)
    try:
        _sembrar_varios(db, clock, [("PAC-B1", 3, "2026-12-16T08:00")])
        _insertar_pendiente(
            conn, "PAC-B1", 3, _fmt(clock.now() + timedelta(seconds=120))
        )
        stats = await background.procesar_pendientes(
            clock.now(), conn, conector, clock
        )
        assert stats["revisados"] == 0
        assert transport.llamadas == 0

        clock.advance(timedelta(seconds=121))
        stats2 = await background.procesar_pendientes(
            clock.now(), conn, conector, clock
        )
        assert stats2["asignados"] == 1
        assert transport.llamadas == 1
        assert _fila(conn, "PAC-B1")["estado"] == "asignado"
        async with httpx.AsyncClient(
            base_url=BASE, transport=httpx.ASGITransport(app=sim_app)
        ) as sc:
            estado = await sc.get("/_control/asignaciones")
        assert "box:PAC-B1" in estado.json()["asignaciones"]
    finally:
        conn.close()
        await conector.cerrar()


# ── 2. circuito abierto: cero HTTP y proximo_reintento = abierto_hasta ───────


async def test_background_respeta_circuit_breaker(sim_app, clock, tmp_path):
    conector, transport = _conector_contado(sim_app, clock)
    db = tmp_path / "bg2.db"
    conn = _conn(db)
    try:
        _sembrar_varios(db, clock, [("PAC-B2", 3, "2026-12-16T08:00")])
        # abrir el circuito con 5 fallos HTTP (threshold por defecto = 5)
        for i in range(5):
            await _post_control(
                sim_app, {"clave": f"box:F{i}", "fail_next_n": 5}
            )
            await conector.asignar(f"F{i}")
        assert conector.breaker.circuit_open
        abierto_hasta = conector.breaker.abierto_hasta
        llamadas_antes = transport.llamadas

        _insertar_pendiente(
            conn, "PAC-B2", 3, _fmt(clock.now() - timedelta(seconds=1))
        )
        stats = await background.procesar_pendientes(
            clock.now(), conn, conector, clock
        )
        assert stats["omitidos_cb"] == 1
        assert stats["asignados"] == 0
        assert transport.llamadas == llamadas_antes  # cero HTTP
        fila = _fila(conn, "PAC-B2")
        assert fila["estado"] == "pendiente_box"
        assert fila["proximo_reintento"] == _fmt(abierto_hasta)
        assert fila["intentos"] == 3  # no consumio intentos
    finally:
        conn.close()
        await conector.cerrar()


# ── 3. espaciado 30/60/120/None ──────────────────────────────────────────────


async def test_espaciado_30_60_120(sim_app, clock, tmp_path):
    await _post_control(sim_app, {"clave": "box:PAC-E1", "fail_next_n": 50})
    conector, _ = _conector_contado(sim_app, clock)
    db = tmp_path / "bg3.db"
    conn = _conn(db)
    try:
        _sembrar_varios(db, clock, [("PAC-E1", 3, "2026-12-16T08:00")])
        t0 = clock.now()
        # ciclo inicial ya consumido: intentos=3, proximo vencido
        _insertar_pendiente(conn, "PAC-E1", 3, _fmt(t0))

        # ciclo 1 -> falla -> intentos=4 -> k=1 -> +60 s
        await background.procesar_pendientes(t0, conn, conector, clock)
        f = _fila(conn, "PAC-E1")
        assert f["intentos"] == 4
        assert f["proximo_reintento"] == _fmt(t0 + timedelta(seconds=60))

        # ciclo 2 -> intentos=5 -> k=2 -> +120 s
        t1 = t0 + timedelta(seconds=61)
        clock.set(t1)
        await background.procesar_pendientes(t1, conn, conector, clock)
        f = _fila(conn, "PAC-E1")
        assert f["intentos"] == 5
        assert f["proximo_reintento"] == _fmt(t1 + timedelta(seconds=120))

        # ciclo 3 -> intentos=6 -> k=3 -> None (solo reintento manual)
        t2 = t1 + timedelta(seconds=121)
        clock.set(t2)
        await background.procesar_pendientes(t2, conn, conector, clock)
        f = _fila(conn, "PAC-E1")
        assert f["intentos"] == 6
        assert f["proximo_reintento"] is None

        # ciclo posterior: ya no se reintenta solo
        stats = await background.procesar_pendientes(
            t2 + timedelta(hours=1), conn, conector, clock
        )
        assert stats["revisados"] == 0
    finally:
        conn.close()
        await conector.cerrar()


# ── 4. inicio_atencion manual cancela; el fondo no la toca ──────────────────


async def test_manual_cancela_asignacion(sim_app, clock, tmp_path, monkeypatch):
    conector, _ = _conector_contado(sim_app, clock)
    db = tmp_path / "bg4.db"
    _sembrar_varios(db, clock, [("PAC-B4", 3, "2026-12-16T08:00")])
    conn = _conn(db)
    try:
        _insertar_pendiente(conn, "PAC-B4", 3, _fmt(clock.now()))
        client = _api_client(monkeypatch, db, clock, conector)
        ev = client.post(
            "/eventos",
            json={
                "event_id": "EV-MAN-B4",
                "paciente_id": "PAC-B4",
                "tipo": "inicio_atencion",
                "box": "BOX-MAN",
                "fecha_hora": "2026-12-16T10:05",
            },
        )
        assert ev.json()["aceptados"] == 1
        assert _fila(conn, "PAC-B4")["estado"] == "cancelado"
        stats = await background.procesar_pendientes(
            clock.now(), conn, conector, clock
        )
        assert stats["revisados"] == 0
    finally:
        conn.close()
        await conector.cerrar()


# ── 5. fondo y reintento manual a la vez: una sola llamada ──────────────────


async def test_fondo_y_manual_un_solo_intento(
    sim_app, clock, tmp_path, monkeypatch
):
    conector, transport = _conector_contado(sim_app, clock)
    db = tmp_path / "bg5.db"
    _sembrar_varios(db, clock, [("PAC-B5", 3, "2026-12-16T08:00")])
    conn = _conn(db)
    client = _api_client(monkeypatch, db, clock, conector)
    transport_api = httpx.ASGITransport(app=app)
    try:
        _insertar_pendiente(conn, "PAC-B5", 3, _fmt(clock.now()))
        llamadas_antes = transport.llamadas

        async def _bg():
            return await background.procesar_pendientes(
                clock.now(), conn, conector, clock
            )

        async with httpx.AsyncClient(
            base_url="http://api.test", transport=transport_api
        ) as aclient:
            stats, resp = await asyncio.gather(
                _bg(), aclient.post("/box/reintentar/PAC-B5")
            )
        # exactamente una llamada HTTP al simulador entre ambos caminos
        assert transport.llamadas - llamadas_antes == 1
        # quien gano dejo la asignacion; el otro se omitio (404/409/omitida)
        assert resp.status_code in (200, 404, 409)
        assert _fila(conn, "PAC-B5")["estado"] == "asignado"
    finally:
        conn.close()
        await conector.cerrar()


# ── 6. lifespan: arranca y se apaga sin tareas colgadas ─────────────────────


def test_lifespan_background_arranca_y_cancela(tmp_path, monkeypatch):
    monkeypatch.setenv("URGENCIA_BG_ACTIVO", "1")
    monkeypatch.setenv("URGENCIA_BG_INTERVALO_SECS", "0.05")
    monkeypatch.setenv("URGENCIA_DB", str(tmp_path / "life.db"))

    arrancados = []
    cancelados = []

    async def spy(intervalo):
        arrancados.append(intervalo)
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelados.append(True)
            raise

    monkeypatch.setattr(background, "bucle_reintentos", spy)
    with TestClient(app):
        pass
    assert arrancados == [0.05]
    assert cancelados == [True]


def test_lifespan_background_deshabilitado(tmp_path, monkeypatch):
    monkeypatch.setenv("URGENCIA_BG_ACTIVO", "0")
    monkeypatch.setenv("URGENCIA_DB", str(tmp_path / "life0.db"))

    async def spy(intervalo):  # pragma: no cover - no debe llamarse
        raise AssertionError("background no debia arrancar")

    monkeypatch.setattr(background, "bucle_reintentos", spy)
    with TestClient(app):
        pass


# ── correccion A1: el bucle sobrevive errores de un ciclo ────────────────────


async def test_bucle_sobrevive_error_de_ciclo(tmp_path, monkeypatch):
    """procesar_pendientes lanza en el primer ciclo y funciona en el segundo:
    el bucle sigue vivo, loguea y continua."""
    llamadas = []

    async def fake(ahora, conn, conector, clock):
        llamadas.append(1)
        if len(llamadas) == 1:
            raise RuntimeError("fallo transitorio")
        return {"revisados": 0}

    monkeypatch.setattr(background, "procesar_pendientes", fake)
    monkeypatch.setattr(
        background, "get_clock", lambda: AdvancableClock(datetime(2026, 1, 1))
    )
    monkeypatch.setattr(background, "get_conector", lambda: object())
    monkeypatch.setattr(
        background, "get_db_path", lambda: tmp_path / "bucle.db"
    )

    task = asyncio.create_task(background.bucle_reintentos(0.01))
    try:
        await asyncio.sleep(0.1)
        assert len(llamadas) >= 2  # el segundo ciclo se ejecuto
        assert not task.done()  # el bucle sigue vivo
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
