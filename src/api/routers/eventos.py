import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel

from src.api.deps import get_clock, get_conn
from src.dominio.clock import Clock
from src.dominio.estados import InsertarRechazo
from src.infra import repositorio

router = APIRouter()


class EventoRechazado(BaseModel):
    event_id: str | None = None
    paciente_id: str | None = None
    motivo: str


class ResultadoEvento(BaseModel):
    event_id: str | None = None
    resultado: Literal["aceptado", "duplicado", "rechazado", "reconciliado"]
    motivo: str | None = None


class EventosResponse(BaseModel):
    aceptados: int
    duplicados: int
    rechazados: list[EventoRechazado]
    reconciliados: int
    resultados: list[ResultadoEvento]


@router.post("/eventos", response_model=EventosResponse)
def recibir_eventos(
    payload: Any = Body(...),
    conn: sqlite3.Connection = Depends(get_conn),
    clock: Clock = Depends(get_clock),
) -> EventosResponse:
    if isinstance(payload, dict):
        items = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        raise HTTPException(status_code=422, detail="el cuerpo debe ser un objeto o una lista")

    respuesta = EventosResponse(
        aceptados=0,
        duplicados=0,
        rechazados=[],
        reconciliados=0,
        resultados=[],
    )
    for item in items:
        raw = item if isinstance(item, dict) else {}
        resultado = repositorio.procesar_evento_completo(raw, conn, clock)

        event_id = raw.get("event_id")
        event_id = event_id if isinstance(event_id, str) else None
        entrada = ResultadoEvento(event_id=event_id, resultado=resultado.codigo)

        if resultado.codigo == "aceptado":
            respuesta.aceptados += 1
        elif resultado.codigo == "duplicado":
            respuesta.duplicados += 1
        elif resultado.codigo == "reconciliado":
            respuesta.reconciliados += 1
        elif resultado.codigo == "rechazado":
            rechazo = next(
                (e for e in resultado.efectos if isinstance(e, InsertarRechazo)),
                None,
            )
            motivo = rechazo.motivo if rechazo else "desconocido"
            entrada.motivo = motivo
            respuesta.rechazados.append(
                EventoRechazado(
                    event_id=event_id,
                    paciente_id=raw.get("paciente_id")
                    if isinstance(raw.get("paciente_id"), str)
                    else None,
                    motivo=motivo,
                )
            )
        respuesta.resultados.append(entrada)
    return respuesta
