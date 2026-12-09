"""A second Start must never replace a firing that is already running."""
import pytest

import config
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
    monkeypatch.setitem(settings._values, "sim_speedup_factor", 100000)
    st = ProfileStore(str(tmp_path / "profiles"))
    st.save({"name": "short", "temp_units": "c", "data": [[0, 20], [600, 60], [1200, 60]]})
    st.save({"name": "other", "temp_units": "c", "data": [[0, 20], [600, 80], [1200, 80]]})
    return oven_mod.SimulatedOven(store=st, history=RunHistory(str(tmp_path / "h.json")))


@pytest.mark.parametrize("pause", [False, True])
def test_second_start_is_refused_and_the_firing_continues(sim, pause):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)
    sim.runtime = 300
    if pause:
        sim.state = "PAUSED"
    before = sim.state
    with pytest.raises(RuntimeError, match="already"):
        sim.run_profile(sim.store.get_profile("other"), allow_seek=False)
    assert sim.state == before
    assert sim.profile.name == "short" and sim.runtime == 300
    assert sim.history.records == []


def test_start_after_stop_works(sim):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)
    sim.abort_run()
    sim.run_profile(sim.store.get_profile("other"), allow_seek=False)
    assert sim.state == "RUNNING" and sim.profile.name == "other"


def test_start_from_scheduled_still_works(sim):
    import time
    sim.schedule_profile("short", time.time() + 3600)
    assert sim.state == "SCHEDULED"
    sim.run_profile(sim.store.get_profile("other"), allow_seek=False)
    assert sim.state == "RUNNING" and sim.profile.name == "other"
