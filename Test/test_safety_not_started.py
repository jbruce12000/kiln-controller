"""A firing that will not start or resume must raise an alert, not just a log line."""
import json
import os
import time

import pytest

import config
import notify
import oven as oven_mod
from history import RunHistory
from profiles import ProfileStore
from settings import settings


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(oven_mod, "SCHEDULE_FILE", str(tmp_path / "scheduled.json"))
    monkeypatch.setattr(oven_mod, "RESTARTS_FILE", str(tmp_path / "restarts.json"))
    monkeypatch.setattr(oven_mod, "LAST_EXIT_FILE", str(tmp_path / "last-exit"))
    monkeypatch.setattr(config, "automatic_restart_state_file", str(tmp_path / "state.json"))
    for k, v in {"sim_speedup_factor": 100000, "automatic_restarts": True,
                 "automatic_restart_window": 15}.items():
        monkeypatch.setitem(settings._values, k, v)
    sent = []
    monkeypatch.setattr(notify.notifier, "send", lambda *a, **k: sent.append((a, k)) or True)
    st = ProfileStore(str(tmp_path / "profiles"))
    st.save({"name": "short", "temp_units": "c", "data": [[0, 20], [600, 60], [1200, 60]]})

    def boot():
        o = oven_mod.SimulatedOven(store=st, history=RunHistory(str(tmp_path / "h.json")))
        o.startup()
        return o
    return tmp_path, st, sent, boot


def titles(sent):
    return [a[0] for a, k in sent]


def _running_state_file(tmp_path, profile="short", age_minutes=0):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"state": "RUNNING", "profile": profile, "runtime": 600, "heat_on_total": 0}))
    t = time.time() - age_minutes * 60
    os.utime(p, (t, t))
    return p


def test_long_outage_alerts_once(env):
    tmp_path, st, sent, boot = env
    p = _running_state_file(tmp_path, age_minutes=120)
    o = boot()
    assert o.state == "IDLE"
    assert titles(sent) == ["Firing not resumed"]
    assert "120 minutes" in sent[0][0][1] and not p.exists()
    sent.clear()
    boot()                                   # the next boot is quiet
    assert sent == []


def test_clock_behind_alerts(env):
    tmp_path, st, sent, boot = env
    _running_state_file(tmp_path, age_minutes=-600)
    boot()
    assert titles(sent) == ["Firing not resumed"] and "clock is behind" in sent[0][0][1]


def test_restarts_off_alerts(env, monkeypatch):
    tmp_path, st, sent, boot = env
    monkeypatch.setitem(settings._values, "automatic_restarts", False)
    _running_state_file(tmp_path)
    boot()
    assert titles(sent) == ["Firing not resumed"] and "turned off" in sent[0][0][1]


def test_idle_state_file_is_quiet(env):
    tmp_path, st, sent, boot = env
    (tmp_path / "state.json").write_text(json.dumps({"state": "IDLE"}))
    boot()
    assert sent == []


def test_missing_profile_on_resume_alerts(env):
    tmp_path, st, sent, boot = env
    p = _running_state_file(tmp_path, profile="gone")
    o = boot()
    assert o.state == "IDLE"
    assert titles(sent) == ["Firing not resumed"] and "no longer exists" in sent[0][0][1]
    assert not p.exists()


def test_resume_within_window_still_works(env):
    tmp_path, st, sent, boot = env
    _running_state_file(tmp_path, age_minutes=1)
    o = boot()
    assert o.state == "RUNNING" and "Firing not resumed" not in titles(sent)


def test_delayed_start_missed_while_off_alerts(env):
    tmp_path, st, sent, boot = env
    (tmp_path / "scheduled.json").write_text(json.dumps({"profile": "short", "start_at": time.time() - 3 * 3600}))
    o = boot()
    assert o.state == "IDLE"
    assert titles(sent) == ["Scheduled firing missed"]
    assert not (tmp_path / "scheduled.json").exists()


def test_scheduled_profile_deleted_alerts(env):
    tmp_path, st, sent, boot = env
    o = boot()
    o.schedule_profile("short", time.time() + 3600)
    o.scheduled["profile"] = "gone"
    o.start_scheduled()
    assert o.state == "IDLE" and titles(sent) == ["Scheduled firing not started"]
