"""Reloj inyectable. Ningun modulo fuera de este archivo llama a datetime.now()."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class UTCClock:
    """Hora local del sistema; con URGENCIA_TZ=UTC retorna naive-UTC."""

    def now(self) -> datetime:
        if os.environ.get("URGENCIA_TZ") == "UTC":
            return datetime.now(timezone.utc).replace(tzinfo=None)
        return datetime.now()


class FixedClock:
    def __init__(self, t: datetime) -> None:
        self._t = t

    def now(self) -> datetime:
        return self._t


class AdvancableClock:
    def __init__(self, t: datetime) -> None:
        self._t = t

    def now(self) -> datetime:
        return self._t

    def advance(self, delta: timedelta) -> None:
        self._t = self._t + delta

    def set(self, t: datetime) -> None:
        self._t = t


class ShiftedClock:
    """base + (datetime.now() - arranque_proceso); preserva progresion temporal."""

    def __init__(self, base: datetime) -> None:
        self._base = base
        self._arranque = datetime.now()

    def now(self) -> datetime:
        return self._base + (datetime.now() - self._arranque)


def make_clock() -> Clock:
    fijo = os.environ.get("URGENCIA_CLOCK_FIXED")
    if fijo:
        return ShiftedClock(datetime.fromisoformat(fijo))
    return UTCClock()
