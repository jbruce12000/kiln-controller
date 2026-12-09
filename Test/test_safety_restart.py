"""A firing that is old, or was stopped, must never resume after a reboot."""
import json
import os
import threading
import time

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
    for k, v in {"sim_speedup_factor": 100000, "automatic_restarts": True}.items():
        monkeypatch.setitem(settings._values, k, v)
    st = ProfileStore(str(tmp_path / "profiles"))
    st.save({"name": "short", "temp_units": "c", "data": [[0, 20], [600, 60], [1200, 60]]})
    return oven_mod.SimulatedOven(store=st, history=RunHistory(str(tmp_path / "h.json")))


def _state(tmp_path):
    with open(tmp_path / "state.json") as f:
        return json.load(f)["state"]


def test_state_file_newer_than_the_clock_counts_as_old(sim, tmp_path):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)
    assert sim.should_i_automatic_restart()
    # the Pi booted on an old saved time: the file looks like it is from the future
    future = time.time() + 3 * 24 * 3600
    os.utime(tmp_path / "state.json", (future, future))
    assert sim.state_file_is_old()
    assert not sim.should_i_automatic_restart()


def test_state_file_within_the_window_still_resumes(sim, tmp_path):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)
    recent = time.time() - 60
    os.utime(tmp_path / "state.json", (recent, recent))
    assert not sim.state_file_is_old()


def test_stop_during_a_periodic_save_is_not_undone(sim, tmp_path, monkeypatch):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)
    real = oven_mod.atomic_write_json
    stalled = threading.Event()

    def slow_write(path, data, **kw):
        if data.get("state") == "RUNNING" and not stalled.is_set():
            stalled.set()
            time.sleep(0.3)   # an SD card that stalls the oven thread's write
        real(path, data, **kw)

    monkeypatch.setattr(oven_mod, "atomic_write_json", slow_write)
    saver = threading.Thread(target=lambda: sim.save_automatic_restart_state(force=True))
    saver.start()
    assert stalled.wait(2)
    sim.abort_run()           # Stop pressed while the periodic save is still writing
    saver.join()
    assert _state(tmp_path) == "IDLE"
    assert not sim.should_i_automatic_restart()


def test_failed_save_after_stop_removes_the_old_running_file(sim, tmp_path, monkeypatch):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)
    assert _state(tmp_path) == "RUNNING"

    def disk_full(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(oven_mod, "atomic_write_json", disk_full)
    sim.abort_run()
    assert not (tmp_path / "state.json").exists()
    assert not sim.should_i_automatic_restart()


def test_failed_save_while_running_keeps_the_file(sim, tmp_path, monkeypatch):
    sim.run_profile(sim.store.get_profile("short"), allow_seek=False)

    def disk_full(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(oven_mod, "atomic_write_json", disk_full)
    sim.save_automatic_restart_state(force=True)
    assert _state(tmp_path) == "RUNNING"   # the firing is still on: keep the last good state
