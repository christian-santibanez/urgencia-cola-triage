"""Tipos, efectos, contexto y maquina de transiciones del dominio.

El dominio nunca escribe en la base de datos: devuelve efectos inmutables
que el repositorio aplica dentro de una transaccion BEGIN IMMEDIATE.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Union

TIPOS_EVENTO = frozenset(
    {"llegada", "triage", "inicio_atencion", "alta", "hospitalizacion"}
)

CodigoResultado = Literal["aceptado", "duplicado", "rechazado", "reconciliado"]


@dataclass(frozen=True)
class Evento:
    event_id: str
    paciente_id: str
    tipo: str
    fecha_hora: datetime
    categoria: int | None = None
    box: str | None = None


@dataclass(frozen=True)
class PacienteEnCola:
    paciente_id: str
    categoria: int
    hora_triage: datetime


@dataclass(frozen=True)
class Contexto:
    """Estado del paciente y de la cola en el instante del evento."""

    estado_actual: str | None
    pacientes_en_cola: list[PacienteEnCola]
    ultima_alerta_saturacion: datetime | None
    event_id_ya_existe: bool
    box_actual: str | None = None
    asignacion_activa: bool = False
    escalados: frozenset[str] = field(default_factory=frozenset)
    alertas_tiempo_excedido: frozenset[str] = field(default_factory=frozenset)


# ── Efectos ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class InsertarEvento:
    event_id: str
    paciente_id: str
    tipo: str
    fecha_hora: datetime
    payload: dict


@dataclass(frozen=True)
class InsertarCambioEstado:
    paciente_id: str
    estado_anterior: str | None
    estado_nuevo: str
    categoria: int | None
    event_id: str
    fecha_hora: datetime


@dataclass(frozen=True)
class InsertarEscalamiento:
    paciente_id: str
    categoria_original: int
    categoria_nueva: int
    umbral_alcanzado_en: datetime
    registrado_en: datetime
    event_id_disparador: str | None


@dataclass(frozen=True)
class InsertarAlerta:
    tipo: str
    paciente_id: str | None
    fecha_hora: datetime
    hora_cruce_determinista: datetime | None = None
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class InsertarRechazo:
    motivo: str
    event_id: str | None = None
    paciente_id: str | None = None
    tipo: str | None = None
    fecha_hora: str | None = None
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CancelarAsignacionBox:
    paciente_id: str


@dataclass(frozen=True)
class InsertarDiscrepancia:
    paciente_id: str
    box_sistema_camas: str
    box_evento_triage: str
    event_id: str
    fecha_hora: datetime


Efecto = Union[
    InsertarEvento,
    InsertarCambioEstado,
    InsertarEscalamiento,
    InsertarAlerta,
    InsertarRechazo,
    CancelarAsignacionBox,
    InsertarDiscrepancia,
]


@dataclass(frozen=True)
class ResultadoProcesamiento:
    codigo: CodigoResultado
    efectos: list[Efecto] = field(default_factory=list)


_TRANSICIONES: dict[str | None, frozenset[str]] = {
    None: frozenset({"llegada"}),
    "llegada": frozenset({"triage"}),
    "triage": frozenset({"inicio_atencion"}),
    "inicio_atencion": frozenset({"alta", "hospitalizacion"}),
    "alta": frozenset(),
    "hospitalizacion": frozenset(),
}


def transicion_valida(estado_actual: str | None, tipo: str) -> bool:
    return tipo in _TRANSICIONES.get(estado_actual, frozenset())


def motivo_transicion_invalida(estado_actual: str | None, tipo: str) -> str:
    def _fmt(estado: str | None) -> str:
        return "None" if estado is None else f"'{estado}'"

    return f"transición inválida: estado={_fmt(estado_actual)} tipo={_fmt(tipo)}"
