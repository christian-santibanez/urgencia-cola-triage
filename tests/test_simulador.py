"""Smoke test del simulador con uvicorn real."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest


def _puerto_libre():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    puerto = s.getsockname()[1]
    s.close()
    return puerto


@pytest.mark.skipif(
    sys.platform.startswith("win"), reason="requiere uvicorn en PATH del venv"
)
def test_smoke_uvicorn_simulador():
    puerto = _puerto_libre()
    env = dict(os.environ)
    env["SIMULADOR_TEST_MODE"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "simulador_camas.app",
            "--port", str(puerto),
            "--fast",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        base = f"http://127.0.0.1:{puerto}"
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/estado", timeout=0.5)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("uvicorn no arranco")

        body_req = json.dumps(
            {"paciente_id": "PAC-SMOKE", "clave": "box:PAC-SMOKE"}
        ).encode()

        def post_asignar():
            req = urllib.request.Request(
                base + "/asignar",
                data=body_req,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())

        status, body = post_asignar()
        assert status == 200
        assert body["box"].startswith("BOX-")
        assert body["paciente_id"] == "PAC-SMOKE"

        # misma clave -> mismo box y una sola asignacion
        status2, body2 = post_asignar()
        assert status2 == 200
        assert body2["box"] == body["box"]
        with urllib.request.urlopen(base + "/_control/asignaciones", timeout=5) as r:
            asignaciones = json.loads(r.read())["asignaciones"]
        assert len(asignaciones) == 1
    finally:
        proc.terminate()
        proc.wait(timeout=10)
