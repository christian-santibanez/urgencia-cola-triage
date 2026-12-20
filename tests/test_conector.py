"""Tests del conector con circuit breaker contra el simulador ASGI."""
import asyncio
from datetime import datetime, timedelta

import httpx
import pytest

from src.conector.camas import CircuitBreaker, ConectorCamas
from src.dominio.clock import AdvancableClock
from tests.conftest import _cargar_simulador


class CountingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner):
        self.inner = inner
        self.llamadas = 0

    async def handle_async_request(self, request):
        self.llamadas += 1
        return await self.inner.handle_async_request(request)


def _conector(clock, sim_app, **kw):
    transport = CountingTransport(httpx.ASGITransport(app=sim_app))
    c = ConectorCamas(
        "http://sim.test",
        clock=clock,
        transport=transport,
        **kw,
    )
    c._transport = transport
    return c


async def _post_control(sim_app, payload):
    transport = httpx.ASGITransport(app=sim_app)
    async with httpx.AsyncClient(
        base_url="http://sim.test", transport=transport
    ) as client:
        return await client.post("/_control", json=payload)


async def _get_estado(sim_app):
    transport = httpx.ASGITransport(app=sim_app)
    async with httpx.AsyncClient(
        base_url="http://sim.test", transport=transport
    ) as client:
        return await client.get("/estado")


def test_timeout_default_es_3():
    clock = AdvancableClock(datetime(2026, 1, 1))
    c = ConectorCamas("http://x", clock=clock)
    assert c.timeout == 3.0
    assert ConectorCamas.TIMEOUT_DEFAULT == 3.0


async def test_exito_primer_intento(sim_app, clock):
    c = _conector(clock, sim_app)
    try:
        r = await c.asignar("PAC-1")
        assert r.estado == "asignado"
        assert r.box == "BOX-1"
        assert r.intentos_realizados == 1
        estado = await _get_estado(sim_app)
        assert len(estado.json()["asignaciones"]) == 1
    finally:
        await c.cerrar()


async def test_fail2_exito3(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-2", "fail_next_n": 2})
    c = _conector(clock, sim_app)
    try:
        r = await c.asignar("PAC-2")
        assert r.estado == "asignado"
        assert r.intentos_realizados == 3
        estado = await _get_estado(sim_app)
        assert len(estado.json()["asignaciones"]) == 1
    finally:
        await c.cerrar()


async def test_fail3_pendiente(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-3", "fail_next_n": 3})
    c = _conector(clock, sim_app)
    try:
        r = await c.asignar("PAC-3")
        assert r.estado == "pendiente_box"
        assert r.intentos_realizados == 3
        assert r.box is None
    finally:
        await c.cerrar()


async def test_fallos_cuentan_por_intento_http(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-4", "fail_next_n": 10})
    breaker = CircuitBreaker(clock, threshold=3, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker)
    try:
        r = await c.asignar("PAC-4")
        assert r.estado == "pendiente_box"
        assert r.intentos_realizados == 3
        assert c._transport.llamadas == 3
        assert breaker.fallos_consecutivos == 3
        assert breaker.circuit_open is True
    finally:
        await c.cerrar()


async def test_circuit_abre_mitad_secuencia(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-5", "fail_next_n": 10})
    breaker = CircuitBreaker(clock, threshold=2, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker, max_intentos=3)
    try:
        r = await c.asignar("PAC-5")
        # solo 2 intentos HTTP: el circuito abrio a mitad
        assert r.estado == "pendiente_box"
        assert r.intentos_realizados == 2
        assert c._transport.llamadas == 2
    finally:
        await c.cerrar()


async def test_circuit_open_sin_llamadas(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-6", "fail_next_n": 10})
    breaker = CircuitBreaker(clock, threshold=2, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker)
    try:
        await c.asignar("PAC-6")  # abre el circuito
        assert breaker.circuit_open
        llamadas_antes = c._transport.llamadas
        r = await c.asignar("PAC-7")
        assert r.estado == "circuit_open"
        assert c._transport.llamadas == llamadas_antes
    finally:
        await c.cerrar()


async def test_probe_tras_wait_secs(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-8", "fail_next_n": 2})
    breaker = CircuitBreaker(clock, threshold=2, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker)
    try:
        r1 = await c.asignar("PAC-8")
        assert r1.estado == "pendiente_box"
        assert breaker.circuit_open
        # antes de WAIT_SECS: no hay probe
        r2 = await c.asignar("PAC-9")
        assert r2.estado == "circuit_open"
        # avanzar 60 s: un unico probe, que tiene exito (fail_next_n agotado)
        clock.advance(timedelta(seconds=60))
        r3 = await c.asignar("PAC-9")
        assert r3.estado == "asignado"
        assert breaker.circuit_open is False
        assert breaker.fallos_consecutivos == 0
    finally:
        await c.cerrar()


async def test_probe_fallido_reabre(sim_app, clock):
    await _post_control(sim_app, {"clave": "box:PAC-10", "fail_next_n": 100})
    await _post_control(sim_app, {"clave": "box:PAC-11", "fail_next_n": 100})
    breaker = CircuitBreaker(clock, threshold=2, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker)
    try:
        await c.asignar("PAC-10")  # abre
        clock.advance(timedelta(seconds=60))
        r = await c.asignar("PAC-11")  # probe que falla -> reabre
        assert r.estado == "pendiente_box"
        assert breaker.circuit_open is True
        assert clock.now() < breaker.abierto_hasta
    finally:
        await c.cerrar()


async def test_timeout_misma_clave(sim_app, clock):
    # delay 1 s > timeout 0.3 s en el primer intento; el segundo usa la
    # misma clave y el simulador devuelve el mismo box (1 sola asignacion)
    await _post_control(
        sim_app,
        {"clave": "box:PAC-12", "delay_next_n": 1, "delay_seconds": 1.0},
    )
    c = _conector(clock, sim_app, timeout=0.3)
    try:
        r = await c.asignar("PAC-12")
        assert r.estado == "asignado"
        assert r.intentos_realizados == 2
        estado = await _get_estado(sim_app)
        assert len(estado.json()["asignaciones"]) == 1
    finally:
        await c.cerrar()


async def test_timeout_luego_exito(sim_app, clock):
    await _post_control(
        sim_app,
        {"clave": "box:PAC-13", "delay_next_n": 1, "delay_seconds": 1.0},
    )
    c = _conector(clock, sim_app, timeout=0.3)
    try:
        r = await c.asignar("PAC-13")
        assert r.estado == "asignado"
        assert r.box == "BOX-1"
    finally:
        await c.cerrar()


# ── probe unico real ─────────────────────────────────────────────────────────


async def test_probe_unico_10_concurrentes(sim_app, clock):
    for i in range(11):
        await _post_control(
            sim_app, {"clave": f"box:PAC-P{i}", "fail_next_n": 10}
        )
    breaker = CircuitBreaker(clock, threshold=2, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker)
    try:
        # abrir el circuito (2 fallos -> pendiente_box)
        r = await c.asignar("PAC-P0")
        assert r.estado == "pendiente_box"
        assert breaker.circuit_open
        # vencer la espera
        clock.advance(timedelta(seconds=61))
        llamadas_antes = c._transport.llamadas
        resultados = await asyncio.gather(
            *(c.asignar(f"PAC-P{i}") for i in range(1, 11))
        )
        # solo 1 probe llego al simulador; el resto circuit_open
        assert c._transport.llamadas - llamadas_antes == 1
        assert sum(1 for r in resultados if r.estado == "circuit_open") == 9
        probe = next(r for r in resultados if r.estado != "circuit_open")
        assert probe.estado == "pendiente_box"
        # el probe fallo -> circuito reabierto
        assert breaker.circuit_open
        assert breaker.retry_after_segundos() >= 1
    finally:
        await c.cerrar()


async def test_retry_after_al_menos_1_con_probe(sim_app, clock):
    breaker = CircuitBreaker(clock, threshold=1, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker)
    try:
        await _post_control(sim_app, {"clave": "box:PAC-PR", "fail_next_n": 5})
        await c.asignar("PAC-PR")  # abre
        clock.advance(timedelta(seconds=61))
        # simular probe en curso
        es_probe = breaker.antes_intento()
        assert es_probe is True
        assert breaker.probe_en_curso
        assert breaker.retry_after_segundos() >= 1
        breaker.probe_cancelado(es_probe)
        assert not breaker.probe_en_curso
    finally:
        await c.cerrar()


async def test_probe_cancelacion_no_cuenta_fallo(sim_app, clock):
    await _post_control(
        sim_app,
        {"clave": "box:PAC-PB", "fail_next_n": 5},
    )
    await _post_control(
        sim_app,
        {"clave": "box:PAC-PC", "delay_next_n": 1, "delay_seconds": 5.0},
    )
    breaker = CircuitBreaker(clock, threshold=1, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker, timeout=10.0)
    try:
        await c.asignar("PAC-PB")  # 1 fallo -> abre (threshold=1)
        assert breaker.circuit_open
        clock.advance(timedelta(seconds=61))
        fallos_antes = breaker.fallos_consecutivos
        task = asyncio.create_task(c.asignar("PAC-PC"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # el probe se libero sin contar fallo del simulador
        assert breaker.probe_en_curso is False
        assert breaker.fallos_consecutivos == fallos_antes
    finally:
        await c.cerrar()


async def test_probe_flag_no_la_toca_intento_normal(sim_app, clock):
    """A en vuelo (intento normal); el circuito se abre por otros fallos y
    vence; B es el probe; A se cancela -> probe_en_curso sigue True y C
    recibe circuit_open."""
    await _post_control(
        sim_app,
        {"clave": "box:PAC-PA", "delay_next_n": 1, "delay_seconds": 3.0},
    )
    await _post_control(
        sim_app,
        {"clave": "box:PAC-PB2", "delay_next_n": 1, "delay_seconds": 2.0},
    )
    await _post_control(sim_app, {"clave": "box:PAC-O1", "fail_next_n": 5})
    breaker = CircuitBreaker(clock, threshold=2, wait_secs=60)
    c = _conector(clock, sim_app, breaker=breaker, timeout=10.0)
    try:
        # A en vuelo con el circuito cerrado (intento normal, no probe)
        tarea_a = asyncio.create_task(c.asignar("PAC-PA"))
        await asyncio.sleep(0.3)
        # otros fallos abren el circuito (2 fallos -> threshold)
        r_o = await c.asignar("PAC-O1")
        assert r_o.estado == "pendiente_box"
        assert breaker.circuit_open
        # vence la espera
        clock.advance(timedelta(seconds=61))
        # B pasa a ser el probe (lento, tardara ~2 s)
        tarea_b = asyncio.create_task(c.asignar("PAC-PB2"))
        await asyncio.sleep(0.3)
        assert breaker.probe_en_curso is True
        # A se cancela: NO debe liberar la bandera del probe de B
        tarea_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tarea_a
        assert breaker.probe_en_curso is True
        # C concurrente recibe circuit_open sin tocar el simulador
        llamadas = c._transport.llamadas
        r_c = await c.asignar("PAC-PC2")
        assert r_c.estado == "circuit_open"
        assert c._transport.llamadas == llamadas
        # B termina: exito del probe libera la bandera y cierra el circuito
        r_b = await tarea_b
        assert r_b.estado == "asignado"
        assert breaker.probe_en_curso is False
        assert breaker.circuit_open is False
    finally:
        await c.cerrar()
