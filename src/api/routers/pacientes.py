import sqlite3

from fastapi import APIRouter, Depends, HTTPException

from src.api.deps import get_conn
from src.infra import repositorio

router = APIRouter()


@router.get("/pacientes/{paciente_id}")
def obtener_paciente(
    paciente_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
):
    if not repositorio.paciente_existe(conn, paciente_id):
        raise HTTPException(status_code=404, detail="paciente no encontrado")
    return repositorio.historial_paciente(conn, paciente_id)
