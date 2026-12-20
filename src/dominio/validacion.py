"""Validacion de entrada: funcion pura sobre el dict crudo del evento.

Nunca produce HTTP 422: toda invalidacion devuelve InsertarRechazo.
Orden de precedencia: event_id, paciente_id, fecha_hora, tipo, categoria, box.
"""
from __future__ import annotations

from datetime import datetime
from typing import Union

from .estados import Evento, InsertarRechazo, TIPOS_EVENTO


def _rechazo(motivo: str, raw: dict, **campos) -> InsertarRechazo:
    return InsertarRechazo(motivo=motivo, payload=dict(raw), **campos)


def _parse_fecha_hora(valor) -> datetime | None:
    if not isinstance(valor, str):
        return None
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return None
    return dt.replace(microsecond=0)


def validar_entrada(raw: dict) -> Union[Evento, InsertarRechazo]:
    event_id = raw.get("event_id")
    paciente_id = raw.get("paciente_id")
    fecha_hora_raw = raw.get("fecha_hora")
    tipo = raw.get("tipo")

    if not isinstance(event_id, str) or not event_id.strip():
        return _rechazo(
            "campo requerido ausente: event_id",
            raw,
            event_id=event_id if isinstance(event_id, str) else None,
            paciente_id=paciente_id if isinstance(paciente_id, str) else None,
        )
    if not isinstance(paciente_id, str) or not paciente_id.strip():
        return _rechazo(
            "campo requerido ausente: paciente_id",
            raw,
            event_id=event_id,
            paciente_id=paciente_id if isinstance(paciente_id, str) else None,
        )

    fecha_hora = _parse_fecha_hora(fecha_hora_raw)
    if fecha_hora is None:
        return _rechazo(
            "fecha_hora inválida",
            raw,
            event_id=event_id,
            paciente_id=paciente_id,
            tipo=tipo if isinstance(tipo, str) else None,
            fecha_hora=fecha_hora_raw if isinstance(fecha_hora_raw, str) else None,
        )

    if not isinstance(tipo, str) or tipo not in TIPOS_EVENTO:
        return _rechazo(
            "tipo desconocido",
            raw,
            event_id=event_id,
            paciente_id=paciente_id,
            tipo=tipo if isinstance(tipo, str) else None,
            fecha_hora=fecha_hora_raw,
        )

    categoria = raw.get("categoria")
    if tipo == "triage":
        if (
            categoria is None
            or isinstance(categoria, bool)
            or not isinstance(categoria, int)
            or not 1 <= categoria <= 5
        ):
            return _rechazo(
                "categoria inválida",
                raw,
                event_id=event_id,
                paciente_id=paciente_id,
                tipo=tipo,
                fecha_hora=fecha_hora_raw,
            )

    box = raw.get("box")
    if tipo == "inicio_atencion":
        box_valido = box.strip() if isinstance(box, str) else None
        if not box_valido:
            return _rechazo(
                "box faltante",
                raw,
                event_id=event_id,
                paciente_id=paciente_id,
                tipo=tipo,
                fecha_hora=fecha_hora_raw,
            )
        box = box_valido
    else:
        box = None

    return Evento(
        event_id=event_id,
        paciente_id=paciente_id,
        tipo=tipo,
        fecha_hora=fecha_hora,
        categoria=categoria if tipo == "triage" else None,
        box=box,
    )
