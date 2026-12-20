"""Tests de POST /box/siguiente y /box/reintentar contra simulador ASGI."""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.deps import set_clock, set_conector
from src.api.main import app
from src.conector.camas import ConectorCamas, ResultadoConector
from src.dominio.clock import AdvancableClock, FixedClock
from src.infra import repositorio
from tests.conftest import sembrar_paciente

BASE = "http://sim.test"


async def _post_control(sim_app, payload):
    async with httpx.AsyncClient(
        base_url=BASE, transport=httpx.ASGITransport(app=sim_app)
    ) as client:
        return await client.post("/_control", json=payload)


async def _get_sim(sim_app, path):
    async with httpx.AsyncClient(
        base_url=BASE, transport=httpx.ASGITransport(app=sim_app)
    ) as client:
        return await client.get(path)


def _api_client(monkeypatch, db, clock, conector):
    monkeypatch.setenv("URGENCIA_DB", str(db))
    set_clock(clock)
    set_conector(conector)
    return TestClient(app)


def _sembrar_varios(db, clock, specs):
    conn = repositorio.conectar(db)
    try:
        for pid, cat, triage_h in specs:
            sembrar_paciente(
                conn, pid, categoria=cat,
                fh_llegada="2026-12-16T08:00",
                fh_triage=triage_h,
            )
    finally:
        conn.close()


def _consultar(db, sql, params=()):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


# ── CA5: falla 2 veces y luego funciona ──────────────────────────────────────


async def test_ca5_exito_tras_2_fallos(sim_app, clock, tmp_path, monkeypatch):
    await _post_control(
        sim_app, {"clave": "box:PAC-5", "fail_next_n": 2}
    )
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "ca5.db"
    _sembrar_varios(db, clock, [("PAC-5", 3, "2026-12-16T09:00")])
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        r = client.post("/box/siguiente")
        assert r.status_code == 200
        data = r.json()
        assert data["estado"] == "inicio_atencion"
        assert data["paciente_id"] == "PAC-5"
        assert data["box"] == "BOX-1"

        # una sola asignacion en el simulador
        sim = await _get_sim(sim_app, "/_control/asignaciones")
        assert len(sim.json()["asignaciones"]) == 1

        # una sola fila 'asignado' con intentos=3 y un solo SYS-INICIO
        filas = _consultar(
            db,
            "SELECT * FROM asignaciones_box WHERE paciente_id='PAC-5'",
        )
        assert len(filas) == 1
        assert filas[0]["estado"] == "asignado"
        assert filas[0]["intentos"] == 3
        assert filas[0]["box"] == "BOX-1"
        n_sys = _consultar(
            db,
            "SELECT COUNT(*) c FROM eventos WHERE event_id='SYS-INICIO-PAC-5'",
        )[0]["c"]
        assert n_sys == 1
        n_cambios = _consultar(
            db,
            "SELECT COUNT(*) c FROM cambios_estado"
            " WHERE paciente_id='PAC-5' AND estado_nuevo='inicio_atencion'",
        )[0]["c"]
        assert n_cambios == 1
        # el paciente salio de la cola
        assert client.get("/cola", params={"ahora": "2026-12-16T12:00"}).json() == []
    finally:
        await conector.cerrar()


# ── CA6: pendiente_box y el paciente sigue en la cola ────────────────────────


async def test_ca6_pendiente_box(sim_app, clock, tmp_path, monkeypatch):
    await _post_control(
        sim_app, {"clave": "box:PAC-6", "fail_next_n": 3}
    )
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "ca6.db"
    _sembrar_varios(db, clock, [("PAC-6", 4, "2026-12-16T08:00")])
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        r = client.post("/box/siguiente")
        assert r.status_code == 200
        data = r.json()
        assert data["estado"] == "pendiente_box"
        assert data["paciente_id"] == "PAC-6"
        assert data["box"] is None

        # estado clinico sigue en triage y el paciente esta en la cola
        hist = client.get("/pacientes/PAC-6").json()
        assert hist["cambios_estado"][-1]["estado_nuevo"] == "triage"
        cola = client.get("/cola", params={"ahora": "2026-12-16T12:00"}).json()
        assert any(e["paciente_id"] == "PAC-6" for e in cola)
        entrada = next(e for e in cola if e["paciente_id"] == "PAC-6")
        assert entrada["box_estado"] == "pendiente_box"

        # alerta pendiente_box registrada
        alertas = client.get(
            "/alertas", params={"tipo": "pendiente_box"}
        ).json()
        assert any(a["paciente_id"] == "PAC-6" for a in alertas)

        # reintento manual con la misma clave -> ahora funciona
        await _post_control(
            sim_app, {"clave": "box:PAC-6", "fail_next_n": 0}
        )
        r2 = client.post("/box/reintentar/PAC-6")
        assert r2.status_code == 200
        assert r2.json()["estado"] == "inicio_atencion"
        assert r2.json()["box"] == "BOX-1"
        sim = await _get_sim(sim_app, "/_control/asignaciones")
        assert len(sim.json()["asignaciones"]) == 1
    finally:
        await conector.cerrar()


# ── exclusiones y 404 ────────────────────────────────────────────────────────


async def test_excluye_pendiente_box(sim_app, clock, tmp_path, monkeypatch):
    # PAC-A C5 triage 08:00, PAC-B C3 triage 08:30 -> la cola ordena B primero
    await _post_control(
        sim_app, {"clave": "box:PAC-A", "fail_next_n": 3}
    )
    await _post_control(sim_app, {"clave": "box:PAC-B", "fail_next_n": 0})
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "exc.db"
    _sembrar_varios(
        db, clock,
        [("PAC-A", 5, "2026-12-16T08:00"), ("PAC-B", 3, "2026-12-16T08:30")],
    )
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        r1 = client.post("/box/siguiente")
        assert r1.json()["paciente_id"] == "PAC-B"
        assert r1.json()["estado"] == "inicio_atencion"
        # la siguiente elige PAC-A, que falla -> pendiente_box
        r2 = client.post("/box/siguiente")
        assert r2.json()["paciente_id"] == "PAC-A"
        assert r2.json()["estado"] == "pendiente_box"
        # nadie elegible -> 404
        r3 = client.post("/box/siguiente")
        assert r3.status_code == 404
        # reintentar sin fila pendiente -> 404
        r5 = client.post("/box/reintentar/PAC-B")
        assert r5.status_code == 404
        # reintentar la pendiente funciona (fallos agotados -> exito)
        await _post_control(sim_app, {"clave": "box:PAC-A", "fail_next_n": 0})
        r4 = client.post("/box/reintentar/PAC-A")
        assert r4.status_code == 200
        assert r4.json()["estado"] == "inicio_atencion"
    finally:
        await conector.cerrar()


# ── circuit breaker en los endpoints ─────────────────────────────────────────


async def test_503_retry_after(sim_app, clock, tmp_path, monkeypatch):
    await _post_control(sim_app, {"fail_next_n": 0})
    for pid in ("PAC-C1", "PAC-C2", "PAC-C3", "PAC-C4", "PAC-C5", "PAC-C6"):
        await _post_control(
            sim_app, {"clave": f"box:{pid}", "fail_next_n": 10}
        )
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "cb.db"
    _sembrar_varios(
        db, clock,
        [(f"PAC-C{i}", 3, f"2026-12-16T0{i}:00") for i in range(1, 7)],
    )
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        # cada llamada gasta 3 intentos; tras 2 llamadas hay 6 fallos -> abierto
        client.post("/box/siguiente")
        client.post("/box/siguiente")
        assert conector.breaker.circuit_open
        r = client.post("/box/siguiente")
        assert r.status_code == 503
        assert "Retry-After" in r.headers
        assert r.json()["estado"] == "circuit_open"
        # GET /cola y POST /eventos siguen funcionando
        assert client.get("/cola", params={"ahora": "2026-12-16T12:00"}).status_code == 200
        ev = client.post(
            "/eventos",
            json={
                "event_id": "EV-Z",
                "paciente_id": "PAC-Z",
                "tipo": "llegada",
                "fecha_hora": "2026-12-16T11:00",
            },
        )
        assert ev.status_code == 200
    finally:
        await conector.cerrar()


# ── auditoria de escalamiento antes de asignar ───────────────────────────────


async def test_escalamiento_antes_de_asignar(sim_app, clock, tmp_path, monkeypatch):
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "esc.db"
    # PAC-VIEJO: C4 triage a las 06:00; clock.now()=10:00 -> espera 240 min
    # exactos -> no escala aun; avanzar un poco para cruzar el umbral
    _sembrar_varios(db, clock, [("PAC-VIEJO", 4, "2026-12-16T06:00")])
    clock.set(datetime(2026, 12, 16, 10, 0, 1))
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        r = client.post("/box/siguiente")
        assert r.json()["estado"] == "inicio_atencion"
        esc = _consultar(
            db, "SELECT * FROM escalamientos WHERE paciente_id='PAC-VIEJO'"
        )
        assert len(esc) == 1
        assert esc[0]["categoria_original"] == 4
        assert esc[0]["categoria_nueva"] == 3
        assert esc[0]["umbral_alcanzado_en"] == "2026-12-16T10:00:00"
        assert esc[0]["registrado_en"] == "2026-12-16T10:00:01"
        assert esc[0]["event_id_disparador"] is None
    finally:
        await conector.cerrar()


# ── concurrencia de /box/siguiente ───────────────────────────────────────────


async def test_dos_siguientes_simultaneos(sim_app, clock, tmp_path, monkeypatch):
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "conc.db"
    monkeypatch.setenv("URGENCIA_DB", str(db))
    set_clock(clock)
    set_conector(conector)
    _sembrar_varios(
        db, clock,
        [("PAC-S1", 3, "2026-12-16T08:00"), ("PAC-S2", 3, "2026-12-16T08:05")],
    )
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            base_url="http://api.test", transport=transport
        ) as client:
            r1, r2 = await asyncio.gather(
                client.post("/box/siguiente"),
                client.post("/box/siguiente"),
            )
        p1 = r1.json()["paciente_id"]
        p2 = r2.json()["paciente_id"]
        estados = sorted([r1.json()["estado"], r2.json()["estado"]])
        # nunca el mismo paciente dos veces
        assert p1 != p2
        assert estados == ["inicio_atencion", "inicio_atencion"]
        # una sola asignacion por paciente en el simulador
        sim = await _get_sim(sim_app, "/estado")
        claves = sim.json()["asignaciones"]
        assert set(claves) == {"box:PAC-S1", "box:PAC-S2"}
    finally:
        await conector.cerrar()


# ── escenario de defensa: camas caidas 2 horas ───────────────────────────────


async def test_camas_caidas_2_horas(sim_app, clock, tmp_path, monkeypatch):
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "defensa.db"
    monkeypatch.setenv("URGENCIA_DB", str(db))
    set_clock(clock)
    set_conector(conector)
    _sembrar_varios(
        db, clock,
        [
            ("PAC-D1", 3, "2026-12-16T08:00"),
            ("PAC-D2", 3, "2026-12-16T08:10"),
            ("PAC-D3", 3, "2026-12-16T08:20"),
            ("PAC-D4", 3, "2026-12-16T08:30"),
        ],
    )
    client = TestClient(app)
    try:
        # camas caidas: todos los intentos fallan (D4 queda sana para el final)
        for pid in ("PAC-D1", "PAC-D2", "PAC-D3"):
            await _post_control(
                sim_app, {"clave": f"box:{pid}", "fail_next_n": 50}
            )

        # 1) /box/siguiente x2: 6 fallos HTTP -> circuito abierto
        #    (D1: 3 fallos -> pendiente_box; D2: 2 fallos -> abre a mitad)
        r_a = client.post("/box/siguiente")
        assert r_a.json()["paciente_id"] == "PAC-D1"
        assert r_a.json()["estado"] == "pendiente_box"
        r_b = client.post("/box/siguiente")
        assert r_b.json()["paciente_id"] == "PAC-D2"
        assert r_b.json()["estado"] == "pendiente_box"
        assert conector.breaker.circuit_open

        # 2) inmediatamente: 503 rapido con Retry-After, sin llamadas HTTP
        t0 = datetime.now()
        r = client.post("/box/siguiente")
        assert r.status_code == 503
        assert "Retry-After" in r.headers
        assert r.json()["estado"] == "circuit_open"
        assert (datetime.now() - t0).total_seconds() < 1.0

        # 3) GET /cola y POST /eventos siguen funcionando
        assert client.get("/cola", params={"ahora": "2026-12-16T12:00"}).status_code == 200
        ev = client.post(
            "/eventos",
            json={
                "event_id": "EV-MAN",
                "paciente_id": "PAC-D1",
                "tipo": "inicio_atencion",
                "box": "BOX-MAN",
                "fecha_hora": "2026-12-16T10:15",
            },
        )
        assert ev.status_code == 200
        assert ev.json()["aceptados"] == 1

        # la asignacion de PAC-D1 quedo cancelada
        filas = _consultar(
            db,
            "SELECT estado FROM asignaciones_box WHERE paciente_id='PAC-D1'",
        )
        assert filas[-1]["estado"] == "cancelado"

        # 4) +30 min: el circuito ya dejo pasar UN probe; falla y reabre.
        #    El elegible es PAC-D3 (D1 salio de cola, D2/D3 pendientes).
        clock.advance(timedelta(minutes=30))
        r3 = client.post("/box/siguiente")
        assert r3.status_code == 200
        assert r3.json()["paciente_id"] == "PAC-D3"
        assert r3.json()["estado"] == "pendiente_box"
        assert conector.breaker.circuit_open

        # 5) +90 min mas (2 h en total): simulador sano; un probe cierra
        #    el circuito y la siguiente asignacion funciona (PAC-D4).
        clock.advance(timedelta(minutes=90))
        r4 = client.post("/box/siguiente")
        assert r4.status_code == 200
        assert r4.json()["paciente_id"] == "PAC-D4"
        assert r4.json()["estado"] == "inicio_atencion"
        assert r4.json()["box"] is not None
        assert conector.breaker.circuit_open is False
    finally:
        await conector.cerrar()


# ── correccion A1: fila 'intentando' huerfana ────────────────────────────────


async def test_circuit_open_revierte_fila(sim_app, clock, tmp_path, monkeypatch):
    """Breaker abierto con probe_en_curso justo despues del chequeo previo:
    el conector devuelve circuit_open con 0 intentos, la fila 'intentando'
    se revierte y el paciente sigue elegible."""
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "a1.db"
    _sembrar_varios(db, clock, [("PAC-H1", 3, "2026-12-16T08:00")])
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        # forzar estado: circuito abierto con espera vencida y probe en curso
        conector.breaker.circuit_open = True
        conector.breaker.abierto_hasta = clock.now() - timedelta(seconds=1)
        conector.breaker.probe_en_curso = True

        r1 = client.post("/box/siguiente")
        assert r1.status_code == 503
        assert r1.headers.get("Retry-After")
        assert r1.json()["estado"] == "circuit_open"

        # la fila 'intentando' no quedo: no hay asignaciones activas
        filas = _consultar(
            db,
            "SELECT estado FROM asignaciones_box WHERE paciente_id='PAC-H1'",
        )
        assert filas == []

        # breaker sano: el siguiente POST elige al mismo paciente
        conector.breaker.circuit_open = False
        conector.breaker.probe_en_curso = False
        conector.breaker.abierto_hasta = None
        r2 = client.post("/box/siguiente")
        assert r2.status_code == 200
        assert r2.json()["paciente_id"] == "PAC-H1"
        assert r2.json()["estado"] == "inicio_atencion"
    finally:
        await conector.cerrar()


class _ConectorRoto:
    """Conector falso que siempre lanza RuntimeError."""

    def __init__(self, clock):
        from src.conector.camas import CircuitBreaker

        self.breaker = CircuitBreaker(clock)
        self.llamadas = 0

    async def asignar(self, paciente_id, max_intentos=None):
        self.llamadas += 1
        raise RuntimeError("simulador caido")


async def test_excepcion_conector_pendiente_box(
    sim_app, clock, tmp_path, monkeypatch
):
    """Excepcion inesperada del conector -> intento fallido: pendiente_box
    con alerta y respuesta 502 controlada, sin fila en 'intentando'."""
    roto = _ConectorRoto(clock)
    db = tmp_path / "a1exc.db"
    _sembrar_varios(db, clock, [("PAC-X1", 3, "2026-12-16T08:00")])
    client = _api_client(monkeypatch, db, clock, roto)
    try:
        r = client.post("/box/siguiente")
        assert r.status_code == 502
        assert r.json()["estado"] == "pendiente_box"
        assert r.json()["paciente_id"] == "PAC-X1"
        assert roto.llamadas == 1

        filas = _consultar(
            db,
            "SELECT estado, intentos FROM asignaciones_box"
            " WHERE paciente_id='PAC-X1'",
        )
        assert filas[-1]["estado"] == "pendiente_box"
        assert filas[-1]["intentos"] == 1
        alertas = _consultar(
            db,
            "SELECT COUNT(*) c FROM alertas"
            " WHERE tipo='pendiente_box' AND paciente_id='PAC-X1'",
        )
        assert alertas[0]["c"] == 1
        # el paciente sigue en la cola
        cola = client.get("/cola", params={"ahora": "2026-12-16T12:00"}).json()
        assert any(e["paciente_id"] == "PAC-X1" for e in cola)
    finally:
        pass


# ── correccion A3: reintento manual ──────────────────────────────────────────


async def test_reintentar_409_simultaneos(sim_app, clock, tmp_path, monkeypatch):
    """Dos POST /box/reintentar a la vez: el UPDATE condicional deja pasar
    uno solo; el otro responde 409 y el simulador recibe una sola llamada."""
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "r409.db"
    _sembrar_varios(db, clock, [("PAC-R1", 3, "2026-12-16T08:00")])
    client = _api_client(monkeypatch, db, clock, conector)
    transport = httpx.ASGITransport(app=app)
    try:
        # dejar al paciente en pendiente_box
        await _post_control(sim_app, {"clave": "box:PAC-R1", "fail_next_n": 3})
        r0 = client.post("/box/siguiente")
        assert r0.json()["estado"] == "pendiente_box"
        # simulador sano pero lento: el primer reintento tarda en HTTP y el
        # segundo encuentra la fila en 'intentando' -> 409 determinista
        await _post_control(
            sim_app,
            {
                "clave": "box:PAC-R1",
                "fail_next_n": 0,
                "delay_next_n": 1,
                "delay_seconds": 0.5,
            },
        )

        async with httpx.AsyncClient(
            base_url="http://api.test", transport=transport
        ) as aclient:
            r1, r2 = await asyncio.gather(
                aclient.post("/box/reintentar/PAC-R1"),
                aclient.post("/box/reintentar/PAC-R1"),
            )
        codigos = sorted([r1.status_code, r2.status_code])
        assert codigos == [200, 409]
        estado_ok = r1 if r1.status_code == 200 else r2
        assert estado_ok.json()["estado"] == "inicio_atencion"
        perdedor = r2 if r1.status_code == 200 else r1
        assert perdedor.json()["detail"] == "reintento en curso"
    finally:
        await conector.cerrar()


async def test_reintento_fallido_no_duplica_alerta(
    sim_app, clock, tmp_path, monkeypatch
):
    """Dos reintentos manuales fallidos seguidos: una sola alerta
    pendiente_box por paciente (INSERT OR IGNORE + indice unico)."""
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "alerta.db"
    _sembrar_varios(db, clock, [("PAC-A1", 3, "2026-12-16T08:00")])
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        await _post_control(sim_app, {"clave": "box:PAC-A1", "fail_next_n": 10})
        client.post("/box/siguiente")  # pendiente_box
        r1 = client.post("/box/reintentar/PAC-A1")
        assert r1.json()["estado"] == "pendiente_box"
        r2 = client.post("/box/reintentar/PAC-A1")
        assert r2.json()["estado"] == "pendiente_box"
        n = _consultar(
            db,
            "SELECT COUNT(*) c FROM alertas"
            " WHERE tipo='pendiente_box' AND paciente_id='PAC-A1'",
        )[0]["c"]
        assert n == 1
    finally:
        await conector.cerrar()


# ── correccion A3b: circuit_open con intentos > 0 es fallo normal ────────────


class _ConectorCBMitad:
    """Devuelve circuit_open con intentos_realizados=2 (CB abrio a mitad)."""

    def __init__(self, clock):
        from src.conector.camas import CircuitBreaker, ResultadoConector

        self.breaker = CircuitBreaker(clock, threshold=5, wait_secs=60)
        # estado tipico tras abrir a mitad: abierto_hasta vencido y probe
        # en curso, para que Retry-After sea >= 1
        self.breaker.circuit_open = True
        self.breaker.abierto_hasta = clock.now() - timedelta(seconds=1)
        self.breaker.probe_en_curso = True
        self._resultado = ResultadoConector("circuit_open", None, 2)
        self.llamadas = 0

    async def asignar(self, paciente_id, max_intentos=None):
        self.llamadas += 1
        return self._resultado


async def test_circuit_open_con_intentos_es_fallo(
    sim_app, clock, tmp_path, monkeypatch
):
    """circuit_open con intentos_realizados>0 -> pendiente_box (no DELETE),
    intentos sumados, proximo_reintento=abierto_hasta, alerta, 503."""
    roto = _ConectorCBMitad(clock)
    db = tmp_path / "cbmitad.db"
    _sembrar_varios(db, clock, [("PAC-M1", 3, "2026-12-16T08:00")])
    client = _api_client(monkeypatch, db, clock, roto)
    try:
        r = client.post("/box/siguiente")
        assert r.status_code == 503
        assert int(r.headers["Retry-After"]) >= 1
        assert r.json()["estado"] == "pendiente_box"
        assert r.json()["paciente_id"] == "PAC-M1"
        assert roto.llamadas == 1

        fila = _consultar(
            db,
            "SELECT estado, intentos, proximo_reintento FROM asignaciones_box"
            " WHERE paciente_id='PAC-M1'",
        )[0]
        # la fila NO se borro: quedo pendiente_box con los 2 intentos
        assert fila["estado"] == "pendiente_box"
        assert fila["intentos"] == 2
        assert fila["proximo_reintento"] is not None
        n = _consultar(
            db,
            "SELECT COUNT(*) c FROM alertas"
            " WHERE tipo='pendiente_box' AND paciente_id='PAC-M1'",
        )[0]["c"]
        assert n == 1
    finally:
        pass


async def test_reintentar_circuit_open_con_intentos(
    sim_app, clock, tmp_path, monkeypatch
):
    """Mismo caso en /box/reintentar: restaura pendiente_box (no DELETE)
    con intentos sumados y proximo=abierto_hasta."""
    db = tmp_path / "cbmitad2.db"
    _sembrar_varios(db, clock, [("PAC-M2", 3, "2026-12-16T08:00")])
    # fila pendiente_box previa
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO asignaciones_box"
        " (paciente_id, estado, clave_idempotencia, event_id_inicio, intentos)"
        " VALUES ('PAC-M2','pendiente_box','box:PAC-M2','SYS-INICIO-PAC-M2',3)"
    )
    conn.commit()
    conn.close()

    roto = _ConectorCBMitad(clock)
    client = _api_client(monkeypatch, db, clock, roto)
    try:
        r = client.post("/box/reintentar/PAC-M2")
        assert r.status_code == 503
        assert int(r.headers["Retry-After"]) >= 1
        fila = _consultar(
            db,
            "SELECT estado, intentos, proximo_reintento FROM asignaciones_box"
            " WHERE paciente_id='PAC-M2' ORDER BY id DESC LIMIT 1",
        )[0]
        assert fila["estado"] == "pendiente_box"
        assert fila["intentos"] == 5  # 3 previos + 2 del intento fallido
        assert fila["proximo_reintento"] is not None
    finally:
        pass


# ── lote 4: proximo_reintento NULL al resolver la fila ───────────────────────


def _insertar_pendiente_con_proximo(db, pid, proximo):
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO asignaciones_box"
        " (paciente_id, estado, clave_idempotencia, event_id_inicio,"
        "  intentos, proximo_reintento)"
        " VALUES (?, 'pendiente_box', ?, ?, 3, ?)",
        (pid, f"box:{pid}", f"SYS-INICIO-{pid}", proximo),
    )
    conn.commit()
    conn.close()


async def test_asignado_limpia_proximo_reintento(
    sim_app, clock, tmp_path, monkeypatch
):
    """Una fila pendiente_box con proximo_reintento programado que se
    resuelve a 'asignado' queda con proximo_reintento NULL."""
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "null1.db"
    _sembrar_varios(db, clock, [("PAC-N1", 3, "2026-12-16T08:00")])
    proximo = "2026-12-16T10:30:00"
    _insertar_pendiente_con_proximo(db, "PAC-N1", proximo)
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        r = client.post("/box/reintentar/PAC-N1")
        assert r.status_code == 200
        assert r.json()["estado"] == "inicio_atencion"
        fila = _consultar(
            db,
            "SELECT estado, proximo_reintento FROM asignaciones_box"
            " WHERE paciente_id='PAC-N1' ORDER BY id DESC LIMIT 1",
        )[0]
        assert fila["estado"] == "asignado"
        assert fila["proximo_reintento"] is None
    finally:
        await conector.cerrar()


async def test_cancelado_limpia_proximo_reintento(
    sim_app, clock, tmp_path, monkeypatch
):
    """Un inicio_atencion externo cancela la fila pendiente_box y la deja
    con proximo_reintento NULL."""
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "null2.db"
    _sembrar_varios(db, clock, [("PAC-N2", 3, "2026-12-16T08:00")])
    _insertar_pendiente_con_proximo(db, "PAC-N2", "2026-12-16T10:30:00")
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        ev = client.post(
            "/eventos",
            json={
                "event_id": "EV-EXT-N2",
                "paciente_id": "PAC-N2",
                "tipo": "inicio_atencion",
                "box": "BOX-MAN",
                "fecha_hora": "2026-12-16T10:05",
            },
        )
        assert ev.json()["aceptados"] == 1
        fila = _consultar(
            db,
            "SELECT estado, proximo_reintento FROM asignaciones_box"
            " WHERE paciente_id='PAC-N2' ORDER BY id DESC LIMIT 1",
        )[0]
        assert fila["estado"] == "cancelado"
        assert fila["proximo_reintento"] is None
    finally:
        await conector.cerrar()


async def test_bypass_pendiente_box_sin_discrepancia(
    sim_app, clock, tmp_path, monkeypatch
):
    """Un inicio_atencion externo sobre un paciente en pendiente_box es una
    transicion normal (triage -> inicio_atencion): se acepta, cancela la
    asignacion pendiente y NO genera discrepancia (la discrepancia solo
    existe en reconciliacion o en la carrera del paso 11)."""
    conector = ConectorCamas(
        BASE, clock=clock, transport=httpx.ASGITransport(app=sim_app)
    )
    db = tmp_path / "bypass.db"
    _sembrar_varios(db, clock, [("PAC-BP", 3, "2026-12-16T08:00")])
    _insertar_pendiente_con_proximo(db, "PAC-BP", "2026-12-16T10:30:00")
    client = _api_client(monkeypatch, db, clock, conector)
    try:
        ev = client.post(
            "/eventos",
            json={
                "event_id": "EV-BP-1",
                "paciente_id": "PAC-BP",
                "tipo": "inicio_atencion",
                "box": "BOX-MAN",
                "fecha_hora": "2026-12-16T10:05",
            },
        )
        assert ev.json()["aceptados"] == 1
        assert ev.json()["reconciliados"] == 0
        assert _consultar(
            db, "SELECT COUNT(*) c FROM discrepancias_box"
        )[0]["c"] == 0
        assert _consultar(
            db,
            "SELECT estado FROM asignaciones_box"
            " WHERE paciente_id='PAC-BP' ORDER BY id DESC LIMIT 1",
        )[0]["estado"] == "cancelado"
    finally:
        await conector.cerrar()


# ── REC-05: carrera del paso 11 con inicio_atencion externo ──────────────────


class _ConectorEnVuelo:
    """Conector falso que devuelve un resultado fijo solo despues de que el
    test inyecta un inicio_atencion externo: deja la ventana de la carrera
    entre la llamada al conector y la verificacion de pasos 11/12."""

    def __init__(self, clock, resultado):
        from src.conector.camas import CircuitBreaker

        self.breaker = CircuitBreaker(clock)
        self._resultado = resultado
        self.llamado = asyncio.Event()
        self.seguir = asyncio.Event()

    async def asignar(self, paciente_id, max_intentos=None):
        self.llamado.set()
        await self.seguir.wait()
        return self._resultado


async def _carrera_rec05(clock, tmp_path, monkeypatch, resultado, box_ext):
    """POST /box/siguiente en vuelo + POST /eventos inicio_atencion externo
    antes de que el conector responda. Devuelve (respuesta, db)."""
    conector = _ConectorEnVuelo(clock, resultado)
    db = tmp_path / "rec05.db"
    monkeypatch.setenv("URGENCIA_DB", str(db))
    set_clock(clock)
    set_conector(conector)
    _sembrar_varios(db, clock, [("PAC-CX", 3, "2026-12-16T08:00")])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        base_url="http://api.test", transport=transport
    ) as client:
        tarea = asyncio.create_task(client.post("/box/siguiente"))
        await asyncio.wait_for(conector.llamado.wait(), timeout=5)
        ev = await client.post(
            "/eventos",
            json={
                "event_id": "EV-EXT-CX",
                "paciente_id": "PAC-CX",
                "tipo": "inicio_atencion",
                "box": box_ext,
                "fecha_hora": "2026-12-16T10:05",
            },
        )
        assert ev.json()["aceptados"] == 1
        conector.seguir.set()
        resp = await asyncio.wait_for(tarea, timeout=5)
    return resp, db


def _estado_final_rec05(db):
    return {
        "discrepancias": _consultar(
            db, "SELECT * FROM discrepancias_box WHERE paciente_id='PAC-CX'"
        ),
        "cambios_inicio": _consultar(
            db,
            "SELECT * FROM cambios_estado"
            " WHERE paciente_id='PAC-CX' AND estado_nuevo='inicio_atencion'",
        ),
        "sys_inicio": _consultar(
            db,
            "SELECT COUNT(*) c FROM eventos"
            " WHERE event_id='SYS-INICIO-PAC-CX'",
        )[0]["c"],
        "fila": _consultar(
            db,
            "SELECT estado, intentos FROM asignaciones_box"
            " WHERE paciente_id='PAC-CX' ORDER BY id DESC LIMIT 1",
        )[0],
        "alertas_pendiente": _consultar(
            db,
            "SELECT COUNT(*) c FROM alertas"
            " WHERE tipo='pendiente_box' AND paciente_id='PAC-CX'",
        )[0]["c"],
    }


async def test_rec05_box_distinto_genera_discrepancia(
    sim_app, clock, tmp_path, monkeypatch
):
    """(a) El simulador devuelve BOX-99 y el externo registro BOX-1:
    una discrepancia (sistema_camas=BOX-99, evento=BOX-1, event_id del
    externo), respuesta reconciliado, un solo cambio de estado y ningun
    evento SYS-INICIO."""
    resp, db = await _carrera_rec05(
        clock, tmp_path, monkeypatch,
        ResultadoConector("asignado", "BOX-99", 1), "BOX-1",
    )
    assert resp.status_code == 200
    assert resp.json()["estado"] == "reconciliado"
    assert resp.json()["paciente_id"] == "PAC-CX"
    assert resp.json()["box"] == "BOX-1"

    fin = _estado_final_rec05(db)
    assert len(fin["discrepancias"]) == 1
    d = fin["discrepancias"][0]
    assert d["box_sistema_camas"] == "BOX-99"
    assert d["box_evento_triage"] == "BOX-1"
    assert d["event_id"] == "EV-EXT-CX"
    assert len(fin["cambios_inicio"]) == 1
    assert fin["cambios_inicio"][0]["event_id"] == "EV-EXT-CX"
    assert fin["sys_inicio"] == 0
    assert fin["fila"]["estado"] == "cancelado"


async def test_rec05_en_fallo_no_genera_discrepancia(
    sim_app, clock, tmp_path, monkeypatch
):
    """(b) El simulador falla: sin discrepancia, sin alerta, sin evento
    SYS-INICIO; la fila quedo cancelada por el evento externo y la
    respuesta es reconciliado."""
    resp, db = await _carrera_rec05(
        clock, tmp_path, monkeypatch,
        ResultadoConector("pendiente_box", None, 1), "BOX-1",
    )
    assert resp.status_code == 200
    assert resp.json()["estado"] == "reconciliado"
    assert resp.json()["box"] == "BOX-1"

    fin = _estado_final_rec05(db)
    assert fin["discrepancias"] == []
    assert fin["alertas_pendiente"] == 0
    assert fin["sys_inicio"] == 0
    assert len(fin["cambios_inicio"]) == 1
    assert fin["fila"]["estado"] == "cancelado"
    assert fin["fila"]["intentos"] == 0  # el paso 11 no la modifico


async def test_rec05_mismo_box_sin_discrepancia(
    sim_app, clock, tmp_path, monkeypatch
):
    """(c) Mismo box del simulador y del evento externo: sin discrepancia,
    respuesta reconciliado."""
    resp, db = await _carrera_rec05(
        clock, tmp_path, monkeypatch,
        ResultadoConector("asignado", "BOX-1", 1), "BOX-1",
    )
    assert resp.status_code == 200
    assert resp.json()["estado"] == "reconciliado"
    assert resp.json()["box"] == "BOX-1"

    fin = _estado_final_rec05(db)
    assert fin["discrepancias"] == []
    assert fin["sys_inicio"] == 0
    assert len(fin["cambios_inicio"]) == 1
    assert fin["fila"]["estado"] == "cancelado"
