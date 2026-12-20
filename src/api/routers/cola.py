import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from src.api.deps import get_clock, get_conn
from src.dominio.clock import Clock
from src.dominio.cola import calcular_cola
from src.infra import repositorio

router = APIRouter()


class EntradaColaResponse(BaseModel):
    paciente_id: str
    categoria_efectiva: int
    escalada: bool
    motivo: str | None
    excede_objetivo: bool
    espera_minutos: float
    box_estado: str | None = None


def _parse_ahora(valor: str | None) -> datetime | None:
    if valor is None:
        return None
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError:
        raise HTTPException(status_code=422, detail="ahora inválido")
    if dt.tzinfo is not None:
        raise HTTPException(
            status_code=422, detail="ahora debe ser naive (sin zona horaria)"
        )
    return dt.replace(microsecond=0)


@router.get("/cola", response_model=list[EntradaColaResponse])
def obtener_cola(
    ahora: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
    clock: Clock = Depends(get_clock),
) -> list[EntradaColaResponse]:
    corte = _parse_ahora(ahora)
    if corte is None:
        corte = clock.now().replace(microsecond=0)
    pacientes = repositorio.pacientes_en_cola_consulta(conn, corte)
    entradas = calcular_cola(pacientes, corte)
    estados = repositorio.estados_asignacion(
        conn, [e.paciente_id for e in entradas]
    )
    return [
        EntradaColaResponse(
            **{**e.__dict__, "box_estado": estados.get(e.paciente_id)}
        )
        for e in entradas
    ]
