"""Evaluacion de alertas: saturacion C3 y tiempo_excedido."""
from __future__ import annotations

from datetime import datetime, timedelta

from .cola import EntradaCola
from .escalamiento import (
    excede_objetivo,
    hora_cruce_tiempo_excedido,
)
from .estados import InsertarAlerta, PacienteEnCola

_INTERVALO_SATURACION = timedelta(hours=1)


def evaluar_saturacion(
    cola: list[EntradaCola],
    ahora: datetime,
    ultima_alerta_saturacion: datetime | None,
) -> InsertarAlerta | None:
    c3 = sum(1 for e in cola if e.categoria_efectiva == 3)
    if c3 < 5:
        return None
    if ultima_alerta_saturacion is not None and (
        ahora - ultima_alerta_saturacion < _INTERVALO_SATURACION
    ):
        return None
    return InsertarAlerta(
        tipo="saturacion_c3", paciente_id=None, fecha_hora=ahora
    )


def evaluar_tiempo_excedido(
    pac: PacienteEnCola, ahora: datetime, ya_tiene_alerta: bool
) -> InsertarAlerta | None:
    if ya_tiene_alerta:
        return None
    if not excede_objetivo(pac.categoria, pac.hora_triage, ahora):
        return None
    return InsertarAlerta(
        tipo="tiempo_excedido",
        paciente_id=pac.paciente_id,
        fecha_hora=ahora,
        hora_cruce_determinista=hora_cruce_tiempo_excedido(
            pac.categoria, pac.hora_triage
        ),
    )
