import os
import time
from datetime import datetime, timedelta, timezone

from src.dominio.clock import (
    AdvancableClock,
    FixedClock,
    ShiftedClock,
    UTCClock,
)


def test_fixed_clock_siempre_igual():
    t = datetime(2026, 12, 16, 12, 0)
    clock = FixedClock(t)
    assert clock.now() == t
    assert clock.now() == t


def test_advancable_advance():
    t = datetime(2026, 12, 16, 12, 0)
    clock = AdvancableClock(t)
    clock.advance(timedelta(minutes=30))
    assert clock.now() == t + timedelta(minutes=30)


def test_advancable_set():
    t1 = datetime(2026, 12, 16, 12, 0)
    t2 = datetime(2026, 12, 16, 13, 0)
    clock = AdvancableClock(t1)
    clock.set(t2)
    assert clock.now() == t2


def test_shifted_clock_avanza():
    base = datetime(2026, 12, 16, 12, 0)
    clock = ShiftedClock(base)
    t1 = clock.now()
    time.sleep(0.01)
    t2 = clock.now()
    assert t2 > t1
    assert t2 - t1 < timedelta(seconds=5)


def test_todos_naive():
    for clock in (
        UTCClock(),
        FixedClock(datetime(2026, 1, 1)),
        AdvancableClock(datetime(2026, 1, 1)),
        ShiftedClock(datetime(2026, 1, 1)),
    ):
        assert clock.now().tzinfo is None


def test_utcclock_tz_utc(monkeypatch):
    monkeypatch.setenv("URGENCIA_TZ", "UTC")
    ahora = UTCClock().now()
    assert ahora.tzinfo is None
    delta = abs((datetime.now(timezone.utc).replace(tzinfo=None) - ahora).total_seconds())
    assert delta < 5


def test_make_clock_fixed(monkeypatch):
    from src.dominio.clock import make_clock

    monkeypatch.setenv("URGENCIA_CLOCK_FIXED", "2026-12-16T12:00:00")
    clock = make_clock()
    assert isinstance(clock, ShiftedClock)
    assert clock.now().date() == datetime(2026, 12, 16).date()


def test_make_clock_default(monkeypatch):
    from src.dominio.clock import make_clock

    monkeypatch.delenv("URGENCIA_CLOCK_FIXED", raising=False)
    assert isinstance(make_clock(), UTCClock)
