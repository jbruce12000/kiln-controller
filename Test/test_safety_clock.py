"""Firing timing must not follow wall-clock changes (DST, NTP steps)."""
import datetime
import types

import oven as oven_mod
from settings import settings


class Clocks:
    '''a monotonic clock and a wall clock that can be stepped separately'''
    def __init__(self, monkeypatch):
        self.mono = 1000.0
        self.wall = 1_700_000_000.0
        monkeypatch.setattr(oven_mod.time, "monotonic", lambda: self.mono)
        monkeypatch.setattr(oven_mod.time, "time", lambda: self.wall)

    def advance(self, seconds):
        self.mono += seconds
        self.wall += seconds


def _real_timing():
    '''the RealOven timing methods on a bare object (no GPIO needed)'''
    o = types.SimpleNamespace(runtime=0.0, start_time=0.0)
    o.get_start_time = lambda: oven_mod.Oven.get_start_time(o)
    o.update_runtime = lambda: oven_mod.Oven.update_runtime(o)
    return o


def test_runtime_ignores_a_wall_clock_step(monkeypatch):
    c = Clocks(monkeypatch)
    o = _real_timing()
    o.start_time = o.get_start_time()
    c.advance(600)
    o.update_runtime()
    assert abs(o.runtime - 600) < 1e-6
    # autumn DST change, or NTP correcting a Pi that booted with an old clock
    c.wall -= 3600
    c.advance(60)
    o.update_runtime()
    assert abs(o.runtime - 660) < 1e-6
    c.wall += 6 * 3600
    c.advance(60)
    o.update_runtime()
    assert abs(o.runtime - 720) < 1e-6


def test_resume_keeps_runtime(monkeypatch):
    c = Clocks(monkeypatch)
    o = _real_timing()
    o.runtime = 1800.0
    o.start_time = o.get_start_time()
    c.advance(30)
    o.update_runtime()
    assert abs(o.runtime - 1830) < 1e-6


def test_safety_clock_is_monotonic(monkeypatch):
    c = Clocks(monkeypatch)
    o = oven_mod.Oven.__new__(oven_mod.Oven)
    t0 = oven_mod.Oven.clock(o)
    c.wall -= 3600
    c.advance(5)
    assert oven_mod.Oven.clock(o) - t0 == 5
    assert oven_mod.Oven.pid_now(o) == c.mono


def test_pid_takes_seconds_and_datetimes():
    window = settings.pid_control_window
    for start, step in ((1000.0, 2.0), (datetime.datetime(2026, 11, 1), datetime.timedelta(seconds=2))):
        pid = oven_mod.PID(kp=1, ki=10, kd=1)
        now = start
        pid.compute(100, 100 - window / 2, now)      # first call: no time delta yet
        assert pid.iterm == 0
        for _ in range(5):
            now = now + step
            pid.compute(100, 100 - window / 2, now)
        assert 0 < pid.iterm <= 100
