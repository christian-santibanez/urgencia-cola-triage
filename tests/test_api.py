"""Tests de la API real (FastAPI TestClient) con SQLite temporal."""
import json
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.deps import set_clock
from src.api.main import app
from src.dominio.clock import FixedClock
from tests.repo_falso import DATA

EVENTOS = DATA / "eventos.jsonl"
CORTE_12 = "2026-12-16T12:00:00"
AHORA_1105 = "2026-12-16T11:05:00"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("URGENCIA_DB", str(tmp_path / "test.db"))
    set_clock(FixedClock(datetime(2026, 12, 16, 12, 0)))
    yield TestClient(app)


def _cargar_hasta(corte_str):
    corte = datetime.fromisoformat(corte_str)
    eventos = []
    with open(EVENTOS, encoding="utf-8") as f:
        for linea in f:
            if not linea.strip():
                continue
            raw = json.loads(linea)
            fh = raw.get("fecha_hora")
            if isinstance(fh, str) and datetime.fromisoformat(fh) <= corte:
                eventos.append(raw)
    return eventos


def _cargar_todos():
    with open(EVENTOS, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def test_422_cuerpo_no_objeto_ni_lista(client):
    for cuerpo in ("texto", 42, 3.14, None):
        r = client.post("/eventos", json=cuerpo)
        assert r.status_code == 422, cuerpo


def test_item_no_dict_es_rechazado(client):
    r = client.post("/eventos", json=[{"event_id": "E1"}, "no-es-dict", 7])
    assert r.status_code == 200
    data = r.json()
    assert data["rechazados"]
    assert all("motivo" in x for x in data["rechazados"])


def test_dc2_conteos_api(client):
    eventos = _cargar_hasta(CORTE_12)
    assert len(eventos) == 161
    r = client.post("/eventos", json=eventos)
    assert r.status_code == 200
    data = r.json()
    assert data["aceptados"] == 152
    assert data["duplicados"] == 5
    assert data["reconciliados"] == 0
    assert len(data["rechazados"]) == 4
    motivos = {x["event_id"]: x["motivo"] for x in data["rechazados"]}
    assert motivos == {
        "EV-9001": "transición inválida: estado=None tipo='alta'",
        "EV-9003": "transición inválida: estado='llegada' tipo='inicio_atencion'",
        "EV-9004": "transición inválida: estado=None tipo='triage'",
        "EV-0111": "transición inválida: estado='llegada' tipo='llegada'",
    }


def test_dc1_cola_api(client):
    client.post("/eventos", json=_cargar_hasta(CORTE_12))
    r = client.get("/cola", params={"ahora": CORTE_12})
    assert r.status_code == 200
    cola = r.json()
    with open(DATA / "ejemplos_aceptacion.json", encoding="utf-8") as f:
        esperada = json.load(f)["dia_completo"]["cola_esperada"]
    assert len(cola) == 25
    for e, exp in zip(cola, esperada):
        assert e["paciente_id"] == exp["paciente_id"]
        assert e["categoria_efectiva"] == exp["categoria_efectiva"]
        assert e["escalada"] == exp["escalada"]


def test_ca1_y_ca2_api(client):
    client.post("/eventos", json=_cargar_hasta("2026-12-16T11:05:00"))
    r = client.get("/cola", params={"ahora": AHORA_1105})
    cola = r.json()
    sub = [
        e
        for e in cola
        if e["paciente_id"] in {"PAC-101", "PAC-102", "PAC-103", "PAC-104"}
    ]
    assert [
        (e["paciente_id"], e["categoria_efectiva"], e["escalada"])
        for e in sub
    ] == [
        ("PAC-103", 2, False),
        ("PAC-104", 3, True),
        ("PAC-101", 3, False),
        ("PAC-102", 4, False),
    ]
    pac104 = next(e for e in sub if e["paciente_id"] == "PAC-104")
    assert pac104["motivo"] == (
        "escalada de C4 a C3: espera 245 min > 2 x 120 min"
    )


def test_ca3_idempotencia_api(client):
    evento = {
        "event_id": "EV-X1",
        "paciente_id": "PAC-X1",
        "tipo": "llegada",
        "fecha_hora": "2026-12-16T06:00",
    }
    r1 = client.post("/eventos", json=evento)
    assert r1.json()["aceptados"] == 1
    r2 = client.post("/eventos", json=evento)
    data = r2.json()
    assert data["duplicados"] == 1
    assert data["aceptados"] == 0


def test_ca4_rechazo_api(client):
    client.post(
        "/eventos",
        json={
            "event_id": "EV-C1",
            "paciente_id": "PAC-C1",
            "tipo": "llegada",
            "fecha_hora": "2026-12-16T06:00",
        },
    )
    r = client.post(
        "/eventos",
        json={
            "event_id": "EV-C2",
            "paciente_id": "PAC-C1",
            "tipo": "alta",
            "fecha_hora": "2026-12-16T06:05",
        },
    )
    data = r.json()
    assert len(data["rechazados"]) == 1
    assert data["rechazados"][0]["motivo"] == (
        "transición inválida: estado='llegada' tipo='alta'"
    )
    r2 = client.get("/rechazados")
    assert any(
        x["event_id"] == "EV-C2" for x in r2.json()
    )


def test_alertas_api_dia_completo(client):
    client.post("/eventos", json=_cargar_todos())
    r = client.get("/alertas", params={"tipo": "saturacion_c3"})
    sats = [a["fecha_hora"][:16].replace(" ", "T") for a in r.json()]
    with open(DATA / "ejemplos_aceptacion.json", encoding="utf-8") as f:
        esperadas = json.load(f)["dia_completo"][
            "alertas_saturacion_a_lo_largo_del_dia"
        ]
    assert sats == esperadas


def test_resultados_por_item(client):
    lote = [
        {
            "event_id": "EV-A",
            "paciente_id": "PAC-A",
            "tipo": "llegada",
            "fecha_hora": "2026-12-16T06:00",
        },
        {
            "event_id": "EV-A",
            "paciente_id": "PAC-A",
            "tipo": "llegada",
            "fecha_hora": "2026-12-16T06:00",
        },
        {
            "event_id": "EV-B",
            "paciente_id": "PAC-B",
            "tipo": "alta",
            "fecha_hora": "2026-12-16T06:05",
        },
    ]
    r = client.post("/eventos", json=lote)
    assert r.status_code == 200
    data = r.json()
    assert data["aceptados"] == 1
    assert data["duplicados"] == 1
    assert len(data["rechazados"]) == 1
    assert data["resultados"] == [
        {"event_id": "EV-A", "resultado": "aceptado", "motivo": None},
        {"event_id": "EV-A", "resultado": "duplicado", "motivo": None},
        {
            "event_id": "EV-B",
            "resultado": "rechazado",
            "motivo": "transición inválida: estado=None tipo='alta'",
        },
    ]


def test_rechazo_sin_ids_se_persiste_y_lista(client):
    r = client.post(
        "/eventos",
        json={"tipo": "llegada", "fecha_hora": "2026-12-16T06:00"},
    )
    assert r.status_code == 200
    assert r.json()["rechazados"][0]["motivo"] == (
        "campo requerido ausente: event_id"
    )
    r2 = client.get("/rechazados")
    fila = r2.json()[-1]
    assert fila["event_id"] is None
    assert fila["motivo"] == "campo requerido ausente: event_id"


def test_paciente_historial_y_404(client):
    client.post(
        "/eventos",
        json={
            "event_id": "EV-H1",
            "paciente_id": "PAC-H1",
            "tipo": "llegada",
            "fecha_hora": "2026-12-16T06:00",
        },
    )
    r = client.get("/pacientes/PAC-H1")
    assert r.status_code == 200
    data = r.json()
    for clave in (
        "eventos",
        "cambios_estado",
        "escalamientos",
        "discrepancias",
        "alertas",
        "asignacion_box",
    ):
        assert clave in data
    assert data["eventos"][0]["event_id"] == "EV-H1"
    assert client.get("/pacientes/PAC-INEXISTENTE").status_code == 404


def test_cola_incluye_box_estado_null(client):
    client.post(
        "/eventos",
        json=[
            {
                "event_id": "EV-Q1",
                "paciente_id": "PAC-Q1",
                "tipo": "llegada",
                "fecha_hora": "2026-12-16T06:00",
            },
            {
                "event_id": "EV-Q2",
                "paciente_id": "PAC-Q1",
                "tipo": "triage",
                "categoria": 3,
                "fecha_hora": "2026-12-16T06:10",
            },
        ],
    )
    r = client.get("/cola", params={"ahora": "2026-12-16T07:00"})
    entrada = next(e for e in r.json() if e["paciente_id"] == "PAC-Q1")
    assert entrada["box_estado"] is None


def test_alertas_filtros(client):
    client.post("/eventos", json=_cargar_todos())
    r = client.get(
        "/alertas",
        params={"tipo": "saturacion_c3", "desde": "2026-12-16T10:00", "hasta": "2026-12-16T14:00"},
    )
    horas = [a["fecha_hora"][:16] for a in r.json()]
    assert horas == [
        "2026-12-16T10:06",
        "2026-12-16T11:08",
        "2026-12-16T12:08",
        "2026-12-16T13:09",
    ]
