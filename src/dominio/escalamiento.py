"""Escalamiento de categoria y calculo de tiempos objetivo.

categoria_efectiva es funcion pura de (categoria, hora_triage, ahora).
Solo C3/C4/C5 escalan, una sola categoria, con umbral estricto en segundos.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from .estados import InsertarEscalamiento, PacienteEnCola
from .objetivos import OBJETIVOS

_CATEGORIAS_ESCALABLES = {3, 4, 5}


def categoria_efectiva(
    categoria: int, hora_triage: datetime, ahora: datetime
) -> tuple[int, bool, str | None]:
    espera_s = (ahora - hora_triage).total_seconds()
    if categoria in _CATEGORIAS_ESCALABLES:
        objetivo = OBJETIVOS[categoria]
        if espera_s / 60 > 2 * objetivo:
            nueva = categoria - 1
            mins = math.ceil(espera_s / 60)
            motivo = (
                f"escalada de C{categoria} a C{nueva}: "
                f"espera {mins} min > 2 x {objetivo} min"
            )
            return nueva, True, motivo
    return categoria, False, None


def excede_objetivo(categoria: int, hora_triage: datetime, ahora: datetime) -> bool:
    """Usa la categoria ORIGINAL."""
    return (ahora - hora_triage).total_seconds() / 60 > OBJETIVOS[categoria]


def umbral_alcanzado_en(categoria: int, hora_triage: datetime) -> datetime:
    return hora_triage + timedelta(minutes=2 * OBJETIVOS[categoria])


def hora_cruce_tiempo_excedido(categoria: int, hora_triage: datetime) -> datetime:
    """Usa la categoria ORIGINAL."""
    return hora_triage + timedelta(minutes=OBJETIVOS[categoria])


def detectar_escalamiento(
    pac: PacienteEnCola,
    ahora: datetime,
    ya_escalado: bool,
    event_id_disparador: str | None,
) -> InsertarEscalamiento | None:
    cat_ef, escalada, _motivo = categoria_efectiva(
        pac.categoria, pac.hora_triage, ahora
    )
    if not escalada or ya_escalado:
        return None
    return InsertarEscalamiento(
        paciente_id=pac.paciente_id,
        categoria_original=pac.categoria,
        categoria_nueva=cat_ef,
        umbral_alcanzado_en=umbral_alcanzado_en(pac.categoria, pac.hora_triage),
        registrado_en=ahora,
        event_id_disparador=event_id_disparador,
    )
