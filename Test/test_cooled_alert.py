"""One "Kiln cooled" alert after a firing ends, when the kiln gets down to the set temperature."""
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
    for k, v in {"sim_speedup_factor": 100000, "notify_cooled": True, "cooled_temp": 50.0, "temp_scale": "c"}.items():
        monkeypatch.setitem(settings._values, k, v)
    sent = []
    monkeypatch.setattr(notify.notifier, "send", lambda *a, **k: sent.append(a) or True)
    st = ProfileStore(str(tmp_path / "profiles"))
    st.save({"name": "bisque", "temp_units": "c", "data": [[0, 20], [3600, 900]]})
    o = oven_mod.SimulatedOven(store=st, history=RunHistory(str(tmp_path / "h.json")))
    o.sent = sent
    o.run_profile(st.get_profile("bisque"), allow_seek=False)
    return o


def cooled(o):
    return [a for a in o.sent if a[0] == "Kiln cooled"]


def test_alert_once_when_cooled(sim):
    sim.current_temp = lambda: 800.0
    sim.abort_run("completed")
    sim.check_cooled(300.0)
    assert cooled(sim) == []
    sim.check_cooled(49.0)
    assert len(cooled(sim)) == 1 and "bisque" in cooled(sim)[0][1] and "49" in cooled(sim)[0][1]
    sim.check_cooled(30.0)
    assert len(cooled(sim)) == 1


def test_stopped_firing_also_alerts(sim):
    sim.current_temp = lambda: 400.0
    sim.abort_run("stopped by user")
    sim.check_cooled(45.0)
    assert len(cooled(sim)) == 1


def test_no_alert_if_the_kiln_never_got_hot(sim):
    sim.current_temp = lambda: 30.0
    sim.abort_run("stopped by user")
    sim.check_cooled(25.0)
    assert cooled(sim) == []


def test_off_setting(sim, monkeypatch):
    monkeypatch.setitem(settings._values, "notify_cooled", False)
    sim.current_temp = lambda: 800.0
    sim.abort_run("completed")
    sim.check_cooled(20.0)
    assert cooled(sim) == []


def test_new_firing_cancels_the_pending_alert(sim):
    sim.current_temp = lambda: 800.0
    sim.abort_run("completed")
    sim.run_profile(sim.store.get_profile("bisque"), allow_seek=False)
    sim.check_cooled(20.0)
    assert cooled(sim) == []
