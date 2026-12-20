"""Repositorio SQLite (sqlite3 sincrono, isolation_level=None).

Cada evento se procesa en una unica transaccion BEGIN IMMEDIATE que
comprende: leer el contexto completo, motor.procesar() y aplicar efectos.
Una conexion por request/hilo; nunca compartida entre hilos.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from src.dominio import motor
from src.dominio.clock import Clock
from src.dominio.estados import (
    CancelarAsignacionBox,
    Contexto,
    InsertarAlerta,
    InsertarCambioEstado,
    InsertarDiscrepancia,
    InsertarEscalamiento,
    InsertarEvento,
    InsertarRechazo,
    PacienteEnCola,
    ResultadoProcesamiento,
)

_SCHEMA = (
    Path(__file__).resolve().parents[2] / "db" / "schema.sql"
)


def _fmt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _parse(s: str | None) -> datetime | None:
    if s is None:
        return None
    return datetime.fromisoformat(s)


def conectar(ruta: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(ruta), isolation_level=None, timeout=30, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    with open(_SCHEMA, encoding="utf-8") as f:
        conn.executescript(f.read())
    return conn


# ── Lectura de contexto (dentro de BEGIN IMMEDIATE) ─────────────────────────


def leer_contexto(
    conn: sqlite3.Connection,
    paciente_id: str | None,
    event_id: str | None,
    corte: datetime,
) -> Contexto:
    estado_actual = None
    box_actual = None
    if paciente_id is not None:
        fila = conn.execute(
            "SELECT estado_nuevo FROM cambios_estado"
            " WHERE paciente_id = ? ORDER BY id DESC LIMIT 1",
            (paciente_id,),
        ).fetchone()
        if fila is not None:
            estado_actual = fila["estado_nuevo"]

        # box canonico: payload del evento que origino el inicio_atencion
        fila_ini = conn.execute(
            "SELECT e.payload_json FROM cambios_estado c"
            " JOIN eventos e ON e.event_id = c.event_id"
            " WHERE c.paciente_id = ? AND c.estado_nuevo = 'inicio_atencion'"
            " ORDER BY c.id DESC LIMIT 1",
            (paciente_id,),
        ).fetchone()
        if fila_ini is not None:
            box_actual = json.loads(fila_ini["payload_json"]).get("box")

    asignacion_activa = False
    if paciente_id is not None:
        asignacion_activa = (
            conn.execute(
                "SELECT 1 FROM asignaciones_box"
                " WHERE paciente_id = ?"
                " AND estado IN ('intentando','pendiente_box')",
                (paciente_id,),
            ).fetchone()
            is not None
        )

    event_id_ya_existe = False
    if event_id is not None:
        event_id_ya_existe = (
            conn.execute(
                "SELECT 1 FROM eventos WHERE event_id = ?", (event_id,)
            ).fetchone()
            is not None
        )

    pacientes_en_cola = [
        PacienteEnCola(
            paciente_id=f["paciente_id"],
            categoria=f["categoria"],
            hora_triage=_parse(f["fecha_hora"]),
        )
        for f in conn.execute(
            "SELECT cs.paciente_id, cs.categoria, cs.fecha_hora"
            " FROM cambios_estado cs"
            " WHERE cs.estado_nuevo = 'triage'"
            "   AND cs.fecha_hora <= ?"
            "   AND cs.paciente_id NOT IN ("
            "       SELECT paciente_id FROM cambios_estado"
            "       WHERE estado_nuevo IN"
            "             ('inicio_atencion','alta','hospitalizacion')"
            "         AND fecha_hora <= ?"
            "   )",
            (_fmt(corte), _fmt(corte)),
        )
    ]

    fila_ult = conn.execute(
        "SELECT MAX(fecha_hora) AS m FROM alertas WHERE tipo = 'saturacion_c3'"
    ).fetchone()
    ultima_saturacion = _parse(fila_ult["m"]) if fila_ult else None

    escalados = frozenset(
        r["paciente_id"] for r in conn.execute("SELECT paciente_id FROM escalamientos")
    )
    alertas_tiempo = frozenset(
        r["paciente_id"]
        for r in conn.execute(
            "SELECT paciente_id FROM alertas"
            " WHERE tipo = 'tiempo_excedido' AND paciente_id IS NOT NULL"
        )
    )

    return Contexto(
        estado_actual=estado_actual,
        pacientes_en_cola=pacientes_en_cola,
        ultima_alerta_saturacion=ultima_saturacion,
        event_id_ya_existe=event_id_ya_existe,
        box_actual=box_actual,
        asignacion_activa=asignacion_activa,
        escalados=escalados,
        alertas_tiempo_excedido=alertas_tiempo,
    )


# ── Aplicacion de efectos ────────────────────────────────────────────────────


def aplicar_efectos(
    efectos: list, conn: sqlite3.Connection, recibido_en: datetime
) -> None:
    recibido = _fmt(recibido_en)

    # InsertarEvento siempre primero (FK de cambios_estado/escalamientos).
    for efecto in efectos:
        if isinstance(efecto, InsertarEvento):
            _insertar_evento(efecto, conn, recibido)
    for efecto in efectos:
        if isinstance(efecto, InsertarEvento):
            continue
        _aplicar_efecto(efecto, conn, recibido)


def _insertar_evento(e: InsertarEvento, conn, recibido: str) -> None:
    conn.execute(
        "INSERT INTO eventos"
        " (event_id, paciente_id, tipo, fecha_hora, payload_json, recibido_en)"
        " VALUES (?,?,?,?,?,?)",
        (
            e.event_id,
            e.paciente_id,
            e.tipo,
            _fmt(e.fecha_hora),
            json.dumps(e.payload, ensure_ascii=False),
            recibido,
        ),
    )


def _aplicar_efecto(efecto, conn, recibido: str) -> None:
    if isinstance(efecto, InsertarCambioEstado):
        conn.execute(
            "INSERT INTO cambios_estado"
            " (paciente_id, estado_anterior, estado_nuevo, categoria,"
            "  event_id, fecha_hora)"
            " VALUES (?,?,?,?,?,?)",
            (
                efecto.paciente_id,
                efecto.estado_anterior,
                efecto.estado_nuevo,
                efecto.categoria,
                efecto.event_id,
                _fmt(efecto.fecha_hora),
            ),
        )
    elif isinstance(efecto, InsertarEscalamiento):
        conn.execute(
            "INSERT OR IGNORE INTO escalamientos"
            " (paciente_id, categoria_original, categoria_nueva,"
            "  umbral_alcanzado_en, registrado_en, event_id_disparador)"
            " VALUES (?,?,?,?,?,?)",
            (
                efecto.paciente_id,
                efecto.categoria_original,
                efecto.categoria_nueva,
                _fmt(efecto.umbral_alcanzado_en),
                _fmt(efecto.registrado_en),
                efecto.event_id_disparador,
            ),
        )
    elif isinstance(efecto, InsertarAlerta):
        conn.execute(
            "INSERT OR IGNORE INTO alertas"
            " (tipo, paciente_id, fecha_hora, hora_cruce_determinista,"
            "  payload_json)"
            " VALUES (?,?,?,?,?)",
            (
                efecto.tipo,
                efecto.paciente_id,
                _fmt(efecto.fecha_hora),
                _fmt(efecto.hora_cruce_determinista),
                json.dumps(efecto.payload, ensure_ascii=False),
            ),
        )
    elif isinstance(efecto, InsertarRechazo):
        conn.execute(
            "INSERT OR IGNORE INTO eventos_rechazados"
            " (event_id, paciente_id, tipo, fecha_hora, payload_json,"
            "  motivo, recibido_en)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                efecto.event_id,
                efecto.paciente_id,
                efecto.tipo or "",
                efecto.fecha_hora or recibido,
                json.dumps(efecto.payload, ensure_ascii=False),
                efecto.motivo,
                recibido,
            ),
        )
    elif isinstance(efecto, CancelarAsignacionBox):
        conn.execute(
            "UPDATE asignaciones_box SET estado = 'cancelado',"
            " proximo_reintento = NULL"
            " WHERE paciente_id = ? AND estado IN ('intentando','pendiente_box')",
            (efecto.paciente_id,),
        )
    elif isinstance(efecto, InsertarDiscrepancia):
        conn.execute(
            "INSERT INTO discrepancias_box"
            " (paciente_id, box_sistema_camas, box_evento_triage,"
            "  event_id, fecha_hora)"
            " VALUES (?,?,?,?,?)",
            (
                efecto.paciente_id,
                efecto.box_sistema_camas,
                efecto.box_evento_triage,
                efecto.event_id,
                _fmt(efecto.fecha_hora),
            ),
        )
    else:
        raise TypeError(f"Efecto desconocido: {efecto!r}")


# ── Procesamiento completo de un evento ──────────────────────────────────────


def procesar_evento_completo(
    evento_raw: dict, conn: sqlite3.Connection, clock: Clock
) -> ResultadoProcesamiento:
    conn.execute("BEGIN IMMEDIATE")
    try:
        paciente_id = evento_raw.get("paciente_id")
        event_id = evento_raw.get("event_id")
        # corte de cola = fecha_hora del evento si es parseable; si no, ahora
        fh = evento_raw.get("fecha_hora")
        corte = _parse(fh) if isinstance(fh, str) else clock.now()
        if corte is None:
            corte = clock.now()
        ctx = leer_contexto(
            conn,
            paciente_id if isinstance(paciente_id, str) else None,
            event_id if isinstance(event_id, str) else None,
            corte,
        )
        resultado = motor.procesar(evento_raw, ctx)
        aplicar_efectos(resultado.efectos, conn, clock.now())
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return resultado


# ── Consultas de solo lectura (API) ──────────────────────────────────────────


def pacientes_en_cola_consulta(
    conn: sqlite3.Connection, corte: datetime
) -> list[PacienteEnCola]:
    return leer_contexto(conn, None, None, corte).pacientes_en_cola


def listar_alertas(
    conn: sqlite3.Connection,
    tipo: str | None = None,
    desde: datetime | None = None,
    hasta: datetime | None = None,
) -> list[dict]:
    sql = "SELECT * FROM alertas WHERE 1=1"
    params: list = []
    if tipo is not None:
        sql += " AND tipo = ?"
        params.append(tipo)
    if desde is not None:
        sql += " AND fecha_hora >= ?"
        params.append(_fmt(desde))
    if hasta is not None:
        sql += " AND fecha_hora <= ?"
        params.append(_fmt(hasta))
    sql += " ORDER BY fecha_hora, id"
    return [dict(r) for r in conn.execute(sql, params)]


def listar_rechazados(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM eventos_rechazados ORDER BY id"
        )
    ]


def estados_asignacion(
    conn: sqlite3.Connection, paciente_ids: list[str]
) -> dict[str, str | None]:
    """Estado operativo de box por paciente (solo filas activas)."""
    resultado: dict[str, str | None] = {pid: None for pid in paciente_ids}
    if not paciente_ids:
        return resultado
    marks = ",".join("?" for _ in paciente_ids)
    for fila in conn.execute(
        f"SELECT paciente_id, estado FROM asignaciones_box"
        f" WHERE paciente_id IN ({marks})"
        f" AND estado IN ('intentando','pendiente_box')",
        paciente_ids,
    ):
        resultado[fila["paciente_id"]] = fila["estado"]
    return resultado


def paciente_existe(conn: sqlite3.Connection, paciente_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM eventos WHERE paciente_id = ? LIMIT 1",
            (paciente_id,),
        ).fetchone()
        is not None
    )


def historial_paciente(conn: sqlite3.Connection, paciente_id: str) -> dict:
    def _rows(sql, params=(paciente_id,)):
        return [dict(r) for r in conn.execute(sql, params)]

    return {
        "paciente_id": paciente_id,
        "eventos": _rows(
            "SELECT * FROM eventos WHERE paciente_id = ? ORDER BY fecha_hora, event_id"
        ),
        "cambios_estado": _rows(
            "SELECT * FROM cambios_estado WHERE paciente_id = ? ORDER BY id"
        ),
        "escalamientos": _rows(
            "SELECT * FROM escalamientos WHERE paciente_id = ? ORDER BY id"
        ),
        "discrepancias": _rows(
            "SELECT * FROM discrepancias_box WHERE paciente_id = ? ORDER BY id"
        ),
        "alertas": _rows(
            "SELECT * FROM alertas WHERE paciente_id = ? ORDER BY fecha_hora, id"
        ),
        "asignacion_box": _rows(
            "SELECT * FROM asignaciones_box WHERE paciente_id = ? ORDER BY id DESC LIMIT 1"
        ),
    }


# ── Asignaciones de box (pasos 3-8 y 11-12 de design.md §5) ──────────────────


def crear_intento_asignacion(
    conn: sqlite3.Connection, paciente_id: str, clave: str, event_id_inicio: str
) -> None:
    conn.execute(
        "INSERT INTO asignaciones_box"
        " (paciente_id, estado, clave_idempotencia, event_id_inicio, intentos)"
        " VALUES (?, 'intentando', ?, ?, 0)",
        (paciente_id, clave, event_id_inicio),
    )


def fila_asignacion_activa(
    conn: sqlite3.Connection, paciente_id: str
) -> dict | None:
    fila = conn.execute(
        "SELECT * FROM asignaciones_box WHERE paciente_id = ?"
        " AND estado IN ('intentando','pendiente_box')"
        " ORDER BY id DESC LIMIT 1",
        (paciente_id,),
    ).fetchone()
    return dict(fila) if fila else None


def fila_pendiente_box(
    conn: sqlite3.Connection, paciente_id: str
) -> dict | None:
    fila = conn.execute(
        "SELECT * FROM asignaciones_box WHERE paciente_id = ?"
        " AND estado = 'pendiente_box' ORDER BY id DESC LIMIT 1",
        (paciente_id,),
    ).fetchone()
    return dict(fila) if fila else None


def marcar_asignado(
    conn: sqlite3.Connection,
    paciente_id: str,
    box: str,
    intentos_a_sumar: int,
    ahora: datetime,
) -> None:
    conn.execute(
        "UPDATE asignaciones_box SET estado = 'asignado', box = ?,"
        " intentos = intentos + ?, ultimo_intento_en = ?,"
        " proximo_reintento = NULL"
        " WHERE paciente_id = ? AND estado IN ('intentando','pendiente_box')",
        (box, intentos_a_sumar, _fmt(ahora), paciente_id),
    )


def marcar_pendiente(
    conn: sqlite3.Connection,
    paciente_id: str,
    proximo_reintento: datetime | None,
    intentos_a_sumar: int,
    ahora: datetime,
) -> None:
    conn.execute(
        "UPDATE asignaciones_box SET estado = 'pendiente_box',"
        " proximo_reintento = ?, intentos = intentos + ?, ultimo_intento_en = ?"
        " WHERE paciente_id = ? AND estado IN ('intentando','pendiente_box')",
        (_fmt(proximo_reintento), intentos_a_sumar, _fmt(ahora), paciente_id),
    )


def paciente_en_triage(conn: sqlite3.Connection, paciente_id: str) -> bool:
    fila = conn.execute(
        "SELECT estado_nuevo FROM cambios_estado WHERE paciente_id = ?"
        " ORDER BY id DESC LIMIT 1",
        (paciente_id,),
    ).fetchone()
    return fila is not None and fila["estado_nuevo"] == "triage"


def box_externo_inicio(
    conn: sqlite3.Connection, paciente_id: str
) -> tuple[str | None, str | None]:
    """(box, event_id) del inicio_atencion externo ya registrado."""
    fila = conn.execute(
        "SELECT c.event_id, e.payload_json FROM cambios_estado c"
        " JOIN eventos e ON e.event_id = c.event_id"
        " WHERE c.paciente_id = ? AND c.estado_nuevo = 'inicio_atencion'"
        " ORDER BY c.id DESC LIMIT 1",
        (paciente_id,),
    ).fetchone()
    if fila is None:
        return None, None
    box = json.loads(fila["payload_json"]).get("box")
    return box, fila["event_id"]


def insertar_alerta_directa(
    conn: sqlite3.Connection,
    tipo: str,
    paciente_id: str | None,
    fecha_hora: datetime,
    hora_cruce_determinista: datetime | None = None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO alertas"
        " (tipo, paciente_id, fecha_hora, hora_cruce_determinista, payload_json)"
        " VALUES (?,?,?,?,?)",
        (
            tipo,
            paciente_id,
            _fmt(fecha_hora),
            _fmt(hora_cruce_determinista),
            "{}",
        ),
    )


def paciente_tiene_alerta(
    conn: sqlite3.Connection, tipo: str, paciente_id: str
) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM alertas WHERE tipo = ? AND paciente_id = ?",
            (tipo, paciente_id),
        ).fetchone()
        is not None
    )


def insertar_escalamiento_directo(
    conn: sqlite3.Connection,
    paciente_id: str,
    categoria_original: int,
    categoria_nueva: int,
    umbral_alcanzado_en: datetime,
    registrado_en: datetime,
    event_id_disparador: str | None = None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO escalamientos"
        " (paciente_id, categoria_original, categoria_nueva,"
        "  umbral_alcanzado_en, registrado_en, event_id_disparador)"
        " VALUES (?,?,?,?,?,?)",
        (
            paciente_id,
            categoria_original,
            categoria_nueva,
            _fmt(umbral_alcanzado_en),
            _fmt(registrado_en),
            event_id_disparador,
        ),
    )


def insertar_evento_sistema(
    conn: sqlite3.Connection,
    event_id: str,
    paciente_id: str,
    box: str,
    fecha_hora: datetime,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO eventos"
        " (event_id, paciente_id, tipo, fecha_hora, payload_json, recibido_en)"
        " VALUES (?, ?, 'inicio_atencion', ?, ?, ?)",
        (
            event_id,
            paciente_id,
            _fmt(fecha_hora),
            json.dumps({"box": box, "origen": "sistema_camas"}),
            _fmt(fecha_hora),
        ),
    )


def insertar_cambio_inicio_atencion(
    conn: sqlite3.Connection,
    paciente_id: str,
    event_id: str,
    fecha_hora: datetime,
) -> None:
    conn.execute(
        "INSERT INTO cambios_estado"
        " (paciente_id, estado_anterior, estado_nuevo, categoria,"
        "  event_id, fecha_hora)"
        " VALUES (?, 'triage', 'inicio_atencion', NULL, ?, ?)",
        (paciente_id, event_id, _fmt(fecha_hora)),
    )


def insertar_discrepancia_directa(
    conn: sqlite3.Connection,
    paciente_id: str,
    box_sistema_camas: str,
    box_evento_triage: str,
    event_id: str,
    fecha_hora: datetime,
) -> None:
    conn.execute(
        "INSERT INTO discrepancias_box"
        " (paciente_id, box_sistema_camas, box_evento_triage, event_id, fecha_hora)"
        " VALUES (?,?,?,?,?)",
        (paciente_id, box_sistema_camas, box_evento_triage, event_id, _fmt(fecha_hora)),
    )
