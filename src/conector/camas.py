"""Conector al simulador de camas con circuit breaker.

Solo devuelve ResultadoConector; nunca toca el repositorio.
El breaker usa el Clock inyectable (nunca time.time()).
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx

from src.dominio.clock import Clock


@dataclass
class ResultadoConector:
    estado: Literal["asignado", "pendiente_box", "circuit_open"]
    box: str | None
    intentos_realizados: int


class CircuitAbierto(Exception):
    pass


class CircuitBreaker:
    """Umbral y espera configurables; cuenta intentos HTTP fallidos."""

    def __init__(
        self,
        clock: Clock,
        threshold: int | None = None,
        wait_secs: int | None = None,
    ) -> None:
        self.clock = clock
        self.threshold = (
            threshold
            if threshold is not None
            else int(os.environ.get("CAMAS_CB_THRESHOLD", "5"))
        )
        self.wait_secs = (
            wait_secs
            if wait_secs is not None
            else int(os.environ.get("CAMAS_CB_WAIT_SECS", "60"))
        )
        self.fallos_consecutivos = 0
        self.circuit_open = False
        self.abierto_hasta: datetime | None = None
        self.probe_en_curso = False

    def abierto(self) -> bool:
        return self.circuit_open

    def retry_after_segundos(self) -> int:
        if not self.circuit_open and not self.probe_en_curso:
            return 0
        if self.abierto_hasta is None:
            return 1 if self.probe_en_curso else 0
        restante = int(
            (self.abierto_hasta - self.clock.now()).total_seconds()
        )
        if self.probe_en_curso:
            return max(1, restante)
        return max(0, restante)

    def antes_intento(self) -> bool:
        """Llamar antes de cada intento HTTP.

        Devuelve True si este llamado es el probe (unico permitido tras
        vencer abierto_hasta). Levanta CircuitAbierto si toca esperar.
        """
        if self.probe_en_curso:
            # ya hay un probe en curso: los demas esperan
            raise CircuitAbierto
        if not self.circuit_open:
            return False
        if self.clock.now() < self.abierto_hasta:
            raise CircuitAbierto
        # vencio la espera: este llamado es el unico probe
        self.probe_en_curso = True
        self.circuit_open = False
        return True

    def exito(self, es_probe: bool = False) -> None:
        self.fallos_consecutivos = 0
        self.circuit_open = False
        self.abierto_hasta = None
        if es_probe:
            self.probe_en_curso = False

    def fallo(self, es_probe: bool = False) -> None:
        self.fallos_consecutivos += 1
        if es_probe:
            self.probe_en_curso = False
        if self.fallos_consecutivos >= self.threshold:
            self.circuit_open = True
            self.abierto_hasta = self.clock.now() + timedelta(
                seconds=self.wait_secs
            )

    def probe_cancelado(self, es_probe: bool = False) -> None:
        """Libera el probe sin contar fallo (p. ej. cancelacion del caller).
        Solo libera la bandera si el intento cancelado era el probe."""
        if es_probe:
            self.probe_en_curso = False


class ConectorCamas:
    TIMEOUT_DEFAULT = 3.0
    MAX_INTENTOS_DEFAULT = 3

    def __init__(
        self,
        base_url: str,
        clock: Clock,
        timeout: float = TIMEOUT_DEFAULT,
        max_intentos: int = MAX_INTENTOS_DEFAULT,
        breaker: CircuitBreaker | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url
        self.clock = clock
        self.timeout = timeout
        self.max_intentos = max_intentos
        self.breaker = breaker or CircuitBreaker(clock)
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout + 1.0),
            transport=transport,
        )

    async def cerrar(self) -> None:
        await self._client.aclose()

    async def asignar(
        self, paciente_id: str, max_intentos: int | None = None
    ) -> ResultadoConector:
        clave = f"box:{paciente_id}"
        limite = max_intentos if max_intentos is not None else self.max_intentos
        intentos = 0
        while intentos < limite:
            try:
                es_probe = self.breaker.antes_intento()
            except CircuitAbierto:
                return ResultadoConector("circuit_open", None, intentos)
            intentos += 1
            try:
                box = await self._intento(clave, paciente_id, es_probe)
            except asyncio.CancelledError:
                self.breaker.probe_cancelado(es_probe)
                raise
            if box is not None:
                return ResultadoConector("asignado", box, intentos)
            if self.breaker.circuit_open:
                # el circuito abrio a mitad de la secuencia: no seguir
                return ResultadoConector("pendiente_box", None, intentos)
        return ResultadoConector("pendiente_box", None, intentos)

    async def _intento(
        self, clave: str, paciente_id: str, es_probe: bool = False
    ) -> str | None:
        try:
            async with asyncio.timeout(self.timeout):
                resp = await self._client.post(
                    "/asignar",
                    json={"paciente_id": paciente_id, "clave": clave},
                )
        except (asyncio.TimeoutError, httpx.HTTPError):
            self.breaker.fallo(es_probe)
            return None
        except Exception:
            self.breaker.fallo(es_probe)
            return None
        if resp.status_code == 200:
            try:
                box = resp.json()["box"]
            except (KeyError, ValueError):
                self.breaker.fallo(es_probe)
                return None
            self.breaker.exito(es_probe)
            return box
        self.breaker.fallo(es_probe)
        return None
