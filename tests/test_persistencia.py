"""Persistencia SQLite: reapertura, reproceso y rollback."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from src.cli.reprocesar import procesar_archivo
from src.dominio.clock import AdvancableClock, FixedClock
from src.infra import repositorio
from tests.conftest import sembrar_paciente
from tests.repo_falso import DATA

EVENTOS = DATA / "eventos.jsonl"
CORTE_12 = datetime.fromisoformat("2026-12-16T12:00")


def _conteos_db(conn):
    return {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in (
            "eventos",
            "eventos_rechazados",
            "cambios_estado",
            "escalamientos",
            "alertas",
        )
    }


def test_reabrir_base_conserva_estado(tmp_path):
    db = tmp_path / "t.db"
    conn = repositorio.conectar(db)
    clock = AdvancableClock(CORTE_12)
    with open(EVENTOS, encoding="utf-8") as f:
        for linea in f:
            raw = json.loads(linea)
            fh = raw.get("fecha_hora")
            if isinstance(fh, str) and datetime.fromisoformat(fh) > CORTE_12:
                break
            if isinstance(fh, str):
                clock.set(datetime.fromisoformat(fh))
            repositorio.procesar_evento_completo(raw, conn, clock)
    conteos_antes = _conteos_db(conn)
    conn.close()

    # reabrir
    conn2 = repositorio.conectar(db)
    try:
        assert _conteos_db(conn2) == conteos_antes
        pacientes = repositorio.pacientes_en_cola_consulta(conn2, CORTE_12)
        from src.dominio.cola import calcular_cola

        cola = calcular_cola(pacientes, CORTE_12)
        assert len(cola) == 25
        assert len(repositorio.listar_alertas(conn2)) > 0
        assert len(repositorio.listar_rechazados(conn2)) == 4

        # reenviar un evento aceptado -> duplicado
        with open(EVENTOS, encoding="utf-8") as f:
            primero = json.loads(f.readline())
        r = repositorio.procesar_evento_completo(primero, conn2, FixedClock(CORTE_12))
        assert r.codigo == "duplicado"
    finally:
        conn2.close()


def _estado_clinico(conn):
    """Estado final clinico: cambios, escalamientos, alertas y cola."""
    cambios = conn.execute(
        "SELECT paciente_id, estado_anterior, estado_nuevo, categoria,"
        " event_id, fecha_hora FROM cambios_estado ORDER BY id"
    ).fetchall()
    esc = conn.execute(
        "SELECT * FROM escalamientos ORDER BY paciente_id"
    ).fetchall()
    alertas = conn.execute("SELECT * FROM alertas ORDER BY id").fetchall()
    pacientes = repositorio.pacientes_en_cola_consulta(conn, CORTE_12)
    from src.dominio.cola import calcular_cola

    cola = calcular_cola(pacientes, CORTE_12)
    return (
        [tuple(r) for r in cambios],
        [tuple(r) for r in esc],
        [tuple(r) for r in alertas],
        [(e.paciente_id, e.categoria_efectiva, e.escalada) for e in cola],
    )


def test_reprocesar_dos_veces_mismo_estado(tmp_path):
    db = tmp_path / "t.db"
    r1 = procesar_archivo(EVENTOS, CORTE_12, db)
    assert r1["conteos"]["aceptados"] == 152
    conn = repositorio.conectar(db)
    estado_antes = _estado_clinico(conn)
    conn.close()

    r2 = procesar_archivo(EVENTOS, CORTE_12, db)
    conn = repositorio.conectar(db)
    try:
        estado_despues = _estado_clinico(conn)
    finally:
        conn.close()

    # El estado clinico final no cambia: mismos cambios de estado,
    # escalamientos, alertas y cola.
    assert estado_antes == estado_despues

    # Segunda pasada: 152 aceptados + 5 duplicados originales = 157
    # duplicados; los 4 rechazados se reevalúan contra el estado final
    # del paciente (R1-09): pueden cambiar de resultado. En este dataset
    # EV-9003 pasa a reconciliado y los otros tres se rechazan con un
    # motivo distinto, por lo que las tablas de auditoria crecen.
    assert r2["conteos"]["duplicados"] == 157
    assert r2["conteos"]["aceptados"] == 0
    assert r2["conteos"]["reconciliados"] == 1
    assert r2["conteos"]["rechazados"] == 3


def test_rollback_ante_error(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    conn = repositorio.conectar(db)
    original = repositorio.aplicar_efectos
    llamadas = {"n": 0}

    def explotador(efectos, conn_, recibido_en):
        llamadas["n"] += 1
        # aplica solo el primer efecto y luego falla
        if efectos:
            conn_.execute(
                "INSERT INTO eventos"
                " (event_id, paciente_id, tipo, fecha_hora, payload_json, recibido_en)"
                " VALUES (?,?,?,?,?,?)",
                (
                    efectos[0].event_id,
                    efectos[0].paciente_id,
                    efectos[0].tipo,
                    efectos[0].fecha_hora.strftime("%Y-%m-%dT%H:%M:%S"),
                    "{}",
                    "2026-12-16T10:00:00",
                ),
            )
        raise RuntimeError("fallo simulado a mitad de evento")

    monkeypatch.setattr(repositorio, "aplicar_efectos", explotador)
    raw = {
        "event_id": "EV-FAIL",
        "paciente_id": "PAC-F",
        "tipo": "llegada",
        "fecha_hora": "2026-12-16T10:00",
    }
    with pytest.raises(RuntimeError):
        repositorio.procesar_evento_completo(raw, conn, FixedClock(CORTE_12))
    monkeypatch.setattr(repositorio, "aplicar_efectos", original)

    # no queda nada a medias
    assert conn.execute("SELECT COUNT(*) FROM eventos").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cambios_estado").fetchone()[0] == 0
    conn.close()


def test_b1_b2_b2_dos_discrepancias(tmp_path):
    """REC-03: paciente en inicio_atencion con box B1; dos eventos
    inicio_atencion con box B2 y event_id distintos -> 2 filas en
    discrepancias_box, ambas (B1, B2); box_actual sigue siendo B1."""
    db = tmp_path / "rec03.db"
    conn = repositorio.conectar(db)
    try:
        sembrar_paciente(
            conn, "PAC-R3", categoria=3,
            fh_llegada="2026-12-16T09:00", fh_triage="2026-12-16T09:05",
        )
        ini = {
            "paciente_id": "PAC-R3",
            "tipo": "inicio_atencion",
            "fecha_hora": "2026-12-16T10:00",
        }
        r1 = repositorio.procesar_evento_completo(
            {**ini, "event_id": "EV-R3-B1", "box": "B1"}, conn,
            FixedClock(datetime(2026, 12, 16, 10, 0)),
        )
        assert r1.codigo == "aceptado"
        for eid, fh in (("EV-R3-B2a", "2026-12-16T10:10"),
                        ("EV-R3-B2b", "2026-12-16T10:20")):
            r = repositorio.procesar_evento_completo(
                {**ini, "event_id": eid, "box": "B2", "fecha_hora": fh},
                conn, FixedClock(datetime.fromisoformat(fh)),
            )
            assert r.codigo == "reconciliado"

        disc = conn.execute(
            "SELECT box_sistema_camas, box_evento_triage, event_id"
            " FROM discrepancias_box WHERE paciente_id='PAC-R3'"
            " ORDER BY id"
        ).fetchall()
        assert [tuple(d) for d in disc] == [
            ("B1", "B2", "EV-R3-B2a"),
            ("B1", "B2", "EV-R3-B2b"),
        ]
        # box canonico sin cambios: el del primer inicio_atencion
        fila = conn.execute(
            "SELECT e.payload_json FROM cambios_estado c"
            " JOIN eventos e ON e.event_id = c.event_id"
            " WHERE c.paciente_id='PAC-R3'"
            " AND c.estado_nuevo='inicio_atencion'"
            " ORDER BY c.id DESC LIMIT 1"
        ).fetchone()
        assert json.loads(fila["payload_json"])["box"] == "B1"
        # un solo cambio de estado a inicio_atencion
        n = conn.execute(
            "SELECT COUNT(*) FROM cambios_estado"
            " WHERE paciente_id='PAC-R3' AND estado_nuevo='inicio_atencion'"
        ).fetchone()[0]
        assert n == 1
    finally:
        conn.close()


def test_cli_salida_corte_12(tmp_path, capsys):
    db = tmp_path / "cli.db"
    from src.cli.reprocesar import main

    rc = main(
        [
            str(EVENTOS),
            "--corte",
            "2026-12-16T12:00:00",
            "--db",
            str(db),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "aceptados:     152" in out
    assert "duplicados:    5" in out
    assert "rechazados:    4" in out
    assert "reconciliados: 0" in out
    assert "total:         161" in out
    assert "cola (25 pacientes):" in out
