import datetime
import importlib.util
import inspect
import io
import json
import os
import sqlite3
import tarfile
import time
import threading
import types
import base64

import bottle
import pytest

import config
import oven
import ovenWatcher
import version


class StubOven:
    """replaces SimulatedOven/RealOven so importing the controller
    does not spawn any hardware or simulation threads."""

    def __init__(self, *args, **kwargs):
        self.pid = types.SimpleNamespace(pidstats={})
        self.state = "IDLE"
        self.run_sequence = 0
        self.ended_run_sequence = 0
        self.end_reasons = {}
        self.idle_since = time.time()

    def set_ovenwatcher(self, watcher):
        pass

    def set_alert_manager(self, manager):
        pass

    def run_profile(self, profile, startat=0, allow_seek=True):
        pass

    def abort_run(self):
        pass

    def shutdown(self):
        pass

    def get_display_pidstats(self):
        return {"ispoint": 0, "setpoint": 0, "err": 0, "pid": 0, "p": 0, "i": 0, "d": 0}


class StubOvenWatcher:
    def __init__(self, oven, *args, **kwargs):
        pass

    def record(self, profile):
        pass

    def add_observer(self, wsock):
        pass


def load_controller():
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "kiln-controller.py"))
    spec = importlib.util.spec_from_file_location("kiln_controller", path)
    module = importlib.util.module_from_spec(spec)

    saved = (oven.SimulatedOven, oven.RealOven, ovenWatcher.OvenWatcher)
    oven.SimulatedOven = StubOven
    oven.RealOven = StubOven
    ovenWatcher.OvenWatcher = StubOvenWatcher
    try:
        spec.loader.exec_module(module)
    finally:
        oven.SimulatedOven, oven.RealOven, ovenWatcher.OvenWatcher = saved
    return module


controller = load_controller()


@pytest.fixture(autouse=True)
def fast_sleeps(monkeypatch):
    """handler/poll loops yield via gevent.sleep (fix #4) or legacy
    time.sleep; stub both so websocket and fork tests never really
    wait their delay seconds"""
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    monkeypatch.setattr(controller.gevent, "sleep", lambda secs: None)


########################################################################
# routes
########################################################################


def test_index_serves_spa(monkeypatch):
    html = controller.index()
    assert html.headers["Content-Type"].startswith("text/html")


def test_state_redirects_to_details():
    with pytest.raises(bottle.HTTPResponse) as excinfo:
        controller.state()
    assert excinfo.value.status_code == 302
    assert excinfo.value.headers["Location"].endswith("/#details")


def test_api_dump_returns_targz(monkeypatch, tmp_path):
    monkeypatch.setattr(
        controller.subprocess,
        "check_output",
        lambda *a, **k: b"2024-01-01 INFO oven: temp=100\n2024-01-01 ERROR kiln-controller: boom\n",
    )
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    state_file = tmp_path / "state.json"
    state_file.write_text('{"state": "RUNNING"}')
    monkeypatch.setattr(config, "automatic_restart_state_file", str(state_file))
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "cone-05.json").write_text(
        json.dumps({"name": "cone-05", "data": [[0, 200], [3600, 200]]})
    )
    (profiles_dir / "bisque.json").write_text(json.dumps({"name": "bisque", "data": [[0, 100]]}))
    monkeypatch.setattr(controller, "profile_path", str(profiles_dir))
    db_path = tmp_path / "firings.db"
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE firings (id INTEGER PRIMARY KEY, profile TEXT)")
    con.execute("INSERT INTO firings (profile) VALUES ('cone-05')")
    con.commit()
    con.close()
    monkeypatch.setattr(config, "firing_db_file", str(db_path))

    resp = controller.api_dump()
    assert resp.headers["Content-Type"] == "application/gzip"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert "kiln-config-dump.tar.gz" in resp.headers["Content-Disposition"]

    tar = tarfile.open(fileobj=io.BytesIO(resp.body), mode="r:gz")
    assert set(tar.getnames()) == {
        "config.py",
        "state.json",
        "profiles/cone-05.json",
        "profiles/bisque.json",
        "firings.db",
        "kiln.logs",
        "version.txt",
    }
    assert tar.extractfile("version.txt").read().decode().strip() == version.__version__
    assert "INFO oven: temp=100" in tar.extractfile("kiln.logs").read().decode()
    assert '{"state": "RUNNING"}' in tar.extractfile("state.json").read().decode()
    profile = json.loads(tar.extractfile("profiles/cone-05.json").read().decode())
    assert profile == {"name": "cone-05", "data": [[0, 200], [3600, 200]]}
    # config.py must be the real repo config
    assert "emergency_shutoff_temp" in tar.extractfile("config.py").read().decode()
    # firings.db must be a queryable sqlite copy of the firing db
    db_raw = tar.extractfile("firings.db").read()
    assert db_raw[:6] == b"SQLite"
    copy_path = tmp_path / "firings-copy.db"
    copy_path.write_bytes(db_raw)
    copy = sqlite3.connect(str(copy_path))
    try:
        rows = copy.execute("SELECT profile FROM firings").fetchall()
    finally:
        copy.close()
    assert rows == [("cone-05",)]


def test_api_dump_without_profiles(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.subprocess, "check_output", lambda *a, **k: b"")
    state_file = tmp_path / "state.json"
    state_file.write_text("{}")
    monkeypatch.setattr(config, "automatic_restart_state_file", str(state_file))
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(controller, "profile_path", str(profiles_dir))
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(config, "firing_db_file", str(tmp_path / "missing.db"))
    resp = controller.api_dump()
    tar = tarfile.open(fileobj=io.BytesIO(resp.body), mode="r:gz")
    assert set(tar.getnames()) == {"config.py", "state.json", "kiln.logs", "version.txt"}


def test_api_dump_skips_missing_db(monkeypatch, tmp_path):
    # an absent/unreadable firing db must not fail the dump, it is
    # just left out like any other unreadable file
    monkeypatch.setattr(controller.subprocess, "check_output", lambda *a, **k: b"")
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    state_file = tmp_path / "state.json"
    state_file.write_text("{}")
    monkeypatch.setattr(config, "automatic_restart_state_file", str(state_file))
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(controller, "profile_path", str(profiles_dir))
    monkeypatch.setattr(config, "firing_db_file", str(tmp_path / "does-not-exist.db"))
    resp = controller.api_dump()
    tar = tarfile.open(fileobj=io.BytesIO(resp.body), mode="r:gz")
    assert "firings.db" not in tar.getnames()
    assert set(tar.getnames()) == {"config.py", "state.json", "kiln.logs", "version.txt"}


def test_api_dump_refused_while_firing(monkeypatch, tmp_path):
    # the journal replay can take minutes, so a config dump must be
    # refused while a firing (running or paused) is active
    for state in ("RUNNING", "PAUSED"):
        monkeypatch.setattr(controller.oven, "state", state)
        resp = controller.api_dump()
        assert resp.status_code == 409
        body = json.loads(resp.body)
        assert body["success"] is False
        assert "firing is active" in body["error"]


def test_api_dump_allowed_while_idle_or_tuning(monkeypatch, tmp_path):
    # tuning does not count as an active firing, so dumps are allowed
    monkeypatch.setattr(controller.subprocess, "check_output", lambda *a, **k: b"")
    monkeypatch.setattr(config, "firing_db_file", str(tmp_path / "missing.db"))
    for state in ("IDLE", "TUNING"):
        monkeypatch.setattr(controller.oven, "state", state)
        resp = controller.api_dump()
        assert resp.status_code != 409


def test_gather_log_lines_has_no_timeout():
    # the journal replay can legitimately take minutes, so gather_log_lines
    # must not impose a timeout on journalctl
    src = inspect.getsource(controller.gather_log_lines)
    assert "timeout 60" not in src
    assert "journalctl" in src


def test_gather_log_lines_bounded_query(monkeypatch):
    # since/until bound the journal query; bounds are validated so only
    # calendar timestamps reach the command line
    seen = {}

    def fake_check_output(cmd, **kwargs):
        seen["cmd"] = cmd
        return b""

    monkeypatch.setattr(controller.subprocess, "check_output", fake_check_output)
    assert (
        controller.gather_log_lines(since="2026-08-12 19:20:18", until="2026-08-12 20:00:00") == []
    )
    assert "--since" in seen["cmd"] and "--until" in seen["cmd"]
    with pytest.raises(ValueError):
        controller.gather_log_lines(since='2026-08-12"; rm -rf /')


########################################################################
# firing export (config tab csv): parsing, consolidation, endpoints.
# the full journal replay runs in a background thread; request
# handlers only serve the snapshot or run bounded queries, so a big
# journal can never stall the server again.
########################################################################

_FIRING_L1 = "x 2026-08-12 19:20:18,315 INFO oven: Running schedule cone-05 starting at 0 minutes"
_FIRING_S1 = (
    "x 2026-08-12 19:20:18,345 INFO oven: "
    "temp=65.00, target=200.00, error=135.00, pid=0.00, "
    "p=468.45, i=0.00, d=0.00, heat_on=0.40, heat_off=1.60, "
    "run_time=0, total_time=54600, time_left=54599"
)
_FIRING_S2 = (
    "x 2026-08-12 19:20:20,348 INFO oven: "
    "temp=65.03, target=200.00, error=134.97, pid=0.00, "
    "p=468.34, i=0.00, d=0.00, heat_on=0.40, heat_off=1.60, "
    "run_time=2, total_time=54600, time_left=54598"
)
_FIRING_L2 = "x 2026-08-12 19:32:07,392 INFO oven: Running schedule cone-05 starting at 4 minutes"
_FIRING_S3 = (
    "x 2026-08-12 19:32:09,394 INFO oven: "
    "temp=66.00, target=200.00, error=134.00, pid=0.00, "
    "p=1.00, i=0.00, d=0.00, heat_on=0.40, heat_off=1.60, "
    "run_time=0, total_time=54600, time_left=54598"
)
_FIRING_RESUME = (
    "x 2026-08-12 19:32:07,380 INFO oven: automatically "
    "restarting profile = "
    "/home/jbruce/repos/kiln-controller/storage/profiles/"
    "cone-05.json at minute = "
)


@pytest.fixture
def firings_state():
    """pristine firing snapshot, restored after the test."""
    state = controller._firings_state
    saved = {k: (list(v) if isinstance(v, list) else v) for k, v in state.items()}
    state.update(
        {
            "metas": [],
            "last_line": None,
            "last_stamp": None,
            "resume_pending": None,
            "updated": 0.0,
            "refreshing": False,
            "error": None,
        }
    )
    state.pop("starts_seen", None)
    yield state
    state.update(saved)


def test_parse_firings_groups_samples():
    firings = controller.parse_firings([_FIRING_L1, _FIRING_S1, _FIRING_S2])
    assert len(firings) == 1
    firing = firings[0]
    assert (firing["id"], firing["profile"]) == (0, "cone-05")
    assert firing["start"] == "2026-08-12 19:20:18,315"
    assert firing["end"] == "2026-08-12 19:20:20,348"
    assert len(firing["samples"]) == 2
    assert firing["samples"][0]["temp"] == "65.00"
    assert firing["resumed"] is False


def test_parse_firings_detects_resume_marker():
    firings = controller.parse_firings([_FIRING_RESUME, _FIRING_L2])
    assert firings[0]["resumed"] is True


def test_consolidate_firings_merges_restart_resume():
    # resume marker merges regardless of the gap; without one, only a
    # same-profile start within the merge window merges
    lines = [_FIRING_L1, _FIRING_S1, _FIRING_RESUME, _FIRING_L2, _FIRING_S3]
    merged = controller.consolidate_firings(controller.parse_firings(lines))
    assert len(merged) == 1
    assert (
        merged[0]["samples"]
        == controller.parse_firings(lines)[0]["samples"]
        + controller.parse_firings(lines)[1]["samples"]
    )
    assert merged[0]["start"] == "2026-08-12 19:20:18,315"
    assert merged[0]["end"] == "2026-08-12 19:32:09,394"


def test_consolidate_firings_splits_profile_and_gap():
    def run_line(ts, name):
        return "x %s INFO oven: Running schedule %s starting at 0 minutes" % (ts, name)

    def sample_line(ts):
        return (
            "x %s INFO oven: temp=65.00, target=200.00, error=1.00, "
            "pid=0.00, p=1.00, i=0.00, d=0.00, heat_on=0.40, "
            "heat_off=1.60, run_time=0, total_time=100, time_left=100" % ts
        )

    lines = [
        run_line("2026-08-12 19:20:18,000", "a"),
        sample_line("2026-08-12 19:20:18,100"),
        # same profile 44s later: continuation
        run_line("2026-08-12 19:21:02,000", "a"),
        sample_line("2026-08-12 19:21:02,100"),
        # same profile 39min later: a new firing
        run_line("2026-08-12 20:00:00,000", "a"),
        sample_line("2026-08-12 20:00:02,000"),
        # other profile: a new firing
        run_line("2026-08-12 20:05:00,000", "b"),
        sample_line("2026-08-12 20:05:02,000"),
    ]
    merged = controller.consolidate_firings(controller.parse_firings(lines))
    assert [(f["id"], f["profile"], len(f["samples"])) for f in merged] == [
        (0, "a", 2),
        (2, "a", 1),
        (3, "b", 1),
    ]


def test_merge_lines_consolidates_snapshot(firings_state):
    assert (
        controller._merge_firing_lines(
            [_FIRING_L1, _FIRING_S1, _FIRING_RESUME, _FIRING_L2, _FIRING_S3]
        )
        == "ok"
    )
    metas = firings_state["metas"]
    assert len(metas) == 1
    assert metas[0]["samples"] == 2
    assert metas[0]["start"] == "2026-08-12 19:20:18,315"
    assert metas[0]["end"] == "2026-08-12 19:32:09,394"


def test_merge_lines_lost_anchor(firings_state):
    firings_state["last_line"] = "gone from the journal"
    assert controller._merge_firing_lines(["something else"]) == "lost-anchor"


def _seed_db(tmp_path, firings=1, samples_per=2, profile="cone-05"):
    """seed a tmp firings.db; returns [(db_id, run_started)]. db ids
    are stable autoincrement ids, newest last."""
    from firing_db import FiringDb

    path = str(tmp_path / "firings.db")
    db = FiringDb(path, prune_on_start=False)
    ids = []
    for i in range(firings):
        started = 1700000000.0 + i * 10000
        for j in range(samples_per):
            db.record_state(
                {
                    "runtime": j * 2,
                    "temperature": 65.0 + j,
                    "target": 200.0,
                    "state": "RUNNING",
                    "heat": 1.0,
                    "totaltime": 100,
                    "cost": 0.1,
                    "heat_rate": 50.0,
                    "catching_up": False,
                    "temp_errors": 0,
                    "profile": profile if firings == 1 else "%s-%d" % (profile, i),
                    "run_id": i + 1,
                    "pidstats": {
                        "p": 1.0,
                        "i": 0.5,
                        "d": 0.1,
                        "err": 135.0,
                        "pid": 2.0,
                        "out": 0.5,
                    },
                    "run_started": started,
                }
            )
        row = db._con.execute("SELECT id FROM firings WHERE run_started = ?", (started,)).fetchone()
        ids.append((row[0], started))
    db.close()
    return path, ids


def _use_db(monkeypatch, path):
    monkeypatch.setattr(config, "firing_db_file", path, raising=False)


def test_api_firings_lists_newest_first(monkeypatch, tmp_path):
    # the request path only runs a fast indexed db query
    path, ids = _seed_db(tmp_path, firings=2, profile="cone-05")
    _use_db(monkeypatch, path)
    resp = json.loads(controller.api_firings())
    assert resp["success"] is True
    assert resp["refreshing"] is False
    assert resp["error"] is None
    assert [f["profile"] for f in resp["firings"]] == ["cone-05-1", "cone-05-0"]
    assert resp["firings"][0]["samples"] == 2
    assert resp["firings"][0]["id"] == ids[1][0]


def test_api_firings_empty_db(monkeypatch, tmp_path):
    from firing_db import FiringDb

    path = str(tmp_path / "empty.db")
    FiringDb(path, prune_on_start=False).close()
    _use_db(monkeypatch, path)
    resp = json.loads(controller.api_firings())
    assert resp["success"] is True
    assert resp["firings"] == []


def test_api_firings_kicks_stale_refresh(monkeypatch, tmp_path):
    # the db listing is always current: no background refresh needed
    path, _ = _seed_db(tmp_path)
    _use_db(monkeypatch, path)
    resp = json.loads(controller.api_firings())
    assert resp["success"] is True
    assert resp["refreshing"] is False


def test_api_firing_csv_serves_db_samples(monkeypatch, tmp_path):
    path, ids = _seed_db(tmp_path, firings=1, samples_per=3)
    _use_db(monkeypatch, path)
    resp = controller.api_firing_csv(str(ids[0][0]))
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "text/csv"
    assert "attachment" in resp.headers["Content-Disposition"]
    rows = resp.body.strip().splitlines()
    assert rows[0].split(",") == controller.FIRING_CSV_COLUMNS
    assert len(rows) == 4  # header plus three samples
    assert "cone-05" in rows[1]


def test_api_firing_csv_rejects_bad_ids(monkeypatch, tmp_path):
    path, _ = _seed_db(tmp_path)
    _use_db(monkeypatch, path)
    assert controller.api_firing_csv("nope").status_code == 400
    assert controller.api_firing_csv("99").status_code == 404


def test_api_firings_refresh_starts_background(monkeypatch):
    # refresh is a no-op now: the db listing never goes stale
    assert controller.api_firings_refresh() == {"success": True, "refreshing": False}


def _tail_lines_chronological():
    """chronological journal window: three separate firings, newest last."""
    return [
        "x 2026-08-16 14:04:33,776 INFO oven: Running schedule test-fast starting at 0 minutes",
        "x 2026-08-16 14:05:44,295 INFO oven: Running schedule candling starting at 0 minutes",
        "x 2026-08-17 02:51:57,993 INFO oven: Running schedule glaze starting at 0 minutes",
        "x 2026-08-17 02:52:00,000 INFO oven: temp=70.00, target=150.00, "
        "error=1.00, pid=1.00, p=1.00, i=0.00, d=0.00, heat_on=2.00, "
        "heat_off=0.00, run_time=0, total_time=200, time_left=200",
    ]


def test_reverse_tail_lines_stops_after_enough_starts(monkeypatch):
    # the reverse tail stops the journal once enough firing starts
    # are seen, so a huge journal is never fully read
    seen = {}

    class FakeStdout(list):
        closed = False

        def close(self):
            self.closed = True

    class FakeProc(object):
        def __init__(self):
            # newest-first, with more lines after the second start
            # that must never be read
            self.stdout = FakeStdout(_tail_lines_chronological()[::-1] + ["OLD LINE"])

        def terminate(self):
            seen["terminated"] = True

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(controller.subprocess, "Popen", lambda *a, **k: FakeProc())
    assert list(controller._reverse_tail_lines(2)) == _tail_lines_chronological()[::-1][:3]
    assert seen.get("terminated") is True


def test_tail_build_uses_recent_window(monkeypatch, firings_state):
    # when the last week holds enough firing starts only that small
    # window is parsed (seconds, not minutes)
    assert controller.FIRING_LIST_LIMIT + 1 == 21
    many = []
    for i in range(21):
        many.append(
            "x 2026-10-03 12:%02d:00,000 INFO oven: Running "
            "schedule p%d starting at 0 minutes" % (i, i)
        )
    monkeypatch.setattr(controller, "gather_log_lines", lambda since=None, until=None: list(many))

    def no_reverse(want):
        raise AssertionError("slow path must not run")

    monkeypatch.setattr(controller, "_reverse_tail_lines", no_reverse)
    controller._tail_build_firings()
    metas = firings_state["metas"]
    assert len(metas) == 20
    assert metas[0]["profile"] == "p1"  # oldest extra start bounds it
    assert metas[-1]["profile"] == "p20"


def test_tail_build_lists_recent_firings(monkeypatch, firings_state):
    # too few starts in the recent window: stream the journal tail
    # newest-first instead
    monkeypatch.setattr(controller, "gather_log_lines", lambda since=None, until=None: [])
    monkeypatch.setattr(
        controller, "_reverse_tail_lines", lambda want: iter(_tail_lines_chronological()[::-1])
    )
    controller._tail_build_firings()
    metas = firings_state["metas"]
    assert [m["profile"] for m in metas] == ["test-fast", "candling", "glaze"]
    assert metas[-1]["samples"] == 1
    # the newest raw line anchors incremental refreshes
    assert firings_state["last_line"].startswith("x 2026-08-17 02:52:00")
    assert firings_state["last_stamp"] == "2026-08-17 02:52:00"
    # each firing is bounded by the next firing's start
    assert metas[0]["until"] == "2026-08-16 14:05:44"
    assert metas[-1]["until"] is None


def test_tail_build_empty_journal(monkeypatch, firings_state):
    monkeypatch.setattr(controller, "gather_log_lines", lambda since=None, until=None: [])
    monkeypatch.setattr(controller, "_reverse_tail_lines", lambda want: iter([]))
    controller._tail_build_firings()
    assert firings_state["metas"] == []
    assert firings_state["last_line"] is None


def test_api_firings_ids_are_stable(monkeypatch, tmp_path):
    path, ids = _seed_db(tmp_path, firings=3, samples_per=1, profile="glaze")
    _use_db(monkeypatch, path)
    resp = json.loads(controller.api_firings())
    # newest first, stable db ids (not positional indexes)
    assert [(f["id"], f["profile"]) for f in resp["firings"]] == [
        (ids[2][0], "glaze-2"),
        (ids[1][0], "glaze-1"),
        (ids[0][0], "glaze-0"),
    ]
    # csv addresses the db id directly
    csv_resp = controller.api_firing_csv(str(ids[2][0]))
    assert csv_resp.status_code == 200
    assert "glaze-2" in csv_resp.body


########################################################################
# config helpers
########################################################################


def test_get_config():
    d = json.loads(controller.get_config())
    assert set(d) == {
        "simulate",
        "temp_scale",
        "time_scale_slope",
        "time_scale_profile",
        "kwh_rate",
        "currency_type",
        "github_sharing_enabled",
        "version",
    }
    assert d["kwh_rate"] == config.kwh_rate
    assert d["simulate"] == config.simulate
    assert d["version"] == version.__version__


########################################################################
# temperature unit helpers
########################################################################


def test_convert_to_c():
    profile = {"data": [[0, 32], [100, 212]]}
    out = controller.convert_to_c(profile)
    assert out["data"] == [(0, 0.0), (100, 100.0)]


def test_convert_to_f():
    profile = {"data": [[0, 0], [100, 100]]}
    out = controller.convert_to_f(profile)
    assert out["data"] == [(0, 32.0), (100, 212.0)]


def test_convert_to_c_empty_data():
    assert controller.convert_to_c({"data": []})["data"] == []


def test_convert_to_f_empty_data():
    assert controller.convert_to_f({"data": []})["data"] == []


def test_convert_round_trip():
    profile = {"data": [[0, -40], [3600, 25], [7200, 100], [10800, 2000]]}
    original = [tuple(p) for p in profile["data"]]
    out = controller.convert_to_f(controller.convert_to_c(profile))
    assert len(out["data"]) == len(original)
    for (s1, t1), (s2, t2) in zip(out["data"], original):
        assert s1 == pytest.approx(s2)
        assert t1 == pytest.approx(t2)


def test_get_config_temp_scale(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "c")
    assert json.loads(controller.get_config())["temp_scale"] == "c"
    monkeypatch.setattr(config, "temp_scale", "f")
    assert json.loads(controller.get_config())["temp_scale"] == "f"


def test_add_temp_units_converts_even_if_already_tagged(monkeypatch):
    # incoming profiles are always display scale, so the temp_units tag
    # is ignored and the data is force-converted to celsius for storage
    monkeypatch.setattr(config, "temp_scale", "f")
    profile = {"name": "x", "temp_units": "c", "data": [[0, 32]]}
    out = controller.add_temp_units(profile)
    assert out["temp_units"] == "c"
    assert out["data"] == [(0, 0.0)]


def test_add_temp_units_f_scale_converts(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "f")
    profile = {"name": "x", "data": [[0, 32], [100, 212]]}
    out = controller.add_temp_units(profile)
    assert out["temp_units"] == "c"
    assert out["data"] == [(0, 0.0), (100, 100.0)]


def test_add_temp_units_capital_f_scale_converts_like_lowercase(monkeypatch):
    # temp_scale "F" used to skip the conversion, so a profile entered as
    # 1800 was stored tagged "c" and run as 1800 C
    monkeypatch.setattr(config, "temp_scale", "F")
    out = controller.add_temp_units({"name": "x", "data": [[0, 32], [100, 1832]]})
    assert out["temp_units"] == "c"
    assert out["data"][1][1] == pytest.approx(1000)


def test_normalize_temp_units_capital_f_scale(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "F")
    out = controller.normalize_temp_units([{"name": "a", "temp_units": "c", "data": [[0, 100]]}])
    assert out[0]["temp_units"] == "f"
    assert out[0]["data"][0][1] == pytest.approx(212)


def test_normalize_temp_units_capital_c_tag(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "f")
    out = controller.normalize_temp_units([{"name": "a", "temp_units": "C", "data": [[0, 100]]}])
    assert out[0]["temp_units"] == "f"
    assert out[0]["data"][0][1] == pytest.approx(212)


def test_profile_for_display_capital_scale_and_tags(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "F")
    out = controller.profile_for_display({"name": "a", "temp_units": "C", "data": [[0, 100]]})
    assert out["temp_units"] == "f"
    assert out["data"] == [[0, pytest.approx(212)]]


def test_profile_for_display_rejects_unknown_temp_units():
    with pytest.raises(ValueError):
        controller.profile_for_display({"name": "a", "temp_units": "kelvin", "data": [[0, 100]]})


def test_get_config_reports_normalised_temp_scale(monkeypatch):
    # the web ui compares temp_scale == "c" exactly
    monkeypatch.setattr(config, "temp_scale", "C")
    assert json.loads(controller.get_config())["temp_scale"] == "c"
    monkeypatch.setattr(config, "temp_scale", "F")
    assert json.loads(controller.get_config())["temp_scale"] == "f"


def test_controller_refuses_to_start_with_invalid_temp_scale(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "kelvin")
    with pytest.raises(SystemExit, match="temp_scale"):
        load_controller()


def test_save_config_rejects_invalid_temp_scale_and_restores(monkeypatch, tmp_path):
    cfg = tmp_path / "config.py"
    cfg.write_text('temp_scale = "f"\n')
    monkeypatch.setattr(config, "__file__", str(cfg))
    monkeypatch.setattr(config, "temp_scale", "f")
    monkeypatch.setattr(
        controller,
        "reload_config_module",
        lambda: exec(cfg.read_text(), config.__dict__),
    )
    with pytest.raises(ValueError, match="temp_scale"):
        controller.save_config('temp_scale = "kelvin"\n')
    assert cfg.read_text() == 'temp_scale = "f"\n'
    assert config.temp_scale == "f"
    controller.save_config('temp_scale = "C"\n')
    assert config.temp_scale == "C"


def test_add_temp_units_c_scale_no_conversion(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "c")
    profile = {"name": "x", "data": [[0, 0], [100, 100]]}
    out = controller.add_temp_units(profile)
    assert out["temp_units"] == "c"
    assert out["data"] == [[0, 0], [100, 100]]


def test_normalize_temp_units(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "f")
    profiles = [
        {"name": "a", "temp_units": "c", "data": [[0, 0], [100, 100]]},
        {"name": "b", "data": [[0, 200], [3600, 200]]},
    ]
    out = controller.normalize_temp_units(profiles)
    assert out[0]["temp_units"] == "f"
    assert out[0]["data"] == [(0, 32.0), (100, 212.0)]
    assert "temp_units" not in out[1]


def test_normalize_temp_units_c_scale_converts_f_stored(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "c")
    profiles = [
        {"name": "a", "temp_units": "c", "data": [[0, 0]]},
        {"name": "b", "temp_units": "f", "data": [[0, 32]]},
    ]
    out = controller.normalize_temp_units(profiles)
    assert out[0]["data"] == [[0, 0]]
    assert out[0]["temp_units"] == "c"
    assert out[1]["data"] == [(0, 0.0)]
    assert out[1]["temp_units"] == "c"


def test_normalize_temp_units_f_scale_untouched(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "f")
    profile = {"name": "a", "temp_units": "f", "data": [[0, 32], [100, 212]]}
    out = controller.normalize_temp_units([profile])
    assert out[0]["temp_units"] == "f"
    assert out[0]["data"] == [[0, 32], [100, 212]]


def test_normalize_temp_units_mixed_scales(monkeypatch):
    monkeypatch.setattr(config, "temp_scale", "f")
    profiles = [
        {"name": "a", "temp_units": "c", "data": [[0, 0], [100, 100]]},
        {"name": "b", "temp_units": "f", "data": [[0, 32]]},
    ]
    out = controller.normalize_temp_units(profiles)
    assert out[0]["temp_units"] == "f"
    assert out[0]["data"] == [(0, 32.0), (100, 212.0)]
    assert out[1]["temp_units"] == "f"
    assert out[1]["data"] == [[0, 32]]


########################################################################
# profile storage helpers
########################################################################


def test_get_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "a.json").write_text(
        json.dumps({"name": "a", "temp_units": "c", "data": [[0, 0], [100, 100]]})
    )
    (tmp_path / "b.json").write_text(json.dumps({"name": "b", "data": [[0, 32]]}))

    profiles = json.loads(controller.get_profiles())
    assert len(profiles) == 2
    by_name = {p["name"]: p for p in profiles}
    assert set(by_name) == {"a", "b"}
    # config.temp_scale is f, so c-stored profiles come back in f
    assert by_name["a"]["temp_units"] == "f"
    assert by_name["a"]["data"] == [[0, 32.0], [100, 212.0]]
    assert "temp_units" not in by_name["b"]


def test_get_profiles_missing_directory(monkeypatch):
    monkeypatch.setattr(controller, "profile_path", "/nonexistent/dir/xyz")
    assert controller.get_profiles() == "[]"


def test_get_profiles_c_scale_untouched(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    monkeypatch.setattr(config, "temp_scale", "c")
    (tmp_path / "a.json").write_text(
        json.dumps({"name": "a", "temp_units": "c", "data": [[0, 0], [100, 100]]})
    )

    profiles = json.loads(controller.get_profiles())
    assert profiles[0]["temp_units"] == "c"
    assert profiles[0]["data"] == [[0, 0], [100, 100]]


def test_get_profiles_sorted_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    for name in ("zebra", "alpha", "mike"):
        (tmp_path / (name + ".json")).write_text(json.dumps({"name": name, "data": [[0, 0]]}))

    profiles = json.loads(controller.get_profiles())
    assert [p["name"] for p in profiles] == ["alpha", "mike", "zebra"]


def test_find_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "test-fast.json").write_text(
        json.dumps({"name": "test-fast", "data": [[0, 200], [3600, 200]]})
    )

    profile = controller.find_profile("test-fast")
    assert profile["name"] == "test-fast"
    assert controller.find_profile("missing") is None


def test_find_profile_returns_raw_celsius_storage(monkeypatch, tmp_path):
    # profiles are stored in celsius, find_profile must hand back the
    # raw stored values regardless of the display scale
    monkeypatch.setattr(config, "temp_scale", "f")
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "x.json").write_text(
        json.dumps({"name": "x", "temp_units": "c", "data": [[0, 100]]})
    )

    profile = controller.find_profile("x")
    assert profile["data"] == [[0, 100]]  # 100c, not 212f


def test_save_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    profile = {"name": "foo", "data": [[0, 200], [3600, 2000]]}

    assert controller.save_profile(dict(profile)) is True
    assert (tmp_path / "foo.json").exists()
    # force=False refuses to overwrite
    assert controller.save_profile(dict(profile)) is False
    # force=True overwrites
    assert controller.save_profile(dict(profile), force=True) is True

    saved = json.loads((tmp_path / "foo.json").read_text())
    assert saved["name"] == "foo"
    assert saved["temp_units"] == "c"


def test_save_profile_persists_description(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    profile = {"name": "foo", "data": [[0, 200], [3600, 2000]], "description": "Bisque to cone 05"}

    assert controller.save_profile(dict(profile)) is True
    saved = json.loads((tmp_path / "foo.json").read_text())
    assert saved["description"] == "Bisque to cone 05"


def test_get_profiles_returns_description(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "a.json").write_text(
        json.dumps({"name": "a", "data": [[0, 0]], "description": "my bisque schedule"})
    )

    profiles = json.loads(controller.get_profiles())
    assert profiles[0]["description"] == "my bisque schedule"


def test_find_profile_skips_corrupt_files(tmp_path, monkeypatch):
    """one corrupt profile file must not break running a good profile"""
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "good.json").write_text(json.dumps({"name": "good", "data": [[0, 100]]}))
    (tmp_path / "corrupt.json").write_text('{"name": "half-wri')  # truncated
    (tmp_path / "notanobject.json").write_text("[1, 2, 3]")  # json, not an object

    assert controller.find_profile("good")["name"] == "good"
    assert controller.find_profile("missing") is None


def test_get_profiles_skips_corrupt_files(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "a.json").write_text(json.dumps({"name": "a", "data": [[0, 0]]}))
    (tmp_path / "b.json").write_text("{oops")
    (tmp_path / "c.json").write_text('"just a string"')
    # a profile without a name must not break sorting either
    (tmp_path / "d.json").write_text(json.dumps({"data": [[0, 0]]}))

    profiles = json.loads(controller.get_profiles())
    # missing name sorts as ''
    assert [p.get("name") for p in profiles] == [None, "a"]


def test_delete_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "bar.json").write_text(json.dumps({"name": "bar", "data": []}))
    assert controller.delete_profile({"name": "bar"}) is True
    assert not (tmp_path / "bar.json").exists()


def test_delete_profile_missing_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        controller.delete_profile({"name": "nope"})


@pytest.mark.parametrize("bad", ["../evil", "foo/bar", "", " ", "a b", None, 5, {"x": 1}])
def test_save_profile_rejects_unsafe_names(tmp_path, monkeypatch, bad):
    """profile names become filenames; a crafted name must not be able to
    write outside the profiles directory"""
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    assert controller.save_profile({"name": bad, "data": [[0, 200], [3600, 200]]}) is False
    assert list(tmp_path.iterdir()) == []


def test_save_profile_rejects_non_dict(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    assert controller.save_profile(None) is False
    assert controller.save_profile("{'name': '../evil'}") is False
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad", ["../evil", "foo/bar", "", None, 5])
def test_delete_profile_rejects_unsafe_names(tmp_path, monkeypatch, bad):
    """a crafted name must not delete files outside the profiles directory"""
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    keep = tmp_path / "keep.json"
    keep.write_text("{}")

    assert controller.delete_profile({"name": bad, "data": []}) is False
    assert keep.exists()


def test_delete_profile_rejects_non_dict(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    assert controller.delete_profile(None) is False


########################################################################
# scheduled runs
########################################################################


@pytest.fixture
def scheduler(monkeypatch, tmp_path):
    from lib.scheduler import Scheduler

    sched = Scheduler(state_file=str(tmp_path / "schedules.json"))
    monkeypatch.setattr(controller, "scheduler", sched)
    return sched


def test_parse_start_time_epoch():
    now = time.time() + 3600
    assert controller.parse_start_time(now) == now


def test_parse_start_time_iso():
    epoch = controller.parse_start_time("2030-01-02T03:04")
    assert epoch == datetime.datetime(2030, 1, 2, 3, 4).timestamp()


def test_parse_start_time_iso_with_seconds():
    epoch = controller.parse_start_time("2030-01-02T03:04:05")
    assert epoch == datetime.datetime(2030, 1, 2, 3, 4, 5).timestamp()


def test_parse_start_time_rejects_garbage():
    with pytest.raises(ValueError):
        controller.parse_start_time("not a time")


def test_parse_start_time_rejects_past():
    with pytest.raises(ValueError):
        controller.parse_start_time(time.time() - 60)


def test_parse_start_time_rejects_none():
    with pytest.raises(ValueError):
        controller.parse_start_time(None)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True])
def test_parse_start_time_rejects_non_finite_numbers(bad):
    with pytest.raises(ValueError):
        controller.parse_start_time(bad)


@pytest.mark.parametrize("bad", ["nan", "inf", "NaN"])
def test_parse_start_time_rejects_non_finite_strings(bad):
    with pytest.raises(ValueError):
        controller.parse_start_time(bad)


@pytest.fixture
def two_hour_profile(monkeypatch):
    monkeypatch.setattr(
        controller,
        "find_profile",
        lambda name: {"name": name, "data": [[0, 20], [3600, 500], [7200, 500]]},
    )


@pytest.mark.parametrize(
    "bad",
    [-1, 121, float("nan"), float("inf"), "30", True, [5], {"a": 1}],
)
def test_api_schedule_rejects_bad_startat(scheduler, two_hour_profile, bad):
    resp = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": time.time() + 3600, "startat": bad}
    )
    assert resp["success"] is False
    assert "startat" in resp["error"]
    assert scheduler.list() == []


@pytest.mark.parametrize("good", [0, 30, 30.5, 120, None])
def test_api_schedule_accepts_startat_within_the_profile(scheduler, two_hour_profile, good):
    resp = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": time.time() + 3600, "startat": good}
    )
    assert resp["success"] is True
    assert scheduler.list()[0]["startat"] == (good or 0)


def test_api_schedule_startat_still_needs_to_be_numeric_when_duration_is_unknown(
    scheduler, monkeypatch
):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule(
        {"profile": "x", "start_time": time.time() + 3600, "startat": float("nan")}
    )
    assert resp["success"] is False
    resp = controller.api_schedule(
        {"profile": "x", "start_time": time.time() + 3600, "startat": 10}
    )
    assert resp["success"] is True


def test_api_schedule(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    future = time.time() + 3600
    resp = controller.api_schedule({"profile": "cone-05-long-bisque", "start_time": future})
    assert resp["success"] is True
    assert resp["profile"] == "cone-05-long-bisque"
    runs = scheduler.list()
    assert len(runs) == 1
    assert runs[0]["id"] == resp["id"]
    assert runs[0]["start_time"] == future


def test_api_schedule_iso_string(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": "2030-01-02T03:04"}
    )
    assert resp["success"] is True
    assert resp["start_time"] == controller.parse_start_time("2030-01-02T03:04")


def test_api_schedule_missing_profile(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: None)
    resp = controller.api_schedule({"profile": "nope", "start_time": time.time() + 3600})
    assert resp["success"] is False
    assert "not found" in resp["error"]


def test_api_schedule_rejects_past_time(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": time.time() - 60}
    )
    assert resp["success"] is False
    assert "future" in resp["error"]
    assert scheduler.list() == []


def test_api_cancel_schedule(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": time.time() + 3600}
    )
    cancelled = controller.api_cancel_schedule({"id": resp["id"]})
    assert cancelled["success"] is True
    assert scheduler.list() == []


def test_api_cancel_schedule_missing(scheduler):
    resp = controller.api_cancel_schedule({"id": "nope"})
    assert resp["success"] is False


def test_api_list_schedules(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    controller.api_schedule({"profile": "cone-05-long-bisque", "start_time": time.time() + 3600})
    resp = controller.api_list_schedules()
    assert resp["success"] is True
    assert len(resp["schedules"]) == 1


def test_schedule_tick_rearms_after_an_exception(monkeypatch, scheduler):
    """one exception in fire_due must not stop every later schedule"""
    rearmed = []
    monkeypatch.setattr(
        controller.gevent, "spawn_later", lambda delay, fn: rearmed.append((delay, fn))
    )

    def boom():
        raise RuntimeError("fire_due exploded")

    monkeypatch.setattr(scheduler, "fire_due", boom)
    controller.schedule_tick()
    assert rearmed == [(config.schedule_poll_interval, controller.schedule_tick)]


def test_schedule_tick_fires_due_runs_and_rearms(monkeypatch, scheduler):
    rearmed = []
    monkeypatch.setattr(
        controller.gevent, "spawn_later", lambda delay, fn: rearmed.append((delay, fn))
    )
    fired = []
    monkeypatch.setattr(scheduler, "fire_due", lambda: fired.append(True))
    controller.schedule_tick()
    assert fired == [True]
    assert len(rearmed) == 1


def test_fire_scheduled_run_idle(monkeypatch):
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append((profile.name, startat, allow_seek))

    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    entry = {"id": "abc", "profile": "cone-05-long-bisque", "startat": 0}
    assert controller.fire_scheduled_run(entry) is True
    # scheduled runs never seek, even when the kiln is hot from a
    # previous run. they always start from the beginning.
    assert calls == [("cone-05-long-bisque", 0, False)]


def test_fire_scheduled_run_busy_oven(monkeypatch):
    monkeypatch.setattr(controller.oven, "state", "RUNNING")
    entry = {"id": "abc", "profile": "cone-05-long-bisque", "startat": 0}
    assert controller.fire_scheduled_run(entry) is False


def test_fire_scheduled_run_missing_profile(monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: None)
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    entry = {"id": "abc", "profile": "nope", "startat": 0}
    assert controller.fire_scheduled_run(entry) is False


def test_fire_scheduled_run_with_startat(monkeypatch):
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append((profile.name, startat, allow_seek))

    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    entry = {"id": "abc", "profile": "cone-05-long-bisque", "startat": 60}
    assert controller.fire_scheduled_run(entry) is True
    assert calls == [("cone-05-long-bisque", 60, False)]


def test_api_schedule_chain_after_run(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": time.time() + 3600, "chain_after": "run:3"}
    )
    assert resp["success"] is True
    assert scheduler.list()[0]["chain_after"] == "run:3"


def test_api_schedule_chain_after_schedule(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    anchor = controller.api_schedule(
        {"profile": "cone-05-long-bisque", "start_time": time.time() + 3600}
    )
    resp = controller.api_schedule(
        {
            "profile": "cone-05-long-bisque",
            "start_time": time.time() + 7200,
            "chain_after": "sched:" + anchor["id"],
        }
    )
    assert resp["success"] is True
    assert scheduler.list()[1]["chain_after"] == "sched:" + anchor["id"]


def test_api_schedule_chain_after_missing_schedule_rejected(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule(
        {
            "profile": "cone-05-long-bisque",
            "start_time": time.time() + 3600,
            "chain_after": "sched:nope",
        }
    )
    assert resp["success"] is False
    assert "not found" in resp["error"]
    assert scheduler.list() == []


def test_api_schedule_chain_after_garbage_rejected(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    for bad in ("run:xyz", "banana"):
        resp = controller.api_schedule(
            {"profile": "cone-05-long-bisque", "start_time": time.time() + 3600, "chain_after": bad}
        )
        assert resp["success"] is False
        assert scheduler.list() == []


def test_fire_scheduled_run_chained_waits_for_actual_end(monkeypatch):
    # a chained firing must wait for the firing it follows to really end
    # (catch-up can stretch a run past its nominal duration), so it stays
    # quiet while the oven is busy even after its estimated start_time.
    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    monkeypatch.setattr(controller.oven, "ended_run_sequence", 2)
    monkeypatch.setattr(controller.oven, "idle_since", time.time() - 5)
    entry = {"id": "abc", "profile": "cone-05-long-bisque", "startat": 0, "chain_after": "run:5"}

    # anchor run (sequence 5) has not ended yet
    assert controller.fire_scheduled_run(entry) is False

    # anchor ended, but the oven is still running something else
    monkeypatch.setattr(controller.oven, "ended_run_sequence", 5)
    monkeypatch.setattr(controller.oven, "end_reasons", {5: "completed"})
    monkeypatch.setattr(controller.oven, "state", "RUNNING")
    assert controller.fire_scheduled_run(entry) is False

    # oven idle but still inside the chain buffer
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "idle_since", time.time())
    assert controller.fire_scheduled_run(entry) is False

    # anchor ended, oven idle, buffer elapsed -> fires
    monkeypatch.setattr(controller.oven, "idle_since", time.time() - 120)
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append((profile.name, startat, allow_seek))

    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    assert controller.fire_scheduled_run(entry) is True
    assert calls == [("cone-05-long-bisque", 0, False)]


def test_fire_scheduled_run_chained_after_schedule(monkeypatch, scheduler):
    # chained after a scheduled run: waits until that schedule has fired.
    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "idle_since", time.time() - 120)
    monkeypatch.setattr(controller.oven, "ended_run_sequence", 1)
    monkeypatch.setattr(controller.oven, "end_reasons", {1: "completed"})
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    anchor = scheduler.add("cone-05-long-bisque", time.time() + 3600)
    entry = {
        "id": "abc",
        "profile": "cone-05-long-bisque",
        "startat": 0,
        "chain_after": "sched:" + anchor["id"],
    }

    # anchor has not fired yet
    assert controller.fire_scheduled_run(entry) is False

    scheduler.mark_fired(anchor)
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append((profile.name, startat, allow_seek))

    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    assert controller.fire_scheduled_run(entry) is True
    assert calls == [("cone-05-long-bisque", 0, False)]


def test_chained_firing_waits_for_real_end_end_to_end(monkeypatch, tmp_path):
    # full chain through the real scheduler + a real oven: a firing chained
    # after the one in progress waits until that firing actually ends (a
    # catch-up extension just means it ends later than its nominal time),
    # then starts after the chain buffer.
    import json as _json
    import lib.scheduler as schedmod
    from lib.oven import Oven, Profile

    monkeypatch.setattr(config, "automatic_restarts", False)
    sched = schedmod.Scheduler(state_file=str(tmp_path / "schedules.json"))
    sched.fire_callback = controller.fire_scheduled_run
    monkeypatch.setattr(controller, "scheduler", sched)
    real = Oven()
    monkeypatch.setattr(controller, "oven", real)
    monkeypatch.setattr(
        controller,
        "find_profile",
        lambda name: {"name": name, "data": [[0, 200], [600, 200]], "temp_units": "c"},
    )
    monkeypatch.setattr(config, "schedule_chain_buffer", 60)

    # a firing is in progress
    real.run_profile(
        Profile(_json.dumps({"name": "p", "data": [[0, 200], [600, 200]]})),
        startat=0,
        allow_seek=False,
    )
    assert real.run_sequence == 1

    # chain a firing after the current one; start_time is just an estimate
    resp = controller.api_schedule(
        {"profile": "p", "start_time": time.time() + 600, "chain_after": "run:1"}
    )
    assert resp["success"] is True

    # while the anchor runs, the chained firing waits and is never skipped
    sched.fire_due()
    assert sched.list()[0]["fired"] is False
    assert sched.list()[0]["status"] == "waiting"

    # the anchor actually ends (completion or catch-up stretch both land here)
    real.abort_run(reason="completed")
    assert real.ended_run_sequence == 1

    # still inside the chain buffer: not fired yet
    sched.fire_due()
    assert sched.list()[0]["fired"] is False

    # buffer elapsed: the chained firing fires
    monkeypatch.setattr(real, "idle_since", time.time() - 120)
    sched.fire_due()
    runs = sched.list()
    assert runs[0]["fired"] is True
    assert runs[0]["status"] == "fired"


@pytest.mark.parametrize(
    "reason", ["stopped", "too many thermocouple errors", "temperature too high", None]
)
def test_chained_firing_is_skipped_when_the_anchor_run_did_not_complete(
    monkeypatch, scheduler, reason
):
    # a failed or stopped firing must not be followed by an unattended one
    alerts = []
    scheduler.alert_emit = lambda alert_id, context=None: alerts.append((alert_id, context))
    scheduler.fire_callback = controller.fire_scheduled_run
    started = []
    monkeypatch.setattr(controller, "start_run", lambda *a, **k: started.append(a) or True)
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "idle_since", time.time() - 120)
    monkeypatch.setattr(controller.oven, "ended_run_sequence", 5)
    monkeypatch.setattr(controller.oven, "end_reasons", {} if reason is None else {5: reason})
    entry = scheduler.add("cone-05-long-bisque", time.time() + 600, chain_after="run:5")

    scheduler.fire_due()

    assert started == []
    run = scheduler.list()[0]
    assert run["id"] == entry["id"]
    assert run["fired"] is True
    assert run["status"] == "skipped"
    assert [a[0] for a in alerts] == ["scheduled_run_missed"]
    assert "run 5" in alerts[0][1]["reason"]


def test_chained_firing_is_skipped_when_the_anchor_schedule_was_skipped(monkeypatch, scheduler):
    scheduler.fire_callback = controller.fire_scheduled_run
    started = []
    monkeypatch.setattr(controller, "start_run", lambda *a, **k: started.append(a) or True)
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "idle_since", time.time() - 120)
    anchor = scheduler.add("cone-05-long-bisque", time.time() + 3600)
    scheduler.mark_fired(anchor, status="skipped")
    scheduler.add("cone-05-long-bisque", time.time() + 7200, chain_after="sched:" + anchor["id"])

    scheduler.fire_due()

    assert started == []
    assert scheduler.list()[1]["status"] == "skipped"


def test_chained_firing_after_a_schedule_is_skipped_when_its_run_aborted(monkeypatch, scheduler):
    scheduler.fire_callback = controller.fire_scheduled_run
    started = []
    monkeypatch.setattr(controller, "start_run", lambda *a, **k: started.append(a) or True)
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "idle_since", time.time() - 120)
    monkeypatch.setattr(controller.oven, "ended_run_sequence", 1)
    monkeypatch.setattr(controller.oven, "end_reasons", {1: "heat rate too low"})
    anchor = scheduler.add("cone-05-long-bisque", time.time() - 3600)
    scheduler.mark_fired(anchor)
    scheduler.add("cone-05-long-bisque", time.time() + 7200, chain_after="sched:" + anchor["id"])

    scheduler.fire_due()

    assert started == []
    assert scheduler.list()[1]["status"] == "skipped"


def test_chained_firing_waits_while_the_anchor_schedule_run_is_still_going(monkeypatch, scheduler):
    scheduler.fire_callback = controller.fire_scheduled_run
    monkeypatch.setattr(controller, "start_run", lambda *a, **k: True)
    monkeypatch.setattr(controller.oven, "state", "RUNNING")
    monkeypatch.setattr(controller.oven, "end_reasons", {})
    anchor = scheduler.add("cone-05-long-bisque", time.time() - 3600)
    scheduler.mark_fired(anchor)
    scheduler.add("cone-05-long-bisque", time.time() + 7200, chain_after="sched:" + anchor["id"])

    scheduler.fire_due()

    assert scheduler.list()[1]["fired"] is False
    assert scheduler.list()[1]["status"] == "waiting"


def test_chained_firing_is_skipped_after_a_real_abort_end_to_end(monkeypatch, tmp_path):
    import json as _json
    import lib.scheduler as schedmod
    from lib.oven import Oven, Profile

    monkeypatch.setattr(config, "automatic_restarts", False)
    sched = schedmod.Scheduler(state_file=str(tmp_path / "schedules.json"))
    sched.fire_callback = controller.fire_scheduled_run
    monkeypatch.setattr(controller, "scheduler", sched)
    real = Oven()
    monkeypatch.setattr(controller, "oven", real)
    monkeypatch.setattr(
        controller,
        "find_profile",
        lambda name: {"name": name, "data": [[0, 200], [600, 200]], "temp_units": "c"},
    )
    monkeypatch.setattr(config, "schedule_chain_buffer", 0)
    real.run_profile(
        Profile(_json.dumps({"name": "p", "data": [[0, 200], [600, 200]]})),
        startat=0,
        allow_seek=False,
    )
    sched.add("p", time.time() + 600, chain_after="run:1")

    real.abort_run(reason="too many thermocouple errors")
    monkeypatch.setattr(real, "idle_since", time.time() - 120)
    sched.fire_due()

    assert real.state == "IDLE"
    assert sched.list()[0]["status"] == "skipped"


def test_start_run_converts_legacy_fahrenheit_profile(monkeypatch):
    # legacy profiles predate temp_units and are stored in fahrenheit.
    # start_run must convert them to celsius before running, otherwise a
    # scheduled run targets 212f for a profile that says 100f.
    started = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        started.append(profile.get_target_temperature(0))

    monkeypatch.setattr(
        controller,
        "find_profile",
        lambda name: {
            "name": "test-200-250",
            "data": [[0, 100], [480, 200], [2000, 200], [2300, 250], [3600, 250]],
        },
    )
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)

    assert controller.start_run("test-200-250") is True
    assert started[0] == pytest.approx((100 - 32) * 5 / 9)  # 100f, not 100c


def _run_started_targets(monkeypatch, profile):
    started = []
    monkeypatch.setattr(controller, "find_profile", lambda name: profile)
    monkeypatch.setattr(
        controller.oven,
        "run_profile",
        lambda p, startat=0, allow_seek=True: started.append(p.get_target_temperature(3600)),
    )
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    return started


def test_start_run_treats_capital_c_tag_as_celsius(monkeypatch):
    # "C" used to fail the != "c" test and run a 1000 C profile at 538 C
    started = _run_started_targets(
        monkeypatch, {"name": "p", "temp_units": "C", "data": [[0, 20], [3600, 1000]]}
    )
    assert controller.start_run("p") is True
    assert started[0] == pytest.approx(1000)


def test_start_run_treats_capital_f_tag_as_fahrenheit(monkeypatch):
    started = _run_started_targets(
        monkeypatch, {"name": "p", "temp_units": "F", "data": [[0, 70], [3600, 1832]]}
    )
    assert controller.start_run("p") is True
    assert started[0] == pytest.approx(1000)


def test_start_run_refuses_unknown_temp_units(monkeypatch):
    started = _run_started_targets(
        monkeypatch, {"name": "p", "temp_units": "kelvin", "data": [[0, 20], [3600, 1000]]}
    )
    assert controller.start_run("p") is False
    assert started == []


def test_start_run_keeps_celsius_profile_untouched(monkeypatch):
    started = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        started.append(profile.get_target_temperature(0))

    monkeypatch.setattr(
        controller,
        "find_profile",
        lambda name: {
            "name": "cone-05-long-bisque",
            "temp_units": "c",
            "data": [[0, 100], [3600, 100]],
        },
    )
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)

    assert controller.start_run("cone-05-long-bisque") is True
    assert started[0] == 100


########################################################################
# community profiles (kiln-profiles repo)
########################################################################


class FakeResp:
    """minimal requests.Response stand-in for monkeypatched requests."""

    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http %s" % self.status_code)


def _reset_remote_cache(monkeypatch):
    monkeypatch.setattr(controller, "_remote_cache", {"at": 0.0, "data": None})


def _fake_index():
    """fake schedules.json index: a json array of profiles with
    category/tags/description like the real community repo."""
    return [
        {
            "type": "profile",
            "name": "slumped-plate",
            "category": "glass",
            "tags": ["slumping", "glass"],
            "units": "F",
            "description": "slump a plate",
            "data": [[0, 65], [3600, 1200]],
        },
        {
            "type": "profile",
            "name": "cone-05-long-bisque",
            "category": "pottery",
            "tags": ["bisque", "cone05", "pottery"],
            "units": "F",
            "description": "a long bisque firing",
            "data": [[0, 65], [46800, 1708]],
        },
    ]


def _fake_index_get():
    def fake_get(url, params=None, headers=None, timeout=None):
        assert url == "https://jbruce12000.github.io/kiln-profiles/schedules.json", url
        return FakeResp(_fake_index())

    return fake_get


def post_json(path, body_dict):
    """drive the bottle app directly with a WSGI environ, the way a real
    browser POST would arrive."""
    body = json.dumps(body_dict).encode()
    env = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": path,
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.input": io.BytesIO(body),
        "wsgi.errors": io.StringIO(),
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
    }
    out = {}

    def start_response(status, headers, exc_info=None):
        out["status"] = status
        out["headers"] = dict(headers)

    resp = b"".join(controller.app(env, start_response))
    return out, resp


def test_list_remote_profiles_parses_categories_and_files(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.requests, "get", _fake_index_get())
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    data = controller.list_remote_profiles(force=True)
    assert data["success"] is True
    assert data["categories"] == ["glass", "pottery"]
    assert data["tags"] == ["slumping", "glass", "bisque", "cone05", "pottery"]
    assert data["upload_enabled"] is True  # sharing needs no controller token anymore
    assert sorted(p["name"] for p in data["profiles"]) == ["cone-05-long-bisque", "slumped-plate"]
    pottery = next(p for p in data["profiles"] if p["name"] == "cone-05-long-bisque")
    assert pottery["category"] == "pottery"
    assert pottery["path"] == "pottery/cone-05-long-bisque.json"
    assert pottery["tags"] == ["bisque", "cone05", "pottery"]
    assert pottery["description"] == "a long bisque firing"
    assert pottery["units"] == "F"
    assert pottery["installed"] is False


def test_list_remote_profiles_reports_installed_and_upload_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.requests, "get", _fake_index_get())
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "cone-05-long-bisque.json").write_text("{}")
    _reset_remote_cache(monkeypatch)

    data = controller.list_remote_profiles(force=True)
    assert data["upload_enabled"] is True
    pottery = next(p for p in data["profiles"] if p["name"] == "cone-05-long-bisque")
    assert pottery["installed"] is True
    glass = next(p for p in data["profiles"] if p["name"] == "slumped-plate")
    assert glass["installed"] is False


def test_list_remote_profiles_served_from_cache(monkeypatch):
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(url)
        return FakeResp(_fake_index())

    monkeypatch.setattr(controller.requests, "get", fake_get)
    _reset_remote_cache(monkeypatch)

    controller.list_remote_profiles(force=True)
    controller.list_remote_profiles()  # served from the cache, no new calls
    assert len(calls) == 1  # one fetch of the index, then cached


def test_list_remote_profiles_bad_index_url(monkeypatch):
    monkeypatch.setattr(config, "kiln_profiles_index_url", "")
    _reset_remote_cache(monkeypatch)
    data = controller.list_remote_profiles(force=True)
    assert data["success"] is False
    assert "kiln_profiles_index_url" in data["error"]


def test_delete_profile_invalidates_remote_installed_state(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.requests, "get", _fake_index_get())
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    (tmp_path / "cone-05-long-bisque.json").write_text("{}")

    data = controller.list_remote_profiles(force=True)
    assert (
        next(p for p in data["profiles"] if p["name"] == "cone-05-long-bisque")["installed"] is True
    )
    assert controller._remote_cache["data"] is not None

    # deleting the local profile must drop the stale installed state
    controller.delete_profile({"name": "cone-05-long-bisque"})
    assert controller._remote_cache["data"] is None

    data = controller.list_remote_profiles(force=True)
    assert (
        next(p for p in data["profiles"] if p["name"] == "cone-05-long-bisque")["installed"]
        is False
    )


def test_save_profile_invalidates_remote_installed_state(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.requests, "get", _fake_index_get())
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    data = controller.list_remote_profiles(force=True)
    assert next(p for p in data["profiles"] if p["name"] == "slumped-plate")["installed"] is False

    controller.save_profile(
        {"name": "slumped-plate", "data": [[0, 20], [60, 20]], "temp_units": "c"}
    )
    assert controller._remote_cache["data"] is None

    data = controller.list_remote_profiles(force=True)
    assert next(p for p in data["profiles"] if p["name"] == "slumped-plate")["installed"] is True


def test_import_profile_converts_legacy_fahrenheit(monkeypatch, tmp_path):
    # repo profiles are stored untagged in fahrenheit (legacy format);
    # importing must convert them to celsius like the run path does
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    profile = {
        "name": "cone-05-long-bisque",
        "type": "profile",
        "data": [[0, 65], [46800, 1708]],
        "tags": ["bisque"],
        "description": "a cone 05 bisque firing",
    }
    filepath = controller.import_profile(profile)
    saved = json.loads(open(filepath).read())
    assert saved["temp_units"] == "c"
    assert saved["data"][0][1] == pytest.approx((65 - 32) * 5 / 9)
    assert saved["data"][1][1] == pytest.approx((1708 - 32) * 5 / 9)
    assert saved["description"] == "a cone 05 bisque firing"
    assert saved["tags"] == ["bisque"]


def test_import_profile_keeps_tagged_celsius(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    profile = {"name": "glass-fuse", "temp_units": "c", "data": [[0, 20], [60, 20]]}
    filepath = controller.import_profile(profile)
    saved = json.loads(open(filepath).read())
    assert saved["temp_units"] == "c"
    assert saved["data"] == [[0, 20], [60, 20]]


def test_import_profile_treats_capital_c_tag_as_celsius(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    profile = {"name": "glass-fuse", "temp_units": "C", "data": [[0, 20], [60, 1000]]}
    saved = json.loads(open(controller.import_profile(profile)).read())
    assert saved["temp_units"] == "c"
    assert saved["data"] == [[0, 20], [60, 1000]]


def test_import_profile_rejects_unknown_temp_units(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    with pytest.raises(ValueError):
        controller.import_profile({"name": "odd", "temp_units": "kelvin", "data": [[0, 20]]})
    assert list(tmp_path.iterdir()) == []


def test_import_profile_rejects_bad_name(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    with pytest.raises(ValueError):
        controller.import_profile({"name": "../evil", "data": [[0, 20]]})
    assert list(tmp_path.iterdir()) == []


def test_import_profile_rejects_missing_data(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    with pytest.raises(ValueError):
        controller.import_profile({"name": "cone-05-long-bisque"})


def test_api_profiles_remote_import(monkeypatch, tmp_path):
    profile = {
        "name": "cone-05-long-bisque",
        "type": "profile",
        "data": [[0, 65], [46800, 1708]],
        "description": "bisque firing",
    }
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp(profile))
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    out, resp = post_json(
        "/api/profiles/remote/import", {"path": "pottery/cone-05-long-bisque.json"}
    )
    assert out["status"] == "200 OK", (out["status"], resp)
    assert json.loads(resp) == {"success": True, "name": "cone-05-long-bisque"}
    saved = json.loads((tmp_path / "cone-05-long-bisque.json").read_text())
    assert saved["temp_units"] == "c"
    assert saved["data"][0][1] == pytest.approx((65 - 32) * 5 / 9)


def test_api_profiles_remote_import_rejects_bad_path(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    out, resp = post_json("/api/profiles/remote/import", {"path": "../../etc/passwd.json"})
    assert out["status"] == "400 Bad Request"
    assert json.loads(resp)["success"] is False


def test_api_profiles_remote_upload_disabled_without_token(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "pottery", "profile": {"name": "x", "data": [[0, 20]]}},
    )
    assert out["status"] == "400 Bad Request"
    assert "disabled" in json.loads(resp)["error"]


def _fake_share_flow(fork_missing=True):
    """fake the fork-and-PR endpoints used by the share endpoint."""
    calls = []
    prs = []
    contents = []
    fork_checked = [0]

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(url)
        if url == "https://api.github.com/user":
            return FakeResp({"login": "sharer"})
        if url == "https://api.github.com/repos/sharer/kiln-profiles":
            fork_checked[0] += 1
            if fork_missing and fork_checked[0] == 1:
                return FakeResp({"message": "not found"}, status_code=404)
            return FakeResp({"full_name": "sharer/kiln-profiles"})
        if url.endswith("/repos/sharer/kiln-profiles/git/ref/heads/main"):
            return FakeResp({"object": {"sha": "base-sha-123"}})
        raise AssertionError("unexpected get url: %s" % url)

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        if url == "https://api.github.com/repos/jbruce12000/kiln-profiles/forks":
            return FakeResp({"full_name": "sharer/kiln-profiles"}, status_code=202)
        if url == "https://api.github.com/repos/sharer/kiln-profiles/merge-upstream":
            return FakeResp({})
        if url == "https://api.github.com/repos/sharer/kiln-profiles/git/refs":
            assert json["ref"] == "refs/heads/kiln-share-my-bisque"
            assert json["sha"] == "base-sha-123"
            return FakeResp({"ref": json["ref"]}, status_code=201)
        if url == "https://api.github.com/repos/jbruce12000/kiln-profiles/pulls":
            prs.append(json)
            return FakeResp(
                {"html_url": "https://github.com/jbruce12000/kiln-profiles/pull/12", "number": 12}
            )
        raise AssertionError("unexpected post url: %s" % url)

    def fake_put(url, json=None, headers=None, timeout=None):
        calls.append(url)
        if (
            url
            == "https://api.github.com/repos/sharer/kiln-profiles/contents/pottery/my-bisque.json"
        ):
            contents.append(json)
            return FakeResp({"content": {}}, status_code=201)
        raise AssertionError("unexpected put url: %s" % url)

    return fake_get, fake_post, fake_put, calls, prs, contents


def test_api_profiles_remote_upload_opens_pull_request(monkeypatch, tmp_path):
    fake_get, fake_post, fake_put, calls, prs, contents = _fake_share_flow()
    monkeypatch.setattr(controller.requests, "get", fake_get)
    monkeypatch.setattr(controller.requests, "post", fake_post)
    monkeypatch.setattr(controller.requests, "put", fake_put)
    monkeypatch.setattr(controller.time, "sleep", lambda s: None)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    out, resp = post_json(
        "/api/profiles/remote/upload",
        {
            "category": "pottery",
            "github_token": "user-token",
            "profile": {
                "name": "my-bisque",
                "data": [[0, 65], [3600, 1708]],
                "description": "shared schedule",
            },
        },
    )
    assert out["status"] == "200 OK", (out["status"], resp)
    body = json.loads(resp)
    assert body["success"] is True
    assert body["pr_url"] == "https://github.com/jbruce12000/kiln-profiles/pull/12"
    assert body["pr_number"] == 12

    # the file is committed to the sharer's fork on a feature branch
    assert len(contents) == 1
    assert contents[0]["branch"] == "kiln-share-my-bisque"
    uploaded = json.loads(base64.b64decode(contents[0]["content"]).decode("utf-8"))
    assert uploaded["name"] == "my-bisque"
    assert uploaded["temp_units"] == "c"
    assert uploaded["description"] == "shared schedule"
    assert uploaded["data"][0][1] == pytest.approx((65 - 32) * 5 / 9)

    # the pull request targets the shared repo with head = sharer's fork
    assert len(prs) == 1
    assert prs[0]["base"] == "main"
    assert prs[0]["head"] == "sharer:kiln-share-my-bisque"
    assert prs[0]["title"] == "Add schedule my-bisque (pottery)"

    # the profile was also saved locally in celsius
    saved = json.loads((tmp_path / "my-bisque.json").read_text())
    assert saved["temp_units"] == "c"


def test_api_profiles_remote_upload_reuses_existing_fork(monkeypatch, tmp_path):
    fake_get, fake_post, fake_put, calls, prs, contents = _fake_share_flow(fork_missing=False)
    monkeypatch.setattr(controller.requests, "get", fake_get)
    monkeypatch.setattr(controller.requests, "post", fake_post)
    monkeypatch.setattr(controller.requests, "put", fake_put)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    out, resp = post_json(
        "/api/profiles/remote/upload",
        {
            "category": "pottery",
            "github_token": "user-token",
            "profile": {"name": "my-bisque", "data": [[0, 65], [3600, 1708]]},
        },
    )
    assert out["status"] == "200 OK", (out["status"], resp)
    assert json.loads(resp)["pr_number"] == 12
    # the fork already existed, so no "create fork" call was made
    assert not any(url.endswith("/forks") for url in calls)
    assert any(url.endswith("/merge-upstream") for url in calls)


########################################################################
# /api routes (handle_api / handle_stats)
########################################################################


def api_call(payload, monkeypatch):
    monkeypatch.setattr(bottle, "request", types.SimpleNamespace(json=payload))
    return controller.handle_api()


def test_handle_stats(monkeypatch):
    resp = controller.handle_stats()
    assert json.loads(resp)["ispoint"] == 0


def test_handle_api_run_success(monkeypatch):
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append(profile.name)

    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)

    resp = api_call({"cmd": "run", "profile": "cone-05"}, monkeypatch)
    assert resp == {"success": True}
    assert calls == ["cone-05"]


@pytest.fixture
def real_oven(monkeypatch):
    """a real (unthreaded) Oven in place of the stub, so the state
    guard in run_profile is exercised rather than faked"""
    monkeypatch.setattr(config, "automatic_restarts", False)
    real = oven.Oven()
    sensor = types.SimpleNamespace(temperature=lambda: 20, status=None)
    real.board = types.SimpleNamespace(temp_sensor=sensor)
    monkeypatch.setattr(controller, "oven", real)
    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [60, 200]]}
    )
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    emitted = []
    monkeypatch.setattr(
        controller.alert_manager, "emit", lambda alert_id, context=None: emitted.append(alert_id)
    )
    real.emitted = emitted
    return real


@pytest.mark.parametrize("state", ["RUNNING", "PAUSED", "TUNING"])
def test_handle_api_run_rejected_unless_idle(real_oven, state, monkeypatch, caplog):
    real_oven.state = state
    seq = real_oven.run_sequence
    with caplog.at_level("WARNING"):
        resp = api_call({"cmd": "run", "profile": "cone-05"}, monkeypatch)
    assert resp == {"success": False, "error": "cannot run, oven state is %s" % state}
    assert real_oven.state == state
    assert real_oven.run_sequence == seq
    assert real_oven.emitted == []  # no run_started alert for a run that did not start
    assert "cannot run, oven state is %s" % state in caplog.text


def test_handle_api_run_allowed_when_idle(real_oven, monkeypatch):
    resp = api_call({"cmd": "run", "profile": "cone-05"}, monkeypatch)
    assert resp == {"success": True}
    assert real_oven.state == "RUNNING"
    assert real_oven.emitted == ["run_started"]


def test_handle_api_run_allowed_again_after_stop(real_oven, monkeypatch):
    assert api_call({"cmd": "run", "profile": "cone-05"}, monkeypatch) == {"success": True}
    assert api_call({"cmd": "stop"}, monkeypatch) == {"success": True}
    assert api_call({"cmd": "run", "profile": "cone-05"}, monkeypatch) == {"success": True}
    assert real_oven.state == "RUNNING"


def test_handle_api_run_missing_profile(monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: None)
    resp = api_call({"cmd": "run", "profile": "nope"}, monkeypatch)
    assert resp == {"success": False, "error": "profile nope not found"}


def test_handle_api_schedule_route(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = api_call(
        {"cmd": "schedule", "profile": "cone-05", "start_time": time.time() + 3600}, monkeypatch
    )
    assert resp["success"] is True
    assert len(scheduler.list()) == 1


def test_handle_api_cancel_schedule_route(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    sched = controller.api_schedule({"profile": "cone-05", "start_time": time.time() + 3600})
    resp = api_call({"cmd": "cancel_schedule", "id": sched["id"]}, monkeypatch)
    assert resp["success"] is True
    assert scheduler.list() == []


def test_handle_api_list_schedules(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    controller.api_schedule({"profile": "cone-05", "start_time": time.time() + 3600})
    resp = api_call({"cmd": "list_schedules"}, monkeypatch)
    assert resp["success"] is True
    assert len(resp["schedules"]) == 1


def test_handle_api_pause(monkeypatch):
    monkeypatch.setattr(controller.oven, "state", "RUNNING")
    resp = api_call({"cmd": "pause"}, monkeypatch)
    assert resp == {"success": True}
    assert controller.oven.state == "PAUSED"


def test_handle_api_resume(monkeypatch):
    monkeypatch.setattr(controller.oven, "state", "PAUSED")
    resp = api_call({"cmd": "resume"}, monkeypatch)
    assert resp == {"success": True}
    assert controller.oven.state == "RUNNING"


def test_handle_api_pause_rejected_when_not_running(monkeypatch):
    # pausing while idle used to crash the oven control thread
    for state in ("IDLE", "TUNING"):
        monkeypatch.setattr(controller.oven, "state", state)
        resp = api_call({"cmd": "pause"}, monkeypatch)
        assert resp["success"] is False
        assert controller.oven.state == state


def test_handle_api_resume_rejected_when_not_paused(monkeypatch):
    for state in ("IDLE", "RUNNING"):
        monkeypatch.setattr(controller.oven, "state", state)
        resp = api_call({"cmd": "resume"}, monkeypatch)
        assert resp["success"] is False
        assert controller.oven.state == state


def tune_call(payload, monkeypatch):
    monkeypatch.setattr(bottle, "request", types.SimpleNamespace(json=payload))
    return controller.handle_tune()


@pytest.mark.parametrize(
    "handler",
    ["handle_control", "handle_storage", "handle_config", "handle_status", "_ensure_fork"],
)
def test_greenlet_handlers_yield_not_block(handler):
    """gevent is not monkey-patched here, so time.sleep() inside a request
    or websocket greenlet freezes the whole server; these must yield via
    gevent.sleep instead"""
    source = inspect.getsource(getattr(controller, handler))
    assert "time.sleep(" not in source
    assert "gevent.sleep(" in source


def test_handle_tune_start_rejected_while_tuning(monkeypatch):
    monkeypatch.setattr(controller, "tuner", types.SimpleNamespace(state="HEATING"))
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    resp = tune_call({"cmd": "start", "target_temp": 200}, monkeypatch)
    assert resp["success"] is False
    assert resp["error"] == "tuner is already running"


def test_handle_tune_start_allowed_after_done(monkeypatch):
    """DONE is a terminal state; starting another run must be allowed
    (the old gate required IDLE and locked the tuner up after one use)"""
    started = []
    done = threading.Event()

    class StubTuner:
        state = "DONE"

        def start(self, *args, **kwargs):
            started.append(args)
            done.set()

    monkeypatch.setattr(controller, "tuner", StubTuner())
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "_current_temp", lambda: 20.0, raising=False)
    resp = tune_call({"cmd": "start", "target_temp": 200}, monkeypatch)
    assert resp["success"] is True
    assert done.wait(2)
    # 200 display degF converted to internal celsius
    assert started == [(pytest.approx((5 / 9) * (200 - 32)), "critically_damped", 8)]


@pytest.fixture
def tune_start(monkeypatch):
    """call /api/tune start against an idle oven at 20 C (68 F) and a
    tuner that records whether it was started"""
    started = []

    class StubTuner:
        state = "IDLE"

        def start(self, *args, **kwargs):
            started.append(args)

    monkeypatch.setattr(controller, "tuner", StubTuner())
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "_current_temp", lambda: 20.0, raising=False)

    def call(**body):
        return tune_call({"cmd": "start", **body}, monkeypatch)

    call.started = started
    return call


@pytest.mark.parametrize(
    "target",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "abc",
        True,
        [200],
        50,  # below the current 68 F
        72,  # above the current temperature, but inside the margin
        5000,
        2264,  # emergency_shutoff_temp itself
        2200,  # inside the margin below emergency_shutoff_temp
    ],
)
def test_handle_tune_start_rejects_bad_target(tune_start, target):
    resp = tune_start(target_temp=target)
    assert resp["success"] is False
    assert "target_temp" in resp["error"]
    assert tune_start.started == []


@pytest.mark.parametrize("target", [90, 200, 2000])
def test_handle_tune_start_accepts_sane_target(tune_start, target):
    resp = tune_start(target_temp=target)
    assert resp["success"] is True


def test_handle_tune_start_target_limits_follow_temp_scale(tune_start, monkeypatch):
    """500 is fine in F but is above emergency_shutoff_temp in C"""
    monkeypatch.setattr(config, "temp_scale", "c")
    monkeypatch.setattr(config, "emergency_shutoff_temp", 1240)
    assert tune_start(target_temp=1000)["success"] is True
    resp = tune_start(target_temp=1300)
    assert resp["success"] is False
    assert "target_temp" in resp["error"]
    # 25 C is only 5 C above the current 20 C
    assert tune_start(target_temp=25)["success"] is False


def test_handle_tune_start_rejects_target_when_temperature_unreadable(tune_start, monkeypatch):
    monkeypatch.setattr(controller.oven, "_current_temp", lambda: None, raising=False)
    resp = tune_start(target_temp=200)
    assert resp["success"] is False
    assert "temperature" in resp["error"]
    assert tune_start.started == []


@pytest.mark.parametrize("method", ["bogus", None, 5, ["quarter_decay"], ""])
def test_handle_tune_start_rejects_unknown_method_up_front(tune_start, method):
    """an unknown method used to be found only after a full heat and
    cool cycle"""
    resp = tune_start(target_temp=200, method=method)
    assert resp["success"] is False
    assert "method" in resp["error"]
    assert tune_start.started == []


@pytest.mark.parametrize("divisor", [float("nan"), float("inf"), "x", 1])
def test_handle_tune_start_rejects_bad_tangent_divisor(tune_start, divisor):
    resp = tune_start(target_temp=200, tangent_divisor=divisor)
    assert resp["success"] is False
    assert "tangent_divisor" in resp["error"]
    assert tune_start.started == []


def test_handle_api_stop(monkeypatch):
    abort_called = []

    def fake_abort():
        abort_called.append(True)

    monkeypatch.setattr(controller.oven, "abort_run", fake_abort)
    resp = api_call({"cmd": "stop"}, monkeypatch)
    assert resp == {"success": True}
    assert abort_called == [True]


def test_handle_api_memo(monkeypatch):
    resp = api_call({"cmd": "memo", "memo": "hello there"}, monkeypatch)
    assert resp == {"success": True}


def test_handle_api_stats(monkeypatch):
    resp = api_call({"cmd": "stats"}, monkeypatch)
    assert json.loads(resp)["ispoint"] == 0


########################################################################
# helper coverage: error paths and thin routes
########################################################################


def test_profile_files_missing_directory(monkeypatch):
    monkeypatch.setattr(controller, "profile_path", "/nonexistent/dir/xyz")
    assert controller.profile_files() == []


def test_tar_add_path_missing_file(tmp_path):
    with tarfile.open(fileobj=io.BytesIO(), mode="w") as tar:
        controller._tar_add_path(tar, "config.py", str(tmp_path / "nope.py"))


def test_gather_log_lines_error(monkeypatch):
    def boom(*a, **k):
        raise OSError("no journal here")

    monkeypatch.setattr(controller.subprocess, "check_output", boom)
    assert controller.gather_log_lines() == []


def test_find_profile_listdir_error(monkeypatch):
    monkeypatch.setattr(controller.os, "listdir", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert controller.find_profile("cone-05") is None


def test_start_run_with_startat_does_not_seek(monkeypatch):
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append((startat, allow_seek))

    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)

    assert controller.start_run("cone-05", startat=60) is True
    assert calls == [(60, False)]


def test_handle_api_run_with_startat(monkeypatch):
    calls = []

    def fake_run_profile(profile, startat=0, allow_seek=True):
        calls.append((startat, allow_seek))

    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 200], [3600, 200]]}
    )
    monkeypatch.setattr(controller.oven, "run_profile", fake_run_profile)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)

    resp = api_call({"cmd": "run", "profile": "cone-05", "startat": 30}, monkeypatch)
    assert resp == {"success": True}
    assert calls == [(30, False)]


def test_api_schedule_missing_profile_name(scheduler, monkeypatch):
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name})
    resp = controller.api_schedule({"start_time": time.time() + 3600})
    assert resp == {"success": False, "error": "profile is required"}


def test_api_cancel_schedule_missing_id(monkeypatch):
    resp = controller.api_cancel_schedule({})
    assert resp == {"success": False, "error": "id is required"}


def test_reload_config_module_removes_cached(monkeypatch):
    config.__cached__ = "/nonexistent/config.cpython-312.pyc"

    def fake_reload(mod):
        pass

    def boom(path):
        raise OSError("no such file")

    monkeypatch.setattr(controller.os, "remove", boom)
    monkeypatch.setattr(controller.importlib, "reload", fake_reload)
    controller.reload_config_module()


def test_repo_owner_repo_without_github_url(monkeypatch):
    monkeypatch.setattr(controller.config, "kiln_profiles_repo", "")
    assert controller._repo_owner_repo() is None


def test_send_static():
    resp = controller.send_static("index.html")
    assert resp.headers["Content-Type"].startswith("text/html")


def test_get_websocket_from_request_present(monkeypatch):
    monkeypatch.setattr(
        bottle, "request", types.SimpleNamespace(environ={"wsgi.websocket": "sock"})
    )
    assert controller.get_websocket_from_request() == "sock"


def test_get_websocket_from_request_missing(monkeypatch):
    monkeypatch.setattr(bottle, "request", types.SimpleNamespace(environ={}))
    with pytest.raises(bottle.HTTPResponse):
        controller.get_websocket_from_request()


########################################################################
# websocket handlers
########################################################################


class FakeWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []

    def receive(self):
        if self.messages:
            return self.messages.pop(0)
        raise controller.WebSocketError("closed")

    def send(self, msg):
        self.sent.append(msg)


def test_handle_control_run_and_stop(monkeypatch):
    ws = FakeWebSocket(
        [
            json.dumps(
                {"cmd": "RUN", "profile": {"name": "cone-05", "data": [[0, 200], [3600, 200]]}}
            ),
            json.dumps({"cmd": "STOP"}),
        ]
    )
    runs = []
    stops = []
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    monkeypatch.setattr(controller.oven, "run_profile", lambda profile: runs.append(profile.name))
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    monkeypatch.setattr(controller.oven, "abort_run", lambda: stops.append(True))

    controller.handle_control()

    assert runs == ["cone-05"]
    assert stops == [True]


def test_handle_control_run_rejected_while_running(real_oven, monkeypatch, caplog):
    real_oven.state = "RUNNING"
    seq = real_oven.run_sequence
    recorded = []
    ws = FakeWebSocket(
        [json.dumps({"cmd": "RUN", "profile": {"name": "cone-05", "data": [[0, 200], [60, 200]]}})]
    )
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: recorded.append(profile))

    with caplog.at_level("ERROR"):
        controller.handle_control()

    assert real_oven.state == "RUNNING"
    assert real_oven.run_sequence == seq
    assert recorded == []  # the watcher must not start recording a run that was refused
    assert "cannot run, oven state is RUNNING" in caplog.text


def test_handle_control_run_without_profile_is_ignored(monkeypatch):
    """a RUN with no profile used to raise NameError on an undefined
    variable and kill the websocket silently"""
    ws = FakeWebSocket(
        [
            json.dumps({"cmd": "RUN"}),
            json.dumps({"cmd": "STOP"}),
        ]
    )
    runs = []
    stops = []
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.oven, "run_profile", lambda profile: runs.append(profile.name))
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    monkeypatch.setattr(controller.oven, "abort_run", lambda: stops.append(True))

    controller.handle_control()  # must not raise

    assert runs == []
    assert stops == [True]  # the loop survived and kept serving commands


def test_handle_control_survives_bad_messages(monkeypatch):
    """malformed json and malformed profiles must be logged and skipped,
    not tear down the connection"""
    ws = FakeWebSocket(
        [
            "not json at all",
            json.dumps({"cmd": "RUN", "profile": {"name": "broken"}}),  # no data
            json.dumps({"cmd": "STOP"}),
        ]
    )
    runs = []
    stops = []
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.oven, "run_profile", lambda profile: runs.append(profile.name))
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    monkeypatch.setattr(controller.oven, "abort_run", lambda: stops.append(True))

    controller.handle_control()  # must not raise

    assert runs == []
    assert stops == [True]


def test_handle_storage_get_and_put(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "cone-05.json").write_text(json.dumps({"name": "cone-05", "data": [[0, 32]]}))

    ws = FakeWebSocket(
        [
            "GET",
            json.dumps(
                {"cmd": "PUT", "profile": {"name": "cone-06", "data": [[0, 32], [60, 100]]}}
            ),
        ]
    )
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)

    profiles_before = controller.get_profiles()
    controller.handle_storage()

    assert ws.sent[0] == profiles_before
    put_reply = json.loads(ws.sent[1])
    assert put_reply["resp"] == "OK"
    assert "cone-06" in [p["name"] for p in json.loads(ws.sent[2])]


def test_handle_storage_delete(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "cone-05.json").write_text(json.dumps({"name": "cone-05", "data": [[0, 32]]}))

    ws = FakeWebSocket([json.dumps({"cmd": "DELETE", "profile": {"name": "cone-05"}})])
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)

    controller.handle_storage()

    assert not (tmp_path / "cone-05.json").exists()
    reply = json.loads(ws.sent[0])
    assert reply["resp"] == "OK"


def test_handle_config_websocket(monkeypatch):
    ws = FakeWebSocket(["ping"])
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)

    controller.handle_config()

    assert json.loads(ws.sent[0])["simulate"] == config.simulate


def test_handle_status_websocket(monkeypatch):
    ws = FakeWebSocket(["hello"])
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)

    controller.handle_status()

    assert ws.sent == ["Your message was: 'hello'"]


def test_main_starts_server(monkeypatch):
    captured = {}

    class FakeServer:
        def __init__(self, ip_port, app, handler_class=None):
            captured["addr"] = ip_port
            captured["handler"] = handler_class

        def serve_forever(self):
            captured["served"] = True

    monkeypatch.setattr(controller, "WSGIServer", FakeServer)
    monkeypatch.setattr(controller, "scheduler", types.SimpleNamespace(fire_due=lambda: None))
    # main() installs process-wide exit hooks; keep them out of the test runner
    monkeypatch.setattr(controller.atexit, "register", lambda f, *a: None)
    monkeypatch.setattr(controller.signal, "signal", lambda sig, h: None)

    ran = []

    def fake_spawn_later(secs, func, *a, **k):
        captured.setdefault("spawned", []).append((secs, func))
        if not ran:
            ran.append(True)
            func()

    monkeypatch.setattr(controller, "gevent", types.SimpleNamespace(spawn_later=fake_spawn_later))

    controller.main()

    assert captured["addr"][1] == config.listening_port
    assert captured["handler"] == controller.WebSocketHandler
    assert captured["served"] is True
    assert ran == [True]


class FakePin:
    def __init__(self):
        self.value = None


def _real_output_with_fake_pin(monkeypatch):
    """a real oven.Output driving a fake pin, wrapped in a stand-in for
    RealOven so the exit paths can be checked against the pin level."""
    monkeypatch.setattr(config, "gpio_heat_invert", False, raising=False)
    monkeypatch.setattr(config, "gpio_heat", 23, raising=False)
    monkeypatch.setattr(
        oven,
        "digitalio",
        types.SimpleNamespace(
            DigitalInOut=lambda pin: FakePin(),
            Direction=types.SimpleNamespace(OUTPUT=1),
        ),
    )
    out = oven.Output()
    out.heat(0)
    assert out.heater.value is True
    return types.SimpleNamespace(output=out, shutdown=out.shutdown)


def _patch_main(monkeypatch, serve):
    class FakeServer:
        def __init__(self, ip_port, app, handler_class=None):
            pass

        def serve_forever(self):
            serve()

    monkeypatch.setattr(controller, "WSGIServer", FakeServer)
    monkeypatch.setattr(controller, "gevent", types.SimpleNamespace(spawn_later=lambda *a: None))
    registered = []
    monkeypatch.setattr(controller.atexit, "register", lambda f, *a: registered.append(f))
    handlers = {}
    monkeypatch.setattr(controller.signal, "signal", lambda sig, h: handlers.__setitem__(sig, h))
    return registered, handlers


def test_main_registers_exit_hooks_and_signal_handlers(monkeypatch):
    fake = _real_output_with_fake_pin(monkeypatch)
    monkeypatch.setattr(controller, "oven", fake)
    registered, handlers = _patch_main(monkeypatch, lambda: None)

    controller.main()

    assert registered == [fake.shutdown]
    assert set(handlers) == {controller.signal.SIGTERM, controller.signal.SIGINT}
    registered[0]()  # what atexit would run
    assert fake.output.heater.value is False


@pytest.mark.parametrize("signame", ["SIGTERM", "SIGINT"])
def test_exit_signal_handler_turns_heater_off_and_exits_cleanly(monkeypatch, signame):
    fake = _real_output_with_fake_pin(monkeypatch)
    monkeypatch.setattr(controller, "oven", fake)
    _, handlers = _patch_main(monkeypatch, lambda: None)
    controller.main()

    handler = handlers[getattr(controller.signal, signame)]
    with pytest.raises(SystemExit) as excinfo:
        handler(getattr(controller.signal, signame), None)
    assert excinfo.value.code == 0
    assert fake.output.heater.value is False


def test_main_turns_heater_off_when_server_raises(monkeypatch):
    fake = _real_output_with_fake_pin(monkeypatch)
    monkeypatch.setattr(controller, "oven", fake)

    def boom():
        raise RuntimeError("server died")

    _patch_main(monkeypatch, boom)

    with pytest.raises(RuntimeError, match="server died"):
        controller.main()
    assert fake.output.heater.value is False


def test_main_turns_heater_off_when_server_returns(monkeypatch):
    fake = _real_output_with_fake_pin(monkeypatch)
    monkeypatch.setattr(controller, "oven", fake)
    _patch_main(monkeypatch, lambda: None)

    controller.main()
    assert fake.output.heater.value is False


def test_controller_uses_real_oven_when_not_simulated(monkeypatch):
    monkeypatch.setattr(config, "simulate", False)
    mod = load_controller()
    assert isinstance(mod.oven, StubOven)
    assert mod.oven.state == "IDLE"


def test_chain_anchor_ready_invalid_run_sequence(monkeypatch):
    monkeypatch.setattr(controller.oven, "ended_run_sequence", 5)
    assert controller.chain_anchor_ready("run:abc") is False


def test_chain_anchor_ready_missing_schedule(scheduler, monkeypatch):
    assert controller.chain_anchor_ready("sched:missing-id") is False


def test_chain_anchor_ready_unrecognized(monkeypatch):
    assert controller.chain_anchor_ready("bogus:1") is False


def test_handle_control_simulate(monkeypatch):
    ws = FakeWebSocket([json.dumps({"cmd": "SIMULATE"})])
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    controller.handle_control()


def test_handle_storage_break_on_empty_message(monkeypatch):
    class EmptyWS:
        def __init__(self):
            self.sent = []

        def receive(self):
            return ""

        def send(self, msg):
            self.sent.append(msg)

    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: EmptyWS())
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    controller.handle_storage()


def test_handle_storage_put_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    ws = FakeWebSocket([json.dumps({"cmd": "PUT", "profile": {"name": "x", "data": [[0, 32]]}})])
    monkeypatch.setattr(controller, "save_profile", lambda profile, force: False)
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    controller.handle_storage()
    reply = json.loads(ws.sent[0])
    assert reply["resp"] == "FAIL"


def test_handle_storage_put_invalid_name_reports_error(monkeypatch, tmp_path):
    # names become filenames, so ones with spaces are rejected with an
    # error the ui shows instead of the overwrite confirm
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    ws = FakeWebSocket(
        [json.dumps({"cmd": "PUT", "profile": {"name": "has spaces", "data": [[0, 32]]}})]
    )
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    controller.handle_storage()
    reply = json.loads(ws.sent[0])
    assert reply["resp"] == "FAIL"
    assert "invalid schedule name" in reply["error"]
    assert os.listdir(str(tmp_path)) == []


def test_handle_storage_put_valid_name_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    ws = FakeWebSocket(
        [json.dumps({"cmd": "PUT", "profile": {"name": "fine-name", "data": [[0, 32], [60, 100]]}})]
    )
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    controller.handle_storage()
    reply = json.loads(ws.sent[0])
    assert reply["resp"] == "OK"
    assert "error" not in reply


def test_raw_url_without_repo(monkeypatch):
    monkeypatch.setattr(controller, "_repo_owner_repo", lambda: None)
    assert controller._raw_url("pottery/x.json") is None


def test_list_remote_profiles_network_error(monkeypatch):
    def boom(url, params=None, headers=None, timeout=None):
        raise RuntimeError("offline")

    monkeypatch.setattr(controller.requests, "get", boom)
    _reset_remote_cache(monkeypatch)
    data = controller.list_remote_profiles(force=True)
    assert data["success"] is False
    assert "could not reach" in data["error"]


def test_list_remote_profiles_index_not_list(monkeypatch):
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp({"not": "a list"}))
    _reset_remote_cache(monkeypatch)
    data = controller.list_remote_profiles(force=True)
    assert data["success"] is False
    assert "unexpected response" in data["error"]


def test_list_remote_profiles_skips_bad_entries(monkeypatch, tmp_path):
    monkeypatch.setattr(
        controller.requests,
        "get",
        lambda *a, **k: FakeResp(
            [
                {"name": "good-profile", "path": "pottery/good.json"},
                "garbage",
                {"no-name": True},
            ]
        ),
    )
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    data = controller.list_remote_profiles(force=True)
    assert data["success"] is True
    assert [p["name"] for p in data["profiles"]] == ["good-profile"]


def test_api_profiles_remote_import_rejects_non_github_repo(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "_repo_owner_repo", lambda: None)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    out, resp = post_json("/api/profiles/remote/import", {"path": "pottery/cone-05.json"})
    assert out["status"] == "400 Bad Request"
    assert "github.com URL" in json.loads(resp)["error"]


def test_api_profiles_remote_import_invalid_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp({"name": ""}))
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    out, resp = post_json("/api/profiles/remote/import", {"path": "pottery/cone-05.json"})
    assert out["status"] == "400 Bad Request"
    assert "invalid profile name" in json.loads(resp)["error"]


def test_api_profiles_remote_import_download_error(monkeypatch, tmp_path):
    def boom(url, headers=None, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(controller.requests, "get", boom)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    out, resp = post_json("/api/profiles/remote/import", {"path": "pottery/cone-05.json"})
    assert out["status"] == "400 Bad Request"
    assert "could not download profile" in json.loads(resp)["error"]


def test_import_profile_rejects_non_dict(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    with pytest.raises(ValueError):
        controller.import_profile("not-a-dict")


def test_api_profiles_remote_upload_no_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "pottery", "github_token": "tok", "profile": {"name": ""}},
    )
    assert out["status"] == "400 Bad Request"
    assert "no profile in request" in json.loads(resp)["error"]


def test_api_profiles_remote_upload_invalid_name(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "pottery", "github_token": "tok", "profile": {"name": "bad name!"}},
    )
    assert out["status"] == "400 Bad Request"
    assert "invalid profile name" in json.loads(resp)["error"]


def test_api_profiles_remote_upload_invalid_category(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "bad category!", "github_token": "tok", "profile": {"name": "good"}},
    )
    assert out["status"] == "400 Bad Request"
    assert "invalid category" in json.loads(resp)["error"]


def test_api_profiles_remote_upload_non_github_repo(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "_repo_owner_repo", lambda: None)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "pottery", "github_token": "tok", "profile": {"name": "good"}},
    )
    assert out["status"] == "400 Bad Request"
    assert "github.com URL" in json.loads(resp)["error"]


def test_api_profiles_remote_upload_import_failure(monkeypatch, tmp_path):
    def bad_import(profile):
        raise ValueError("profile has no data")

    monkeypatch.setattr(controller, "import_profile", bad_import)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "pottery", "github_token": "tok", "profile": {"name": "good"}},
    )
    assert out["status"] == "400 Bad Request"
    assert "profile has no data" in json.loads(resp)["error"]


def test_api_profiles_remote_upload_share_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "import_profile", lambda profile: None)

    def bad_share(profile, category, token):
        raise RuntimeError("github is down")

    monkeypatch.setattr(controller, "share_profile_as_pr", bad_share)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/upload",
        {"category": "pottery", "github_token": "tok", "profile": {"name": "good"}},
    )
    assert out["status"] == "400 Bad Request"
    assert "share failed" in json.loads(resp)["error"]


def test_ensure_fork_times_out(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None):
        if url == "https://api.github.com/user":
            return FakeResp({"login": "sharer"})
        if url == "https://api.github.com/repos/sharer/kiln-profiles":
            return FakeResp({"message": "not found"}, status_code=404)
        raise AssertionError("unexpected get url: %s" % url)

    def fake_post(url, json=None, headers=None, timeout=None):
        assert url == "https://api.github.com/repos/jbruce12000/kiln-profiles/forks", url
        return FakeResp({}, status_code=202)

    clock = [0.0]

    def fake_time():
        clock[0] += 10.0
        return clock[0]

    monkeypatch.setattr(controller.requests, "get", fake_get)
    monkeypatch.setattr(controller.requests, "post", fake_post)
    monkeypatch.setattr(controller.time, "sleep", lambda secs: None)
    monkeypatch.setattr(controller.time, "time", fake_time)

    with pytest.raises(RuntimeError):
        controller._ensure_fork("jbruce12000/kiln-profiles", "token")


def test_ensure_fork_merge_error_ignored(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None):
        if url == "https://api.github.com/user":
            return FakeResp({"login": "sharer"})
        if url == "https://api.github.com/repos/sharer/kiln-profiles":
            return FakeResp({"full_name": "sharer/kiln-profiles"}, status_code=200)
        raise AssertionError("unexpected get url: %s" % url)

    def fake_post(url, json=None, headers=None, timeout=None):
        assert url == "https://api.github.com/repos/sharer/kiln-profiles/merge-upstream", url
        raise RuntimeError("merge upstream failed")

    monkeypatch.setattr(controller.requests, "get", fake_get)
    monkeypatch.setattr(controller.requests, "post", fake_post)

    assert controller._ensure_fork("jbruce12000/kiln-profiles", "token") == "sharer/kiln-profiles"


def test_api_profiles_remote_route(monkeypatch, tmp_path):
    monkeypatch.setattr(controller.requests, "get", _fake_index_get())
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)

    env = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/api/profiles/remote",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.input": io.BytesIO(b""),
        "wsgi.errors": io.StringIO(),
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
    }
    out = {}

    def start_response(status, headers, exc_info=None):
        out["status"] = status

    resp = json.loads(b"".join(controller.app(env, start_response)))
    assert out["status"] == "200 OK"
    assert resp["success"] is True


def get_path(path, query=""):
    env = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.input": io.BytesIO(b""),
        "wsgi.errors": io.StringIO(),
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
    }
    out = {}

    def start_response(status, headers, exc_info=None):
        out["status"] = status

    body = json.loads(b"".join(controller.app(env, start_response)))
    return out["status"], body


def test_api_profiles_remote_preview_in_display_scale(monkeypatch, tmp_path):
    """an untagged community profile is fahrenheit; preview shows it in
    the display scale, sorted, and writes nothing"""
    profile = {"name": "cone-05-long-bisque", "type": "profile", "data": [[46800, 1708], [0, 65]]}
    urls = []
    monkeypatch.setattr(
        controller.requests, "get", lambda url, **k: urls.append(url) or FakeResp(profile)
    )
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    monkeypatch.setattr(controller.config, "temp_scale", "c")
    status, body = get_path(
        "/api/profiles/remote/preview", "path=pottery%2Fcone-05-long-bisque.json"
    )
    assert status == "200 OK", body
    p = body["profile"]
    assert p["name"] == "cone-05-long-bisque"
    assert p["temp_units"] == "c"
    assert [t for t, _ in p["data"]] == [0, 46800]
    assert p["data"][0][1] == pytest.approx((65 - 32) * 5 / 9)
    assert urls[0].endswith("/pottery/cone-05-long-bisque.json")
    assert list(tmp_path.iterdir()) == []


def test_api_profiles_remote_preview_fahrenheit_display(monkeypatch):
    profile = {"name": "c", "temp_units": "c", "data": [[0, 100], [3600, 1000]]}
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp(profile))
    monkeypatch.setattr(controller.config, "temp_scale", "f")
    status, body = get_path("/api/profiles/remote/preview", "path=pottery%2Fc.json")
    assert status == "200 OK", body
    assert body["profile"]["data"] == [[0, 212], [3600, 1832]]
    assert body["profile"]["temp_units"] == "f"


@pytest.mark.parametrize("path", ["", "../../etc/passwd.json", "pottery/x.txt"])
def test_api_profiles_remote_preview_rejects_bad_path(monkeypatch, path):
    def no_get(*a, **k):
        raise AssertionError("must not download")

    monkeypatch.setattr(controller.requests, "get", no_get)
    status, body = get_path("/api/profiles/remote/preview", "path=" + path)
    assert status == "400 Bad Request"
    assert body["success"] is False


@pytest.mark.parametrize(
    "path",
    [
        "pottery/cone-05.json",
        "glass/slumped_plate.v2.json",
        "a.b/c-d.json",
        "pottery/..x.json",
    ],
)
def test_remote_path_error_accepts_category_slash_name(path):
    assert controller._remote_path_error(path) is None


@pytest.mark.parametrize(
    "path",
    [
        "",
        None,
        ["pottery/x.json"],
        "x.json",  # no category
        "pottery/x.txt",
        "pottery/x.json/",
        "pottery/sub/x.json",  # extra slash
        "/pottery/x.json",
        "../x.json",
        "./x.json",
        "pottery/...json",  # name is ".."
        "pottery/..json",  # name is "."
        "pottery/.json",  # empty name
        "../../etc/passwd.json",
        "%2e%2e/x.json",  # percent-encoded dot segments
        "pottery/%2e%2e%2fother.json",
        "pottery/x%2fy.json",
        "pottery/x?y.json",
        "pottery/x#y.json",
        "pottery/x\n.json",  # "$" would let a trailing newline through
        "pottery/x y.json",
        "pottery\\x.json",
        "pottery/x'.json",
    ],
)
def test_remote_path_error_rejects(path):
    assert controller._remote_path_error(path)


def test_api_profiles_remote_import_rejects_percent_encoded_traversal(monkeypatch, tmp_path):
    def no_get(*a, **k):
        raise AssertionError("must not download")

    monkeypatch.setattr(controller.requests, "get", no_get)
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    out, resp = post_json(
        "/api/profiles/remote/import", {"path": "%2e%2e/%2e%2e/someone/else/main/x.json"}
    )
    assert out["status"] == "400 Bad Request"
    assert json.loads(resp)["success"] is False


def test_list_remote_profiles_skips_hostile_names_and_categories(monkeypatch, tmp_path):
    good = {"name": "ok-one", "category": "pottery", "data": [[0, 65]]}
    hostile = [
        {"name": "a');alert(1);('", "category": "pottery"},
        {"name": "fine", "category": "</option><img src=x onerror=alert(1)>"},
        {"name": "x", "category": "a/b"},
        {"name": "x/y", "category": "pottery"},
        {"name": "x%2e", "category": "pottery"},
        {"name": "fine", "category": ".."},
        {"name": "x\n", "category": "pottery"},
        {"name": "fine", "category": "ok", "tags": ["<b>"]},  # tags are only shown as text
    ]
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp([good] + hostile))
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    data = controller.list_remote_profiles(force=True)
    assert data["success"] is True
    assert [p["path"] for p in data["profiles"]] == ["pottery/ok-one.json", "ok/fine.json"]
    assert data["categories"] == ["pottery", "ok"]
    assert data["tags"] == ["<b>"]


def test_list_remote_profiles_logs_skipped_entries(monkeypatch, tmp_path):
    entry = {"name": "a');alert(1);('", "category": "pottery"}
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp([entry]))
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    _reset_remote_cache(monkeypatch)
    messages = []
    monkeypatch.setattr(controller.log, "warning", lambda msg, *a: messages.append(msg % a))
    data = controller.list_remote_profiles(force=True)
    assert data["profiles"] == []
    assert len(messages) == 1
    assert "skipping" in messages[0]


def test_api_profiles_remote_preview_invalid_profile(monkeypatch):
    monkeypatch.setattr(controller.requests, "get", lambda *a, **k: FakeResp({"name": "x"}))
    status, body = get_path("/api/profiles/remote/preview", "path=pottery%2Fx.json")
    assert status == "400 Bad Request"
    assert "invalid profile" in body["error"]


########################################################################
# profile validation (import, save, run) and robust listing
########################################################################

NAN = float("nan")
INF = float("inf")

# (id, data) pairs that must never be stored or run. config.temp_scale is
# "f" in the test config, so untagged data is read as fahrenheit and
# 9000 is far above the emergency shutoff in either scale.
HOSTILE_DATA = [
    ("strings", [["0", "20"], ["60", "1000"]]),
    ("nan-temp", [[0, 100], [60, NAN]]),
    ("nan-time", [[0, 100], [NAN, 200]]),
    ("inf-temp", [[0, 100], [60, INF]]),
    ("neg-inf-temp", [[0, 100], [60, -INF]]),
    ("inf-time", [[0, 100], [INF, 200]]),
    ("triples", [[0, 100, 5], [60, 200, 5]]),
    ("singletons", [[0], [60]]),
    ("not-pairs", [5, 6]),
    ("one-point", [[0, 100]]),
    ("no-points", []),
    ("negative-time", [[-60, 100], [60, 200]]),
    ("unsorted-times", [[0, 100], [600, 200], [300, 300]]),
    ("9000-degrees", [[0, 100], [3600, 9000]]),
    ("boolean-temp", [[0, 100], [60, True]]),
    ("boolean-time", [[False, 100], [60, 200]]),
    ("null-temp", [[0, 100], [60, None]]),
    ("huge-int", [[0, 100], [60, 10**400]]),
    ("data-is-string", "0,20;60,1000"),
    ("data-is-dict", {"0": 20}),
    ("data-is-none", None),
]
HOSTILE_IDS = [case[0] for case in HOSTILE_DATA]


def celsius_error(data):
    """validate data that is already in celsius: shape, then range"""
    return controller.profile_shape_error(data) or controller.profile_range_error(data)


@pytest.fixture(params=HOSTILE_DATA, ids=HOSTILE_IDS)
def hostile_data(request):
    return request.param[1]


def test_profile_error_accepts_valid_profiles():
    assert celsius_error([[0, 20], [3600, 100]]) is None
    # equal times are non-decreasing: a hold written as two points
    assert celsius_error([[0, 20], [0, 100], [60, 100]]) is None
    # tuples, floats and the exact emergency limit are fine
    limit = controller.to_c(config.emergency_shutoff_temp)
    assert celsius_error([(0.0, 20.5), (60.5, limit)]) is None


def test_profile_error_names_the_problem():
    assert "at least 2" in celsius_error([[0, 100]])
    assert "point 2" in celsius_error([[0, 100], [60, "hot"]])
    assert "negative" in celsius_error([[-1, 100], [60, 100]])
    assert "earlier" in celsius_error([[0, 100], [60, 100], [30, 100]])
    assert "emergency" in celsius_error([[0, 100], [60, 9000]])


def test_profile_error_hostile(hostile_data):
    assert isinstance(celsius_error(hostile_data), str)


def test_profile_error_checks_celsius_after_conversion():
    # 1500 is above the 1240 C limit as celsius data but a normal
    # fahrenheit schedule temperature once converted
    assert celsius_error([[0, 20], [60, 1500]]) is not None
    f_data = [[0, 70], [60, 1500]]
    assert celsius_error(controller.convert_to_c({"data": f_data})["data"]) is None


# import_profile


def test_import_profile_rejects_hostile_data(monkeypatch, tmp_path, hostile_data):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    for units in ({}, {"temp_units": "c"}):
        profile = {"name": "evil", "data": hostile_data, **units}
        with pytest.raises(ValueError):
            controller.import_profile(profile)
    assert list(tmp_path.iterdir()) == []


def test_import_profile_rejects_over_limit_after_conversion(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    # 2300 F is 1260 C, above the 2264 F emergency shutoff
    with pytest.raises(ValueError, match="emergency"):
        controller.import_profile({"name": "hot", "data": [[0, 70], [3600, 2300]]})
    assert list(tmp_path.iterdir()) == []


def test_import_profile_accepts_shipped_profiles(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    shipped = os.path.join(os.path.dirname(__file__), "..", "storage", "profiles")
    names = sorted(os.listdir(shipped))
    assert names
    for filename in names:
        with open(os.path.join(shipped, filename)) as f:
            controller.import_profile(json.load(f))


# save_profile and the /storage PUT


def test_save_profile_rejects_hostile_data(monkeypatch, tmp_path, hostile_data):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    assert controller.save_profile({"name": "evil", "data": hostile_data}) is False
    assert list(tmp_path.iterdir()) == []


def test_save_profile_rejects_missing_data(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    assert controller.save_profile({"name": "evil"}) is False
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("scale", ["f", "c"])
def test_save_profile_limit_uses_display_scale(monkeypatch, tmp_path, scale):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    monkeypatch.setattr(config, "temp_scale", scale)
    monkeypatch.setattr(config, "emergency_shutoff_temp", 2264 if scale == "f" else 1240)
    # 1500 is over the limit in celsius, a normal schedule in fahrenheit
    assert controller.save_profile({"name": "mid", "data": [[0, 70], [60, 1500]]}) is (scale == "f")
    over = 2300 if scale == "f" else 1260
    assert controller.save_profile({"name": "over", "data": [[0, 70], [60, over]]}) is False
    assert not (tmp_path / "over.json").exists()


def test_handle_storage_put_hostile_reports_error_and_stays_alive(
    monkeypatch, tmp_path, hostile_data
):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    ws = FakeWebSocket(
        [
            json.dumps({"cmd": "PUT", "profile": {"name": "evil", "data": hostile_data}}),
            "GET",
        ]
    )
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    controller.handle_storage()
    reply = json.loads(ws.sent[0])
    assert reply["resp"] == "FAIL"
    assert reply["error"]
    assert json.loads(ws.sent[1]) == []  # the loop survived and lists nothing
    assert list(tmp_path.iterdir()) == []


# running: /control RUN, start_run and the /api run command


def test_handle_control_run_refuses_hostile_profiles(monkeypatch, hostile_data):
    ws = FakeWebSocket(
        [
            json.dumps({"cmd": "RUN", "profile": {"name": "evil", "data": hostile_data}}),
            json.dumps({"cmd": "STOP"}),
        ]
    )
    runs = []
    stops = []
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.oven, "run_profile", lambda profile: runs.append(profile.name))
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: runs.append("recorded"))
    monkeypatch.setattr(controller.oven, "abort_run", lambda: stops.append(True))

    controller.handle_control()

    assert runs == []
    assert stops == [True]  # the loop survived and kept serving commands


def test_handle_control_run_refuses_over_limit_after_conversion(monkeypatch):
    ws = FakeWebSocket(
        [json.dumps({"cmd": "RUN", "profile": {"name": "hot", "data": [[0, 70], [60, 2300]]}})]
    )
    runs = []
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    monkeypatch.setattr(controller.oven, "run_profile", lambda profile: runs.append(profile.name))
    controller.handle_control()
    assert runs == []


def test_start_run_refuses_hostile_profiles(monkeypatch, hostile_data):
    runs = []
    for units in ({}, {"temp_units": "c"}):
        monkeypatch.setattr(
            controller, "find_profile", lambda name: {"name": name, "data": hostile_data, **units}
        )
        monkeypatch.setattr(controller.oven, "run_profile", lambda *a, **k: runs.append(a))
        monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: runs.append(profile))
        with pytest.raises(ValueError):
            controller.start_run("evil")
    assert runs == []


def test_handle_api_run_refuses_invalid_profile(monkeypatch):
    runs = []
    monkeypatch.setattr(
        controller, "find_profile", lambda name: {"name": name, "data": [[0, 100], [60, 9000]]}
    )
    monkeypatch.setattr(controller.oven, "run_profile", lambda *a, **k: runs.append(a))
    resp = api_call({"cmd": "run", "profile": "evil"}, monkeypatch)
    assert resp["success"] is False
    assert "emergency" in resp["error"]
    assert runs == []


def test_fire_scheduled_run_refuses_invalid_profile(monkeypatch):
    runs = []
    monkeypatch.setattr(controller, "find_profile", lambda name: {"name": name, "data": [[0, 1]]})
    monkeypatch.setattr(controller.oven, "state", "IDLE")
    monkeypatch.setattr(controller.oven, "run_profile", lambda *a, **k: runs.append(a))
    assert controller.fire_scheduled_run({"id": "abc", "profile": "evil", "startat": 0}) is False
    assert runs == []


def test_start_run_accepts_shipped_profiles(monkeypatch):
    shipped = os.path.join(os.path.dirname(__file__), "..", "storage", "profiles")
    runs = []
    monkeypatch.setattr(controller.oven, "run_profile", lambda profile, **k: runs.append(profile))
    monkeypatch.setattr(controller.ovenWatcher, "record", lambda profile: None)
    monkeypatch.setattr(controller, "profile_path", shipped)
    names = [f[:-5] for f in sorted(os.listdir(shipped)) if f.endswith(".json")]
    assert names
    for name in names:
        assert controller.start_run(name) is True
    assert len(runs) == len(names)


# get_profiles survives malformed files


MALFORMED_FILES = {
    "strings": {"name": "strings", "data": [["0", "20"], ["60", "1000"]]},
    "triples": {"name": "triples", "temp_units": "c", "data": [[0, 20, 1], [60, 100, 1]]},
    "null-temp": {"name": "null-temp", "temp_units": "c", "data": [[0, 20], [60, None]]},
    "data-string": {"name": "data-string", "temp_units": "c", "data": "abc"},
    "data-missing": {"name": "data-missing", "temp_units": "c"},
    "number-name": {"name": 5, "data": [[0, 20], [60, 100]]},
    "null-name": {"name": None, "data": [[0, 20], [60, 100]]},
    "odd-units": {"name": "odd-units", "temp_units": ["c"], "data": [[0, 20], [60, 100]]},
}


@pytest.mark.parametrize("scale", ["f", "c"])
@pytest.mark.parametrize("bad", sorted(MALFORMED_FILES))
def test_get_profiles_survives_one_malformed_file(monkeypatch, tmp_path, scale, bad):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    monkeypatch.setattr(config, "temp_scale", scale)
    (tmp_path / "good.json").write_text(
        json.dumps({"name": "good", "temp_units": "c", "data": [[0, 0], [100, 100]]})
    )
    (tmp_path / "bad.json").write_text(json.dumps(MALFORMED_FILES[bad]))

    profiles = json.loads(controller.get_profiles())  # must not raise

    assert "good" in [p["name"] for p in profiles]


def test_get_profiles_skips_unconvertible_profile_with_a_log(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "a.json").write_text(
        json.dumps({"name": "a", "temp_units": "c", "data": [[0, 0], [100, 100]]})
    )
    (tmp_path / "b.json").write_text(
        json.dumps({"name": "b", "temp_units": "c", "data": [[0, "x"], [100, 100]]})
    )
    (tmp_path / "c.json").write_text(
        json.dumps({"name": "c", "temp_units": "c", "data": [[0, 0], [100, 100]]})
    )

    with caplog.at_level("ERROR"):
        profiles = json.loads(controller.get_profiles())

    assert [p["name"] for p in profiles] == ["a", "c"]
    assert "b.json" in caplog.text
    # the good ones were still converted to the display scale
    assert profiles[0]["data"] == [[0, 32.0], [100, 212.0]]


def test_handle_storage_get_survives_malformed_file(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "profile_path", str(tmp_path))
    (tmp_path / "good.json").write_text(
        json.dumps({"name": "good", "temp_units": "c", "data": [[0, 0], [100, 100]]})
    )
    (tmp_path / "bad.json").write_text(
        json.dumps({"name": "bad", "temp_units": "c", "data": [[0, "x"], [100, 100]]})
    )
    ws = FakeWebSocket(["GET", "GET"])
    monkeypatch.setattr(controller, "get_websocket_from_request", lambda: ws)
    controller.handle_storage()
    assert [p["name"] for p in json.loads(ws.sent[0])] == ["good"]
    assert [p["name"] for p in json.loads(ws.sent[1])] == ["good"]  # still serving
