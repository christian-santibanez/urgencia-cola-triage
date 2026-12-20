"""Calculo de la cola: funcion pura sobre la lista de pacientes en cola."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .escalamiento import categoria_efectiva, excede_objetivo
from .estados import PacienteEnCola


@dataclass(frozen=True)
class EntradaCola:
    paciente_id: str
    categoria_efectiva: int
    escalada: bool
    motivo: str | None
    excede_objetivo: bool
    espera_minutos: float


def calcular_cola(
    pacientes: list[PacienteEnCola], ahora: datetime
) -> list[EntradaCola]:
    entradas = []
    for pac in pacientes:
        cat_ef, escalada, motivo = categoria_efectiva(
            pac.categoria, pac.hora_triage, ahora
        )
        espera_min = (ahora - pac.hora_triage).total_seconds() / 60
        entradas.append(
            EntradaCola(
                paciente_id=pac.paciente_id,
                categoria_efectiva=cat_ef,
                escalada=escalada,
                motivo=motivo,
                excede_objetivo=excede_objetivo(
                    pac.categoria, pac.hora_triage, ahora
                ),
                espera_minutos=espera_min,
            )
        )
    entradas.sort(
        key=lambda e: (e.categoria_efectiva, -e.espera_minutos, e.paciente_id)
    )
    return entradas
