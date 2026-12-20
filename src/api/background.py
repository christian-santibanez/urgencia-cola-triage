"""Reintentos en segundo plano de asignaciones pendiente_box (T-18, R6-03).

`procesar_pendientes` es la funcion testeable: recibe `ahora`, una conexion
propia del ciclo, el conector y el clock. El bucle `bucle_reintentos` se
inicia en el lifespan de la app salvo URGENCIA_BG_ACTIVO=0.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime

from src.api.deps import get_clock, get_conector, get_db_path
from src.api.routers.box import (
    _carrera_o_asignar,
    _fmt_local,
    _lock,
    _proximo_tras_cb,
    _reclamar_intento,
)
from src.conector.camas import ConectorCamas
from src.dominio.clock import Clock
from src.infra import repositorio

INTERVALO_DEFAULT_SECS = 5.0

log = logging.getLogger("urgencia.background")


def _pendientes_vencidos(
    conn: sqlite3.Connection, ahora: datetime
) -> list[dict]:
    filas = conn.execute(
        "SELECT id, paciente_id FROM asignaciones_box"
        " WHERE estado = 'pendiente_box'"
        " AND proximo_reintento IS NOT NULL"
        " AND proximo_reintento <= ? ORDER BY id",
        (_fmt_local(ahora),),
    ).fetchall()
    return [dict(f) for f in filas]


async def _reclamar_fila(
    conn: sqlite3.Connection, ahora: datetime, fila_id: int
) -> bool:
    """pendiente_box -> intentando bajo el mismo lock y BEGIN IMMEDIATE."""
    async with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok = _reclamar_intento(conn, ahora, fila_id=fila_id)
            conn.execute("COMMIT")
            return ok
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


async def _procesar_una(
    conn: sqlite3.Connection,
    clock: Clock,
    conector: ConectorCamas,
    fila: dict,
    ahora: datetime,
) -> str:
    """Un intento (misma clave) + verificacion de carrera de pasos 11/12."""
    paciente_id = fila["paciente_id"]
    if not await _reclamar_fila(conn, ahora, fila["id"]):
        return "omitida"  # otro proceso la tomo primero

    try:
        resultado = await conector.asignar(paciente_id, max_intentos=1)
    except asyncio.CancelledError:
        raise
    except Exception:
        resultado = None

    if resultado is not None and resultado.estado == "circuit_open":
        if resultado.intentos_realizados == 0:
            # CB abierto/probe ocupado sin intentos: volver a pendiente_box
            # con proximo_reintento = abierto_hasta, sin alerta ni intentos.
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE asignaciones_box SET estado = 'pendiente_box',"
                    " proximo_reintento = ?"
                    " WHERE paciente_id = ? AND estado = 'intentando'",
                    (_fmt_local(_proximo_tras_cb(conector, clock)), paciente_id),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            return "circuit_open"
        # abrio a mitad: fallo normal con proximo_reintento = abierto_hasta
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente_id, None,
            resultado.intentos_realizados, es_exito=False,
            proximo_forzado=_proximo_tras_cb(conector, clock),
        )
        return detalle["estado"]

    if resultado is None:
        # excepcion inesperada: intento fallido (1 intento consumido)
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente_id, None, 1, es_exito=False
        )
        return detalle["estado"]

    if resultado.estado == "asignado":
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente_id, resultado.box,
            resultado.intentos_realizados, es_exito=True,
        )
    else:
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente_id, None,
            resultado.intentos_realizados, es_exito=False,
        )
    return detalle["estado"]


async def procesar_pendientes(
    ahora: datetime,
    conn: sqlite3.Connection,
    conector: ConectorCamas,
    clock: Clock,
) -> dict:
    """Un ciclo de reintentos. Devuelve conteos para tests/observabilidad."""
    stats = {
        "revisados": 0,
        "asignados": 0,
        "pendientes": 0,
        "reconciliados": 0,
        "omitidos_cb": 0,
        "omitidas": 0,
    }
    ahora_trunc = ahora.replace(microsecond=0)
    breaker = conector.breaker

    pendientes = _pendientes_vencidos(conn, ahora_trunc)
    stats["revisados"] = len(pendientes)

    if breaker.circuit_open and clock.now() < breaker.abierto_hasta:
        # CB abierto: posponer los vencidos a abierto_hasta, sin llamar
        # al simulador (R6-03 / design.md §5 background).
        conn.execute("BEGIN IMMEDIATE")
        try:
            for fila in pendientes:
                conn.execute(
                    "UPDATE asignaciones_box SET proximo_reintento = ?"
                    " WHERE id = ? AND estado = 'pendiente_box'",
                    (_fmt_local(breaker.abierto_hasta), fila["id"]),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        stats["omitidos_cb"] = len(pendientes)
        return stats

    for fila in pendientes:
        resultado = await _procesar_una(conn, clock, conector, fila, ahora_trunc)
        if resultado == "inicio_atencion":
            stats["asignados"] += 1
        elif resultado == "pendiente_box":
            stats["pendientes"] += 1
        elif resultado == "reconciliado":
            stats["reconciliados"] += 1
        elif resultado == "omitida":
            stats["omitidas"] += 1
        elif resultado == "circuit_open":
            stats["omitidos_cb"] += 1
    return stats


async def bucle_reintentos(intervalo_secs: float) -> None:
    """Loop infinito del lifespan; cancelado limpiamente al apagar la app."""
    clock = get_clock()
    conector = get_conector()
    while True:
        await asyncio.sleep(intervalo_secs)
        path = get_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = repositorio.conectar(path)
        try:
            try:
                await procesar_pendientes(clock.now(), conn, conector, clock)
            except Exception:
                log.exception("error en ciclo de reintentos; se continua")
        finally:
            conn.close()
