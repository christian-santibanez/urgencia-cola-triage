"""Test diferencial: RepoFalso vs repositorio SQLite real sobre eventos.jsonl."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from src.dominio.clock import AdvancableClock
from src.infra import repositorio
from tests.repo_falso import DATA, RepoFalso

EVENTOS = DATA / "eventos.jsonl"
CORTE_12 = datetime.fromisoformat("2026-12-16T12:00")


def _cargar(ruta, corte=None):
    with open(ruta, encoding="utf-8") as f:
        for linea in f:
            if not linea.strip():
                continue
            raw = json.loads(linea)
            if corte is not None:
                fh = raw.get("fecha_hora")
                if isinstance(fh, str) and datetime.fromisoformat(fh) > corte:
                    continue
            yield raw


def _procesar_sqlite(db_path, corte=None):
    conn = repositorio.conectar(db_path)
    clock = AdvancableClock(CORTE_12)
    conteos = {"aceptados": 0, "duplicados": 0, "rechazados": 0, "reconciliados": 0}
    mapa = {
        "aceptado": "aceptados",
        "duplicado": "duplicados",
        "rechazado": "rechazados",
        "reconciliado": "reconciliados",
    }
    try:
        for raw in _cargar(EVENTOS, corte):
            fh = raw.get("fecha_hora")
            if isinstance(fh, str):
                clock.set(datetime.fromisoformat(fh))
            r = repositorio.procesar_evento_completo(raw, conn, clock)
            conteos[mapa[r.codigo]] += 1
    finally:
        conn.close()
    return conteos


def _conteos_falso(corte=None):
    repo = RepoFalso()
    return repo.procesar_archivo(EVENTOS, corte=corte)


def test_conteos_sqlite_vs_falso_corte_12h(tmp_path):
    c_sql = _procesar_sqlite(tmp_path / "t.db", corte=CORTE_12)
    c_falso = _conteos_falso(corte=CORTE_12)
    assert c_sql == c_falso == {
        "aceptados": 152,
        "duplicados": 5,
        "rechazados": 4,
        "reconciliados": 0,
    }


def test_rechazos_sqlite_vs_falso(tmp_path):
    _procesar_sqlite(tmp_path / "t.db", corte=CORTE_12)
    conn = repositorio.conectar(tmp_path / "t.db")
    try:
        filas = repositorio.listar_rechazados(conn)
    finally:
        conn.close()
    assert {f["event_id"]: f["motivo"] for f in filas} == {
        "EV-9001": "transición inválida: estado=None tipo='alta'",
        "EV-9003": "transición inválida: estado='llegada' tipo='inicio_atencion'",
        "EV-9004": "transición inválida: estado=None tipo='triage'",
        "EV-0111": "transición inválida: estado='llegada' tipo='llegada'",
    }


def test_cola_sqlite_vs_falso_y_ejemplos(tmp_path):
    _procesar_sqlite(tmp_path / "t.db", corte=CORTE_12)
    conn = repositorio.conectar(tmp_path / "t.db")
    try:
        pacientes = repositorio.pacientes_en_cola_consulta(conn, CORTE_12)
        from src.dominio.cola import calcular_cola

        cola_sql = calcular_cola(pacientes, CORTE_12)
    finally:
        conn.close()

    repo = RepoFalso()
    repo.procesar_archivo(EVENTOS, corte=CORTE_12)
    cola_falso = repo.cola(CORTE_12)

    with open(DATA / "ejemplos_aceptacion.json", encoding="utf-8") as f:
        esperada = json.load(f)["dia_completo"]["cola_esperada"]

    assert len(cola_sql) == 25 == len(cola_falso) == len(esperada)
    for e_sql, e_falso, exp in zip(cola_sql, cola_falso, esperada):
        assert e_sql.paciente_id == e_falso.paciente_id == exp["paciente_id"]
        assert e_sql.categoria_efectiva == exp["categoria_efectiva"]
        assert e_sql.escalada == exp["escalada"]
        assert e_sql.escalada == e_falso.escalada


def test_dia_completo_alertas_y_escalamientos_sqlite(tmp_path):
    # dia completo sin corte
    _procesar_sqlite(tmp_path / "t.db", corte=None)
    conn = repositorio.conectar(tmp_path / "t.db")
    try:
        sats = [
            a["fecha_hora"]
            for a in repositorio.listar_alertas(conn, tipo="saturacion_c3")
        ]
        esc = conn.execute(
            "SELECT paciente_id, categoria_original, categoria_nueva,"
            " umbral_alcanzado_en, registrado_en, event_id_disparador"
            " FROM escalamientos"
        ).fetchall()
    finally:
        conn.close()

    with open(DATA / "ejemplos_aceptacion.json", encoding="utf-8") as f:
        esperadas = json.load(f)["dia_completo"][
            "alertas_saturacion_a_lo_largo_del_dia"
        ]
    # DB guarda "%Y-%m-%dT%H:%M:%S"; los esperados vienen sin segundos
    assert [s[:16] for s in sats] == esperadas

    assert len(esc) == 24
    pac104 = next(e for e in esc if e["paciente_id"] == "PAC-104")
    assert pac104["categoria_original"] == 4
    assert pac104["categoria_nueva"] == 3
    assert pac104["umbral_alcanzado_en"] == "2026-12-16T11:00:00"
    assert pac104["registrado_en"] == "2026-12-16T11:08:00"
    assert pac104["event_id_disparador"] == "EV-0133"
