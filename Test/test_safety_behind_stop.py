"""A kiln that cannot heat fast enough is stopped after the set hours, never one that is waiting to cool."""
import pytest

import config
import notify
import oven as oven_mod
from history import RunHistory
from profiles import ProfileStore
from settings import settings


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.setattr(oven_mod, "SCHEDULE_FILE", str(tmp_path / "scheduled.json"))
    monkeypatch.setattr(oven_mod, "RESTARTS_FILE", str(tmp_path / "restarts.json"))
    monkeypatch.setattr(oven_mod, "LAST_EXIT_FILE", str(tmp_path / "last-exit"))
    monkeypatch.setattr(config, "automatic_restart_state_file", str(tmp_path / "state.json"))
    for k, v in {"sim_speedup_factor": 100000, "behind_schedule_stop_hours": 3, "behind_schedule_minutes": 60}.items():
        monkeypatch.setitem(settings._values, k, v)
    sent = []
    monkeypatch.setattr(notify.notifier, "send", lambda *a, **k: sent.append(a[0]) or True)
    st = ProfileStore(str(tmp_path / "profiles"))
    st.save({"name": "slow", "temp_units": "c", "data": [[0, 20], [36000, 1000]]})
    o = oven_mod.SimulatedOven(store=st, history=RunHistory(str(tmp_path / "h.json")))
    o.run_profile(st.get_profile("slow"), allow_seek=False)
    o.sent = sent
    o.now = 0.0
    monkeypatch.setattr(o, "clock", lambda: o.now)
    return o


def _wait(o, temp, target, hours, step=600):
    o.current_temp = lambda: temp
    o.target = target
    o.catching_up = True
    end = o.now + hours * 3600
    while o.now <= end and o.state == "RUNNING":
        o.check_behind_schedule()
        o.now += step


def test_too_cold_for_the_set_hours_stops(sim):
    _wait(sim, 800, 900, 2.5)
    assert sim.state == "RUNNING" and "Kiln behind schedule" in sim.sent
    _wait(sim, 800, 900, 1)
    assert sim.state == "IDLE" and "Firing stopped: kiln cannot keep up" in sim.sent
    assert "too cold" in sim.last_error


def test_waiting_to_cool_never_stops(sim):
    _wait(sim, 950, 900, 10)
    assert sim.state == "RUNNING"


def test_catching_up_resets_the_timer(sim):
    _wait(sim, 800, 900, 2.5)
    sim.catching_up = False
    sim.check_behind_schedule()
    _wait(sim, 800, 900, 2.5)
    assert sim.state == "RUNNING"


def test_zero_hours_never_stops(sim, monkeypatch):
    monkeypatch.setitem(settings._values, "behind_schedule_stop_hours", 0)
    _wait(sim, 800, 900, 10)
    assert sim.state == "RUNNING"
