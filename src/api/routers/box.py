"""Endpoints de asignacion de box: POST /box/siguiente y /box/reintentar.

Flujo segun design.md §5. El asyncio.Lock cubre eleccion + transicion del
intento (pasos 1-9); los pasos 11-12 usan su propio BEGIN IMMEDIATE.
Tambien expone helpers compartidos con src/api/background.py.
"""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.api.deps import get_clock, get_conn, get_conector
from src.conector.camas import ConectorCamas, ResultadoConector
from src.dominio.clock import Clock
from src.dominio.cola import calcular_cola
from src.dominio.escalamiento import (
    categoria_efectiva,
    excede_objetivo,
    hora_cruce_tiempo_excedido,
    umbral_alcanzado_en,
)
from src.infra import repositorio

router = APIRouter()
_lock = asyncio.Lock()


def ahora_seg(clock: Clock) -> datetime:
    """Instante unico del sistema: clock.now() truncado a segundos."""
    return clock.now().replace(microsecond=0)


class AsignacionResponse(BaseModel):
    paciente_id: str | None
    box: str | None
    estado: Literal["inicio_atencion", "pendiente_box", "circuit_open", "reconciliado"]


def _503_circuito(conector: ConectorCamas) -> JSONResponse:
    retry = conector.breaker.retry_after_segundos()
    return JSONResponse(
        status_code=503,
        content={
            "paciente_id": None,
            "box": None,
            "estado": "circuit_open",
        },
        headers={"Retry-After": str(retry)},
    )


def _502_error_conector(detalle: dict) -> JSONResponse:
    return JSONResponse(status_code=502, content=detalle)


def _proximo_tras_cb(conector: ConectorCamas, clock: Clock) -> datetime:
    """proximo_reintento tras un circuit_open: abierto_hasta si sigue en el
    futuro; si el probe esta en curso y abierto_hasta ya vencio, ahora+wait."""
    hasta = conector.breaker.abierto_hasta
    ahora = clock.now()
    if hasta is not None and hasta > ahora:
        return hasta
    return ahora + timedelta(seconds=conector.breaker.wait_secs)


def _proximo_reintento(
    conector: ConectorCamas, clock: Clock, intentos: int
) -> datetime | None:
    """Espaciado R6-03 sobre max(0, intentos - 3); CB abierto -> abierto_hasta."""
    if conector.breaker.circuit_open:
        return conector.breaker.abierto_hasta
    k = max(0, intentos - 3)
    esperas = {0: 30, 1: 60, 2: 120}
    if k >= 3:
        return None
    return clock.now() + timedelta(seconds=esperas[k])


def _auditar_elegido(
    conn: sqlite3.Connection,
    paciente,
    ahora: datetime,
) -> None:
    """Auditoria de escalamiento y tiempo_excedido antes de llamar al conector."""
    cat_ef, escalada, _ = categoria_efectiva(
        paciente.categoria, paciente.hora_triage, ahora
    )
    if escalada and conn.execute(
        "SELECT 1 FROM escalamientos WHERE paciente_id = ?",
        (paciente.paciente_id,),
    ).fetchone() is None:
        repositorio.insertar_escalamiento_directo(
            conn,
            paciente_id=paciente.paciente_id,
            categoria_original=paciente.categoria,
            categoria_nueva=cat_ef,
            umbral_alcanzado_en=umbral_alcanzado_en(
                paciente.categoria, paciente.hora_triage
            ),
            registrado_en=ahora,
            event_id_disparador=None,
        )
    if excede_objetivo(paciente.categoria, paciente.hora_triage, ahora):
        if not repositorio.paciente_tiene_alerta(
            conn, "tiempo_excedido", paciente.paciente_id
        ):
            repositorio.insertar_alerta_directa(
                conn,
                "tiempo_excedido",
                paciente.paciente_id,
                ahora,
                hora_cruce_tiempo_excedido(
                    paciente.categoria, paciente.hora_triage
                ),
            )


def _reclamar_intento(
    conn: sqlite3.Connection,
    ahora: datetime,
    paciente_id: str | None = None,
    fila_id: int | None = None,
) -> bool:
    """UPDATE condicional pendiente_box -> intentando. Llamar dentro de
    BEGIN IMMEDIATE y con el lock de box.py tomado. Devuelve rowcount == 1."""
    sql = (
        "UPDATE asignaciones_box SET estado = 'intentando',"
        " ultimo_intento_en = ? WHERE estado = 'pendiente_box'"
    )
    params: list = [_fmt_local(ahora)]
    if fila_id is not None:
        sql += " AND id = ?"
        params.append(fila_id)
    else:
        sql += " AND paciente_id = ?"
        params.append(paciente_id)
    cur = conn.execute(sql, params)
    return cur.rowcount == 1


def _fmt_local(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _revertir_fila_nueva(conn: sqlite3.Connection, paciente_id: str) -> None:
    """El intento nunca salio al conector: borrar la fila 'intentando' creada
    en el paso de eleccion para que el paciente vuelva a ser elegible."""
    conn.execute(
        "DELETE FROM asignaciones_box"
        " WHERE paciente_id = ? AND estado = 'intentando'",
        (paciente_id,),
    )


def _revertir_a_pendiente_cb(
    conn: sqlite3.Connection,
    paciente_id: str,
    proximo_reintento: datetime | None,
) -> None:
    """La fila ya existia como pendiente_box: restaurarla sin alerta ni
    consumir intentos; proximo_reintento = abierto_hasta del breaker."""
    conn.execute(
        "UPDATE asignaciones_box SET estado = 'pendiente_box',"
        " proximo_reintento = ? WHERE paciente_id = ?"
        " AND estado = 'intentando'",
        (_fmt_local(proximo_reintento) if proximo_reintento else None,
         paciente_id),
    )


async def _carrera_o_asignar(
    conn: sqlite3.Connection,
    clock: Clock,
    conector: ConectorCamas,
    paciente_id: str,
    box_simulador: str | None,
    intentos_a_sumar: int,
    es_exito: bool,
    proximo_forzado: datetime | None = None,
) -> dict:
    """Pasos 11/12: BEGIN IMMEDIATE + verificacion de carrera, sin rollback."""
    ahora = ahora_seg(clock)
    conn.execute("BEGIN IMMEDIATE")
    try:
        fila = repositorio.fila_asignacion_activa(conn, paciente_id)
        sigue_triage = repositorio.paciente_en_triage(conn, paciente_id)
        if fila is None or not sigue_triage:
            # carrera: el paciente ya no esta disponible para esta asignacion
            box_ext, eid_ext = repositorio.box_externo_inicio(conn, paciente_id)
            if es_exito and box_ext is not None and box_simulador != box_ext:
                repositorio.insertar_discrepancia_directa(
                    conn,
                    paciente_id=paciente_id,
                    box_sistema_camas=box_simulador or "",
                    box_evento_triage=box_ext,
                    event_id=eid_ext or "",
                    fecha_hora=ahora,
                )
            # en fallo (paso 12) no hay box del simulador: sin discrepancia,
            # sin alerta, sin modificar la fila.
            conn.execute("COMMIT")
            return {
                "paciente_id": paciente_id,
                "box": box_ext,
                "estado": "reconciliado",
            }

        if es_exito:
            eid = fila["event_id_inicio"]
            repositorio.insertar_evento_sistema(
                conn, eid, paciente_id, box_simulador or "", ahora
            )
            repositorio.insertar_cambio_inicio_atencion(
                conn, paciente_id, eid, ahora
            )
            repositorio.marcar_asignado(
                conn, paciente_id, box_simulador or "", intentos_a_sumar, ahora
            )
            conn.execute("COMMIT")
            return {
                "paciente_id": paciente_id,
                "box": box_simulador,
                "estado": "inicio_atencion",
            }

        intentos_nuevos = fila["intentos"] + intentos_a_sumar
        proximo = (
            proximo_forzado
            if proximo_forzado is not None
            else _proximo_reintento(conector, clock, intentos_nuevos)
        )
        repositorio.marcar_pendiente(
            conn, paciente_id, proximo, intentos_a_sumar, ahora
        )
        repositorio.insertar_alerta_directa(
            conn, "pendiente_box", paciente_id, ahora
        )
        conn.execute("COMMIT")
        return {
            "paciente_id": paciente_id,
            "box": None,
            "estado": "pendiente_box",
        }
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


async def _llamar_conector(
    conector: ConectorCamas,
    paciente_id: str,
    max_intentos: int | None = None,
) -> ResultadoConector | None:
    """None = excepcion inesperada del conector (se trata como intento fallido)."""
    try:
        return await conector.asignar(paciente_id, max_intentos=max_intentos)
    except asyncio.CancelledError:
        raise
    except Exception:
        return None


async def _resolver_resultado(
    conn: sqlite3.Connection,
    clock: Clock,
    conector: ConectorCamas,
    paciente_id: str,
    resultado: ResultadoConector | None,
) -> dict | JSONResponse:
    """Traduce el ResultadoConector (o None por excepcion) a la respuesta
    de pasos 11/12. El manejo de circuit_open lo hace el caller porque la
    fila se revierte distinto segun el endpoint."""
    if resultado is None:
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente_id, None, 1, es_exito=False
        )
        return _502_error_conector(detalle)
    if resultado.estado == "asignado":
        return await _carrera_o_asignar(
            conn, clock, conector, paciente_id, resultado.box,
            resultado.intentos_realizados, es_exito=True,
        )
    return await _carrera_o_asignar(
        conn, clock, conector, paciente_id, None,
        resultado.intentos_realizados, es_exito=False,
    )


@router.post("/box/siguiente", response_model=AsignacionResponse)
async def box_siguiente(
    conn: sqlite3.Connection = Depends(get_conn),
    clock: Clock = Depends(get_clock),
    conector: ConectorCamas = Depends(get_conector),
):
    ahora = ahora_seg(clock)
    if (
        conector.breaker.circuit_open
        and clock.now() < conector.breaker.abierto_hasta
    ):
        return _503_circuito(conector)

    paciente = None
    async with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            pacientes = repositorio.pacientes_en_cola_consulta(conn, ahora)
            entradas = calcular_cola(pacientes, ahora)
            activos = repositorio.estados_asignacion(
                conn, [e.paciente_id for e in entradas]
            )
            elegida = next(
                (e for e in entradas if activos.get(e.paciente_id) is None),
                None,
            )
            if elegida is None:
                conn.execute("ROLLBACK")
                raise HTTPException(status_code=404, detail="cola vacía")
            paciente = next(
                p for p in pacientes if p.paciente_id == elegida.paciente_id
            )
            _auditar_elegido(conn, paciente, ahora)
            repositorio.crear_intento_asignacion(
                conn,
                paciente.paciente_id,
                f"box:{paciente.paciente_id}",
                f"SYS-INICIO-{paciente.paciente_id}",
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    resultado = await _llamar_conector(conector, paciente.paciente_id)
    if resultado is not None and resultado.estado == "circuit_open":
        if resultado.intentos_realizados == 0:
            # 0 intentos HTTP: la fila 'intentando' nunca se uso; se revierte
            # para que el paciente siga elegible. Responde 503 con Retry-After.
            conn.execute("BEGIN IMMEDIATE")
            try:
                _revertir_fila_nueva(conn, paciente.paciente_id)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            return _503_circuito(conector)
        # el circuito abrio a mitad de la secuencia: fallo normal,
        # proximo_reintento = abierto_hasta, alerta deduplicada, 503.
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente.paciente_id, None,
            resultado.intentos_realizados, es_exito=False,
            proximo_forzado=_proximo_tras_cb(conector, clock),
        )
        return JSONResponse(
            status_code=503,
            content=detalle,
            headers={
                "Retry-After": str(conector.breaker.retry_after_segundos())
            },
        )
    return await _resolver_resultado(
        conn, clock, conector, paciente.paciente_id, resultado
    )


@router.post("/box/reintentar/{paciente_id}", response_model=AsignacionResponse)
async def box_reintentar(
    paciente_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    clock: Clock = Depends(get_clock),
    conector: ConectorCamas = Depends(get_conector),
):
    ahora = ahora_seg(clock)
    if (
        conector.breaker.circuit_open
        and clock.now() < conector.breaker.abierto_hasta
    ):
        return _503_circuito(conector)

    # Reclamo atomico: pendiente_box -> intentando bajo lock + BEGIN IMMEDIATE.
    async with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existe = repositorio.fila_asignacion_activa(conn, paciente_id)
            if existe is None:
                conn.execute("ROLLBACK")
                raise HTTPException(
                    status_code=404, detail="sin asignación pendiente"
                )
            if not _reclamar_intento(conn, ahora, paciente_id=paciente_id):
                conn.execute("ROLLBACK")
                raise HTTPException(
                    status_code=409, detail="reintento en curso"
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    # design.md §5: el reintento manual es de 1 intento con la misma clave.
    resultado = await _llamar_conector(conector, paciente_id, max_intentos=1)
    if resultado is not None and resultado.estado == "circuit_open":
        if resultado.intentos_realizados == 0:
            # probe ocupado: restaurar pendiente_box con proximo_reintento
            # = abierto_hasta, sin alerta ni intentos consumidos.
            conn.execute("BEGIN IMMEDIATE")
            try:
                _revertir_a_pendiente_cb(
                    conn, paciente_id, _proximo_tras_cb(conector, clock)
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            return _503_circuito(conector)
        detalle = await _carrera_o_asignar(
            conn, clock, conector, paciente_id, None,
            resultado.intentos_realizados, es_exito=False,
            proximo_forzado=_proximo_tras_cb(conector, clock),
        )
        return JSONResponse(
            status_code=503,
            content=detalle,
            headers={
                "Retry-After": str(conector.breaker.retry_after_segundos())
            },
        )
    return await _resolver_resultado(
        conn, clock, conector, paciente_id, resultado
    )
