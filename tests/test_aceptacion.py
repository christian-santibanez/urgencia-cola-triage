"""Criterios de aceptacion sobre data/eventos.jsonl con RepoFalso (sin SQLite)."""
import json
from datetime import datetime
from pathlib import Path

from tests.repo_falso import DATA, RepoFalso

EVENTOS = DATA / "eventos.jsonl"
EJEMPLOS = DATA / "ejemplos_aceptacion.json"
CORTE_12 = datetime.fromisoformat("2026-12-16T12:00")


def _repo_hasta_12h():
    repo = RepoFalso()
    repo.procesar_archivo(EVENTOS, corte=CORTE_12)
    return repo


def _ejemplos():
    with open(EJEMPLOS, encoding="utf-8") as f:
        return json.load(f)


def test_dia_completo_conteos():
    repo = RepoFalso()
    c = repo.procesar_archivo(EVENTOS, corte=CORTE_12)
    assert c == {
        "aceptados": 152,
        "duplicados": 5,
        "rechazados": 4,
        "reconciliados": 0,
    }
    assert sum(c.values()) == 161


def test_dia_completo_rechazos_motivos_exactos():
    repo = _repo_hasta_12h()
    motivos = {
        r.event_id: r.motivo
        for r in repo.rechazos
        if r.event_id is not None
    }
    assert motivos == {
        "EV-9001": "transición inválida: estado=None tipo='alta'",
        "EV-9003": "transición inválida: estado='llegada' tipo='inicio_atencion'",
        "EV-9004": "transición inválida: estado=None tipo='triage'",
        "EV-0111": "transición inválida: estado='llegada' tipo='llegada'",
    }
    assert {r.event_id for r in repo.rechazos} == {
        "EV-9001",
        "EV-9003",
        "EV-9004",
        "EV-0111",
    }


def test_dia_completo_cola_12h():
    repo = _repo_hasta_12h()
    cola = repo.cola(CORTE_12)
    esperada = _ejemplos()["dia_completo"]["cola_esperada"]
    assert len(cola) == 25
    assert len(cola) == len(esperada)
    for entrada, exp in zip(cola, esperada):
        assert entrada.paciente_id == exp["paciente_id"]
        assert entrada.categoria_efectiva == exp["categoria_efectiva"]
        assert entrada.escalada == exp["escalada"]


def test_11_alertas_saturacion():
    repo = RepoFalso()
    repo.procesar_archivo(EVENTOS)  # dia completo, sin corte
    esperadas = _ejemplos()["dia_completo"][
        "alertas_saturacion_a_lo_largo_del_dia"
    ]
    obtenidas = [a.isoformat(timespec="minutes") for a in repo.alertas_saturacion()]
    assert obtenidas == esperadas


def test_ca1_orden_pac101_104_a_1105():
    repo = RepoFalso()
    corte = datetime.fromisoformat("2026-12-16T11:05")
    repo.procesar_archivo(EVENTOS, corte=corte)
    cola = repo.cola(corte)
    sub = [e for e in cola if e.paciente_id in {"PAC-101", "PAC-102", "PAC-103", "PAC-104"}]
    assert [(e.paciente_id, e.categoria_efectiva, e.escalada) for e in sub] == [
        ("PAC-103", 2, False),
        ("PAC-104", 3, True),
        ("PAC-101", 3, False),
        ("PAC-102", 4, False),
    ]


def test_ca2_motivo_pac104():
    repo = RepoFalso()
    corte = datetime.fromisoformat("2026-12-16T11:05")
    repo.procesar_archivo(EVENTOS, corte=corte)
    entrada = next(
        e for e in repo.cola(corte) if e.paciente_id == "PAC-104"
    )
    assert entrada.motivo == (
        "escalada de C4 a C3: espera 245 min > 2 x 120 min"
    )


def test_ca3_idempotencia():
    repo = RepoFalso()
    raw = {
        "event_id": "EV-T1",
        "paciente_id": "PAC-T1",
        "tipo": "llegada",
        "fecha_hora": "2026-12-16T06:00",
    }
    r1 = repo.procesar(dict(raw))
    r2 = repo.procesar(dict(raw))
    assert r1.codigo == "aceptado"
    assert r2.codigo == "duplicado"
    n_eventos = sum(1 for e in repo.eventos.values() if e.event_id == "EV-T1")
    assert n_eventos == 1
    assert repo.estado["PAC-T1"] == "llegada"


def test_ca4_alta_antes_de_triage_rechazada():
    repo = RepoFalso()
    repo.procesar(
        {
            "event_id": "EV-A1",
            "paciente_id": "PAC-A1",
            "tipo": "llegada",
            "fecha_hora": "2026-12-16T06:00",
        }
    )
    r = repo.procesar(
        {
            "event_id": "EV-A2",
            "paciente_id": "PAC-A1",
            "tipo": "alta",
            "fecha_hora": "2026-12-16T06:05",
        }
    )
    assert r.codigo == "rechazado"
    assert r.efectos[0].motivo == (
        "transición inválida: estado='llegada' tipo='alta'"
    )
    assert repo.estado["PAC-A1"] == "llegada"
    assert repo.rechazos[-1].event_id == "EV-A2"


def test_evento_rechazado_reevaluado():
    repo = RepoFalso()
    triage = {
        "event_id": "EV-R1",
        "paciente_id": "PAC-R1",
        "tipo": "triage",
        "categoria": 3,
        "fecha_hora": "2026-12-16T06:10",
    }
    # sin llegada previa -> rechazado
    r1 = repo.procesar(dict(triage))
    assert r1.codigo == "rechazado"
    assert r1.efectos[0].motivo == (
        "transición inválida: estado=None tipo='triage'"
    )
    # el event_id rechazado NO esta en el store de idempotencia
    assert "EV-R1" not in repo.eventos
    # llega la llegada; el mismo evento se reevalua y ahora se acepta
    repo.procesar(
        {
            "event_id": "EV-R0",
            "paciente_id": "PAC-R1",
            "tipo": "llegada",
            "fecha_hora": "2026-12-16T06:00",
        }
    )
    r2 = repo.procesar(dict(triage))
    assert r2.codigo == "aceptado"
    assert repo.estado["PAC-R1"] == "triage"


def test_24_escalamientos_dia_completo():
    repo = RepoFalso()
    repo.procesar_archivo(EVENTOS)  # dia completo
    assert len(repo.escalamientos) == 24
    pac104 = next(
        e for e in repo.escalamientos if e.paciente_id == "PAC-104"
    )
    assert pac104.categoria_original == 4
    assert pac104.categoria_nueva == 3
    assert pac104.umbral_alcanzado_en == datetime(2026, 12, 16, 11, 0)
    # detectado por EV-0133 (alta de PAC-236) a las 11:08
    assert pac104.event_id_disparador == "EV-0133"
    assert pac104.registrado_en == datetime(2026, 12, 16, 11, 8)


def test_reconciliacion_no_cuenta_como_aceptado_ni_duplica():
    repo = RepoFalso()
    base = "2026-12-16T06:00"
    repo.procesar(
        {"event_id": "E1", "paciente_id": "P1", "tipo": "llegada", "fecha_hora": base}
    )
    repo.procesar(
        {
            "event_id": "E2",
            "paciente_id": "P1",
            "tipo": "triage",
            "categoria": 3,
            "fecha_hora": "2026-12-16T06:10",
        }
    )
    repo.procesar(
        {
            "event_id": "E3",
            "paciente_id": "P1",
            "tipo": "inicio_atencion",
            "box": "BOX-1",
            "fecha_hora": "2026-12-16T07:00",
        }
    )
    # mismo box -> reconciliado sin discrepancia
    r = repo.procesar(
        {
            "event_id": "E4",
            "paciente_id": "P1",
            "tipo": "inicio_atencion",
            "box": "BOX-1",
            "fecha_hora": "2026-12-16T07:05",
        }
    )
    assert r.codigo == "reconciliado"
    assert repo.discrepancias == []
    assert repo.estado["P1"] == "inicio_atencion"
    assert repo.box_actual["P1"] == "BOX-1"
    # reenvio del mismo event_id -> duplicado
    r2 = repo.procesar(
        {
            "event_id": "E4",
            "paciente_id": "P1",
            "tipo": "inicio_atencion",
            "box": "BOX-1",
            "fecha_hora": "2026-12-16T07:05",
        }
    )
    assert r2.codigo == "duplicado"
    # box distinto -> discrepancia
    r3 = repo.procesar(
        {
            "event_id": "E5",
            "paciente_id": "P1",
            "tipo": "inicio_atencion",
            "box": "BOX-2",
            "fecha_hora": "2026-12-16T07:10",
        }
    )
    assert r3.codigo == "reconciliado"
    assert len(repo.discrepancias) == 1
    assert repo.discrepancias[0].box_sistema_camas == "BOX-1"
    assert repo.discrepancias[0].box_evento_triage == "BOX-2"
    assert repo.box_actual["P1"] == "BOX-1"
