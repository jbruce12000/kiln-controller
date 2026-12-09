"""Profile values are checked, and a delayed start never skips ahead."""
import math
import time

import pytest

import config
import oven as oven_mod
from history import RunHistory
from profiles import Profile, ProfileError, ProfileStore
from settings import settings


@pytest.mark.parametrize("data", [
    [[0, 20], [600, math.nan]],
    [[0, 20], [math.inf, 600]],
    [[-60, 20], [600, 600]],
])
def test_bad_profile_values_are_refused(data):
    with pytest.raises(ProfileError):
        Profile({"name": "bad", "data": data})


def test_store_refuses_a_fahrenheit_typo(tmp_path):
    st = ProfileStore(str(tmp_path))
    for data in ([[0, 20], [600, 9000]], [[0, -100], [600, 600]]):
        with pytest.raises(ProfileError):
            st.save({"name": "bad", "temp_units": "c", "data": data})
    with pytest.raises(ProfileError):
        st.save({"name": "typo", "temp_units": "f", "data": [[0, 70], [3600, 22500]]})
    st.save({"name": "cone6", "temp_units": "f", "data": [[0, 70], [36000, 2232]]})
    assert st.get_profile("cone6")


def test_delayed_start_does_not_seek(tmp_path, monkeypatch):
    monkeypatch.setattr(oven_mod, "SCHEDULE_FILE", str(tmp_path / "scheduled.json"))
    monkeypatch.setattr(oven_mod, "RESTARTS_FILE", str(tmp_path / "restarts.json"))
    monkeypatch.setattr(oven_mod, "LAST_EXIT_FILE", str(tmp_path / "last-exit"))
    monkeypatch.setattr(config, "automatic_restart_state_file", str(tmp_path / "state.json"))
    monkeypatch.setitem(settings._values, "seek_start", True)
    st = ProfileStore(str(tmp_path / "profiles"))
    st.save({"name": "bisque", "temp_units": "c", "data": [[0, 20], [3600, 100], [7200, 600]]})
    o = oven_mod.SimulatedOven(store=st, history=RunHistory(str(tmp_path / "h.json")))
    o.current_temp = lambda: 300.0   # still warm from the last firing
    o.schedule_profile("bisque", time.time() - 1)
    o.start_scheduled()
    assert o.state == "RUNNING" and o.runtime == 0
