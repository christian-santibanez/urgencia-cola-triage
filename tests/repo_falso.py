"""Repositorio falso en memoria: aplica los efectos del dominio sin SQLite.

Solo para tests. Mantiene el estado que el motor necesita en Contexto.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from src.dominio.cola import calcular_cola
from src.dominio.estados import (
    CancelarAsignacionBox,
    Contexto,
    InsertarAlerta,
    InsertarCambioEstado,
    InsertarDiscrepancia,
    InsertarEscalamiento,
    InsertarEvento,
    InsertarRechazo,
    PacienteEnCola,
)
from src.dominio.motor import procesar

DATA = Path(__file__).resolve().parents[1] / "data"


class RepoFalso:
    def __init__(self) -> None:
        self.eventos: dict[str, InsertarEvento] = {}
        self.cambios: dict[str, list[InsertarCambioEstado]] = defaultdict(list)
        self.estado: dict[str, str] = {}
        self.triage: dict[str, tuple[int, datetime]] = {}
        self.box_actual: dict[str, str | None] = {}
        self.escalados: set[str] = set()
        self.escalamientos: list[InsertarEscalamiento] = []
        self.alertas_tiempo: set[str] = set()
        self.alertas: list[InsertarAlerta] = []
        self.rechazos: list[InsertarRechazo] = []
        self.discrepancias: list[InsertarDiscrepancia] = []
        self.resultados = []

    # ── contexto ──────────────────────────────────────────────────────────

    def _contexto(self, raw: dict) -> Contexto:
        paciente_id = raw.get("paciente_id")
        event_id = raw.get("event_id")
        return Contexto(
            estado_actual=self.estado.get(paciente_id)
            if isinstance(paciente_id, str)
            else None,
            pacientes_en_cola=self._pacientes_en_cola(),
            ultima_alerta_saturacion=self._ultima_saturacion(),
            event_id_ya_existe=isinstance(event_id, str)
            and event_id in self.eventos,
            box_actual=self.box_actual.get(paciente_id)
            if isinstance(paciente_id, str)
            else None,
            asignacion_activa=False,
            escalados=frozenset(self.escalados),
            alertas_tiempo_excedido=frozenset(self.alertas_tiempo),
        )

    def _pacientes_en_cola(self) -> list[PacienteEnCola]:
        return [
            PacienteEnCola(
                paciente_id=pid, categoria=cat, hora_triage=hora
            )
            for pid, (cat, hora) in self.triage.items()
            if self.estado.get(pid) == "triage"
        ]

    def _ultima_saturacion(self) -> datetime | None:
        fechas = [
            a.fecha_hora
            for a in self.alertas
            if a.tipo == "saturacion_c3"
        ]
        return max(fechas) if fechas else None

    # ── aplicacion de efectos ─────────────────────────────────────────────

    def _aplicar(self, efecto) -> None:
        if isinstance(efecto, InsertarEvento):
            self.eventos[efecto.event_id] = efecto
        elif isinstance(efecto, InsertarCambioEstado):
            self.cambios[efecto.paciente_id].append(efecto)
            self.estado[efecto.paciente_id] = efecto.estado_nuevo
            if efecto.estado_nuevo == "triage":
                self.triage[efecto.paciente_id] = (
                    efecto.categoria,
                    efecto.fecha_hora,
                )
            elif efecto.estado_nuevo == "inicio_atencion":
                ev = self.eventos.get(efecto.event_id)
                self.box_actual[efecto.paciente_id] = (
                    ev.payload.get("box") if ev else None
                )
        elif isinstance(efecto, InsertarEscalamiento):
            self.escalados.add(efecto.paciente_id)
            self.escalamientos.append(efecto)
        elif isinstance(efecto, InsertarAlerta):
            self.alertas.append(efecto)
            if efecto.tipo == "tiempo_excedido" and efecto.paciente_id:
                self.alertas_tiempo.add(efecto.paciente_id)
        elif isinstance(efecto, InsertarRechazo):
            self.rechazos.append(efecto)
        elif isinstance(efecto, CancelarAsignacionBox):
            pass
        elif isinstance(efecto, InsertarDiscrepancia):
            self.discrepancias.append(efecto)
        else:
            raise TypeError(f"Efecto desconocido: {efecto!r}")

    # ── API de prueba ─────────────────────────────────────────────────────

    def procesar(self, raw: dict):
        resultado = procesar(raw, self._contexto(raw))
        for efecto in resultado.efectos:
            self._aplicar(efecto)
        self.resultados.append(resultado)
        return resultado

    def procesar_archivo(
        self, ruta: str | Path, corte: datetime | None = None
    ) -> dict:
        conteos = {
            "aceptados": 0,
            "duplicados": 0,
            "rechazados": 0,
            "reconciliados": 0,
        }
        with open(ruta, encoding="utf-8") as f:
            for linea in f:
                if not linea.strip():
                    continue
                raw = json.loads(linea)
                if corte is not None:
                    fh = raw.get("fecha_hora")
                    if isinstance(fh, str) and datetime.fromisoformat(
                        fh
                    ) > corte:
                        continue
                resultado = self.procesar(raw)
                clave = {
                    "aceptado": "aceptados",
                    "duplicado": "duplicados",
                    "rechazado": "rechazados",
                    "reconciliado": "reconciliados",
                }[resultado.codigo]
                conteos[clave] += 1
        return conteos

    def cola(self, ahora: datetime):
        return calcular_cola(self._pacientes_en_cola(), ahora)

    def alertas_saturacion(self) -> list[datetime]:
        return [
            a.fecha_hora
            for a in self.alertas
            if a.tipo == "saturacion_c3"
        ]
