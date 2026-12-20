"""App FastAPI de urgencia-cola-triage."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import background
from src.api.routers import alertas, box, cola, eventos, pacientes, rechazados


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = None
    if os.environ.get("URGENCIA_BG_ACTIVO", "1") != "0":
        intervalo = float(
            os.environ.get(
                "URGENCIA_BG_INTERVALO_SECS",
                str(background.INTERVALO_DEFAULT_SECS),
            )
        )
        task = asyncio.create_task(background.bucle_reintentos(intervalo))
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="urgencia-cola-triage", lifespan=lifespan)

app.include_router(eventos.router)
app.include_router(cola.router)
app.include_router(alertas.router)
app.include_router(rechazados.router)
app.include_router(pacientes.router)
app.include_router(box.router)
