import sqlite3

from fastapi import APIRouter, Depends

from src.api.deps import get_conn
from src.infra import repositorio

router = APIRouter()


@router.get("/rechazados")
def obtener_rechazados(conn: sqlite3.Connection = Depends(get_conn)):
    return repositorio.listar_rechazados(conn)
