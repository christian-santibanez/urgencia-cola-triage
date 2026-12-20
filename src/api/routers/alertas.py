import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, Query

from src.api.deps import get_conn
from src.api.routers.cola import _parse_ahora
from src.infra import repositorio

router = APIRouter()


@router.get("/alertas")
def obtener_alertas(
    tipo: str | None = Query(default=None),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
):
    return repositorio.listar_alertas(
        conn,
        tipo=tipo,
        desde=_parse_ahora(desde),
        hasta=_parse_ahora(hasta),
    )
