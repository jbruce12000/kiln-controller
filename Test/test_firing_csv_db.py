"""db-backed firing list/csv export (kiln-controller endpoints)."""

import csv
import io
import json
import threading
import time

import config

from test_kiln_controller import controller, _seed_db, _use_db


def test_csv_renders_on_worker_thread(monkeypatch, tmp_path):
    """the csv body is built on an isolated daemon thread, never on
    the requesting (gevent) thread."""
    path, ids = _seed_db(tmp_path)
    _use_db(monkeypatch, path)
    seen = {}
    real_build = controller._build_csv_job

    def spy_build(job_id, firing_id):
        seen["worker"] = threading.get_ident()
        seen["daemon"] = threading.current_thread().daemon
        return real_build(job_id, firing_id)

    monkeypatch.setattr(controller, "_build_csv_job", spy_build)
    seen["caller"] = threading.get_ident()
    resp = controller.api_firing_csv(str(ids[0][0]))
    assert resp.status_code == 200
    assert seen["worker"] != seen["caller"]
    assert seen["daemon"] is True


def test_csv_row_mapping(monkeypatch, tmp_path):
    """db sample -> FIRING_CSV_COLUMNS mapping incl. derived fields."""
    from firing_db import FiringDb

    path = str(tmp_path / "m.db")
    db = FiringDb(path, prune_on_start=False)
    db.record_state(
        {
            "runtime": 10.0,
            "temperature": 100.0,
            "target": 200.0,
            "state": "RUNNING",
            "heat": 1.0,
            "totaltime": 100.0,
            "cost": 0.1,
            "heat_rate": 50.0,
            "catching_up": False,
            "temp_errors": 0,
            "profile": "cone-05",
            "run_id": 1,
            "pidstats": {"err": 100.0, "pid": 20.0, "p": 10.0, "i": 8.0, "d": 2.0, "out": 0.5},
            "run_started": 1700000000.0,
        }
    )
    fid = db._con.execute("SELECT id FROM firings").fetchone()[0]
    db.close()
    monkeypatch.setattr(config, "firing_db_file", path, raising=False)
    resp = controller.api_firing_csv(str(fid))
    assert resp.status_code == 200
    header, row = list(csv.reader(io.StringIO(resp.body.strip())))
    assert header == controller.FIRING_CSV_COLUMNS
    cols = dict(zip(controller.FIRING_CSV_COLUMNS, row))
    assert cols["profile"] == "cone-05"
    assert cols["run_time"] == "10"
    assert cols["total_time"] == "100"
    assert cols["time_left"] == "90"
    assert cols["temp"] == "100.00"
    assert cols["target"] == "200.00"
    assert cols["error"] == "100.00"
    assert cols["pid"] == "20.00"
    assert cols["p"] == "10.00"
    # out=0.5 over the 2s duty cycle -> 1s on / 1s off
    assert cols["heat_on"] == "1.00"
    assert cols["heat_off"] == "1.00"
    assert cols["timestamp"]


def test_csv_unknown_firing_is_404(monkeypatch, tmp_path):
    path, _ = _seed_db(tmp_path)
    _use_db(monkeypatch, path)
    resp = controller.api_firing_csv("99999")
    assert resp.status_code == 404
    assert json.loads(resp.body)["success"] is False


def _new_job(job_id):
    """register a csv job by hand, as _start_csv_build would."""
    job = {
        "done": False,
        "csv": None,
        "filename": None,
        "error": None,
        "status": None,
        "progress": time.monotonic(),
    }
    with controller._csv_jobs_lock:
        controller._csv_jobs[job_id] = job
    return job


def _finish_later(job, ticks, tick_s, progress=True):
    """a worker that runs for ticks * tick_s seconds, then completes.
    with progress=True it reports progress on every tick."""

    def work():
        for _ in range(ticks):
            time.sleep(tick_s)
            if progress:
                with controller._csv_jobs_lock:
                    job["progress"] = time.monotonic()
        with controller._csv_jobs_lock:
            job.update(done=True, csv="x", status=200, error=None)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    return t


def test_wait_outlasts_the_stall_limit_while_the_job_makes_progress():
    """the slow Pi needed 35 s to render a 26k-row firing against a
    fixed 30 s wait. a job that keeps reporting progress must not be
    abandoned just because it has run longer than the stall limit."""
    job = _new_job("csv-test-progress")
    _finish_later(job, ticks=10, tick_s=0.05)  # 0.5 s in all, ticks 0.05 s apart
    got = controller._wait_csv_job("csv-test-progress", timeout=0.2)
    assert got is not None
    assert got["csv"] == "x"


def test_wait_gives_up_when_the_job_stops_making_progress():
    job = _new_job("csv-test-stalled")
    _finish_later(job, ticks=1, tick_s=2.0, progress=False)  # silent for 2 s
    started = time.monotonic()
    got = controller._wait_csv_job("csv-test-stalled", timeout=0.2)
    assert got is None
    assert time.monotonic() - started < 1.0


def test_wait_stops_at_the_overall_cap_even_if_progress_continues():
    job = _new_job("csv-test-cap")
    _finish_later(job, ticks=100, tick_s=0.05)  # progressing, would take 5 s
    started = time.monotonic()
    got = controller._wait_csv_job("csv-test-cap", timeout=0.2, max_wait=0.4)
    assert got is None
    assert time.monotonic() - started < 2.0


def test_csv_export_slower_than_the_stall_limit_still_succeeds(monkeypatch, tmp_path):
    """end to end: 40 rows at 20 ms each take 0.8 s, well over the 0.3 s
    stall limit, but progress is reported every 5 rows (0.1 s)."""
    path, ids = _seed_db(tmp_path, samples_per=40)
    _use_db(monkeypatch, path)
    monkeypatch.setattr(controller, "DB_CSV_TIMEOUT", 0.3)
    monkeypatch.setattr(controller, "CSV_PROGRESS_ROWS", 5, raising=False)
    real_row = controller._db_row_to_csv_row

    def slow_row(row, firing, step):
        time.sleep(0.02)
        return real_row(row, firing, step)

    monkeypatch.setattr(controller, "_db_row_to_csv_row", slow_row)
    resp = controller.api_firing_csv(str(ids[0][0]))
    assert resp.status_code == 200
    rows = list(csv.reader(io.StringIO(resp.body)))
    assert rows[0] == controller.FIRING_CSV_COLUMNS
    assert len(rows) == 41


def test_csv_firing_without_samples_is_404(monkeypatch, tmp_path):
    from firing_db import FiringDb

    path = str(tmp_path / "empty.db")
    db = FiringDb(path, prune_on_start=False)
    with db._con:
        cur = db._con.execute("INSERT INTO firings (profile, run_started) VALUES ('empty', 1.0)")
    fid = cur.lastrowid
    db.close()
    monkeypatch.setattr(config, "firing_db_file", path, raising=False)
    resp = controller.api_firing_csv(str(fid))
    assert resp.status_code == 404
    assert "no samples" in json.loads(resp.body)["error"]
