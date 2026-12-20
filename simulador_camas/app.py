"""Simulador del sistema de camas. Aislado: no importa nada de src/.

Contrato (data/sistema_camas_simulado.md):
- POST /asignar {"paciente_id", "clave"} -> {"paciente_id", "box": "BOX-N"}
- Latencia 0-6 s; falla (HTTP 503) 1 de cada 5 veces; semilla reproducible.
- Misma clave -> mismo box, una sola asignacion.
- GET /estado lista las asignaciones.
- Modo rapido: esperas /10. SIMULADOR_TEST_MODE=1 desactiva el azar;
  solo actuan fail_next_n / delay_next_n / delay_seconds de POST /_control.
"""
from __future__ import annotations

import argparse
import os
import random
import time
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel


class AsignarRequest(BaseModel):
    paciente_id: str
    clave: str


class ControlRequest(BaseModel):
    clave: str | None = None
    fail_next_n: int = 0
    delay_next_n: int = 0
    delay_seconds: float = 0.0


def create_app(
    seed: int = 42,
    fast: bool = False,
    test_mode: bool = False,
) -> FastAPI:
    app = FastAPI(title="simulador-camas")
    state: dict[str, Any] = {
        "asignaciones": {},   # clave -> {"paciente_id", "box"}
        "seq": 0,
        "rng": random.Random(seed),
        "fast": fast,
        "test_mode": test_mode,
        "control": {},        # clave -> {"fail_next_n","delay_next_n","delay_seconds"}
    }
    app.state.sim = state

    def _control_de(clave: str | None) -> dict:
        return state["control"].setdefault(
            clave or "*",
            {"fail_next_n": 0, "delay_next_n": 0, "delay_seconds": 0.0},
        )

    def _proxima_box() -> str:
        state["seq"] += 1
        return f"BOX-{state['seq']}"

    @app.post("/asignar")
    def asignar(req: AsignarRequest):
        sim = state
        clave = req.clave

        # Idempotencia: clave ya asignada -> mismo box, sin nueva latencia.
        if clave in sim["asignaciones"]:
            a = sim["asignaciones"][clave]
            return {"paciente_id": a["paciente_id"], "box": a["box"]}

        ctl = _control_de(clave)

        # Fallo simulado: en modo test solo fail_next_n; si no, 1 de cada 5.
        if sim["test_mode"]:
            falla = ctl["fail_next_n"] > 0
            if falla:
                ctl["fail_next_n"] -= 1
        else:
            falla = sim["rng"].random() < 0.2

        if falla:
            # El fallo NO registra la asignacion: el reintento vuelve a sortear.
            raise HTTPException(status_code=503, detail="camas no disponibles")

        # Registrar ANTES de dormir: un timeout del cliente no pierde el box.
        box = _proxima_box()
        sim["asignaciones"][clave] = {
            "paciente_id": req.paciente_id,
            "box": box,
        }

        # Latencia: en modo test solo delay_next_n; si no, uniforme 0-6 s.
        if sim["test_mode"]:
            delay = 0.0
            if ctl["delay_next_n"] > 0:
                ctl["delay_next_n"] -= 1
                delay = ctl["delay_seconds"]
        else:
            delay = sim["rng"].uniform(0.0, 6.0)
        if sim["fast"]:
            delay /= 10.0
        if delay > 0:
            time.sleep(delay)

        return {"paciente_id": req.paciente_id, "box": box}

    @app.get("/estado")
    def estado():
        return {"asignaciones": dict(state["asignaciones"])}

    if test_mode:

        @app.post("/_control")
        def control(req: ControlRequest):
            ctl = _control_de(req.clave)
            if req.clave is None:
                ctl = _control_de(None)
            ctl["fail_next_n"] = req.fail_next_n
            ctl["delay_next_n"] = req.delay_next_n
            ctl["delay_seconds"] = req.delay_seconds
            return {"ok": True}

        @app.get("/_control/asignaciones")
        def control_asignaciones():
            return {"asignaciones": dict(state["asignaciones"])}

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulador de camas")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument(
        "--test-mode",
        action="store_true",
        default=os.environ.get("SIMULADOR_TEST_MODE") == "1",
    )
    args = parser.parse_args()

    app = create_app(seed=args.seed, fast=args.fast, test_mode=args.test_mode)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
