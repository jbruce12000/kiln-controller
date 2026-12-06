"""Tests for the config editor: reading/writing config.py, reloading the
config module, restoring on a bad save, and scheduling a full restart.

The controller is loaded with a stub oven so no hardware or simulation
threads spawn. The config module is replaced per-test by a throwaway
module backed by a tmp file, so the real config.py is never touched."""

import importlib.util
import io
import json
import os
import re
import sys
import types
import uuid

import pytest

import oven
import ovenWatcher

CONFIG_TMPL = """simulate = True
automatic_restarts = True
kwh_rate = 0.1319
"""


def edit_rate(text, rate):
    text, n = re.subn(r"(kwh_rate\s*=\s*)[0-9.]+", r"\g<1>%s" % rate, text, count=1)
    assert n == 1, "could not find kwh_rate to edit"
    return text


class StubOven:
    """replaces SimulatedOven/RealOven so importing the controller
    does not spawn any hardware or simulation threads."""

    def __init__(self, *args, **kwargs):
        self.pid = types.SimpleNamespace(pidstats={})
        self.state = "IDLE"

    def set_ovenwatcher(self, watcher):
        pass

    def set_alert_manager(self, manager):
        pass

    def run_profile(self, profile, startat=0, allow_seek=True):
        pass

    def abort_run(self):
        pass


class FakeConfigFinder:
    """meta-path finder so importlib.reload() can resolve a module that
    was created from a throwaway file instead of an import."""

    def __init__(self, name, spec):
        self.name = name
        self.spec = spec

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self.name:
            return self.spec
        return None


class StubOvenWatcher:
    def __init__(self, oven, *args, **kwargs):
        pass

    def record(self, profile):
        pass


def load_controller():
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "kiln-controller.py"))
    spec = importlib.util.spec_from_file_location("kiln_controller_config_editor", path)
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


########################################################################
# fixtures
########################################################################


@pytest.fixture
def fake_config(monkeypatch, tmp_path):
    """a real module loaded from a throwaway config.py so save_config()
    and reload_config_module() run their real code without touching the
    repo's config.py."""
    path = tmp_path / "config.py"
    path.write_text(CONFIG_TMPL)
    name = "fake_kiln_config_%s" % uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    finder = FakeConfigFinder(name, spec)
    sys.meta_path.insert(0, finder)
    monkeypatch.setattr(controller, "config", module)
    try:
        yield module, path
    finally:
        sys.modules.pop(name, None)
        sys.meta_path.remove(finder)


@pytest.fixture
def spawn_log(monkeypatch):
    """record gevent.spawn calls instead of actually running greenlets,
    so the restart greenlet never os.execv's the test process."""
    spawned = []

    def spawn(fn, *args, **kwargs):
        spawned.append(fn)
        return types.SimpleNamespace(fn=fn)

    monkeypatch.setattr(controller.gevent, "spawn", spawn)
    return spawned


def post_config(body_dict):
    """drive the bottle app directly with a WSGI environ, the way a real
    browser POST to /api/config/editor would arrive."""
    body = json.dumps(body_dict).encode()
    env = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/api/config/editor",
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


########################################################################
# reload_config_module / save_config
########################################################################


def test_save_config_valid_updates_module_and_file(fake_config):
    module, path = fake_config
    new_rate = 1.234
    assert controller.save_config(edit_rate(CONFIG_TMPL, new_rate)) is None
    assert module.kwh_rate == new_rate
    assert "kwh_rate = 1.234" in path.read_text()


def test_save_config_valid_reloads_other_settings(fake_config):
    module, path = fake_config
    text = CONFIG_TMPL.replace("automatic_restarts = True", "automatic_restarts = False")
    controller.save_config(text)
    assert module.automatic_restarts is False


def test_save_config_syntax_error_rejected_file_unchanged(fake_config):
    module, path = fake_config
    bad = "kwh_rate = = = 1.23\nthis is not valid python (((\n"
    with pytest.raises(SyntaxError):
        controller.save_config(bad)
    content = path.read_text()
    assert "kwh_rate = = =" not in content
    assert "kwh_rate = 0.1319" in content
    assert module.kwh_rate == 0.1319


def test_save_config_reload_error_restores_original(fake_config):
    module, path = fake_config
    evil = CONFIG_TMPL.replace(
        "simulate = True", 'simulate = True\nraise RuntimeError("boom")\nsimulate = True'
    )
    evil = edit_rate(evil, 4.56)
    with pytest.raises(RuntimeError):
        controller.save_config(evil)
    assert "raise RuntimeError" not in path.read_text()
    assert module.kwh_rate == 0.1319
    assert module.simulate is True


########################################################################
# GET /api/config/editor
########################################################################


def test_api_config_editor_returns_config_text(fake_config):
    resp = controller.api_config_editor()
    assert resp.headers["Content-Type"].startswith("text/plain")
    body = resp.body.decode() if isinstance(resp.body, bytes) else resp.body
    assert "kwh_rate = 0.1319" in body


def test_api_config_editor_500_on_unreadable(fake_config, monkeypatch):
    module, path = fake_config
    monkeypatch.setattr(module, "__file__", str(path) + ".missing")
    resp = controller.api_config_editor()
    assert resp.status_code == 500


########################################################################
# POST /api/config/editor
########################################################################


def test_post_valid_config_schedules_restart(fake_config, spawn_log):
    module, path = fake_config
    new_rate = 2.22
    out, resp = post_config({"config": edit_rate(CONFIG_TMPL, new_rate)})
    assert out["status"] == "200 OK", (out["status"], resp)
    assert json.loads(resp) == {"success": True, "restart_scheduled": True}
    assert module.kwh_rate == new_rate
    assert len(spawn_log) == 1
    assert callable(spawn_log[0])


def test_post_valid_config_idle_still_restarts(fake_config, spawn_log):
    controller.oven.state = "IDLE"
    out, resp = post_config({"config": CONFIG_TMPL})
    assert json.loads(resp)["restart_scheduled"] is True
    assert len(spawn_log) == 1


def test_post_running_without_auto_restart_skips_restart(fake_config, spawn_log):
    controller.oven.state = "RUNNING"
    text = CONFIG_TMPL.replace("automatic_restarts = True", "automatic_restarts = False")
    out, resp = post_config({"config": text})
    assert out["status"] == "200 OK", (out["status"], resp)
    body = json.loads(resp)
    assert body["success"] is True
    assert body["restart_scheduled"] is False
    assert "warning" in body
    assert len(spawn_log) == 0


def test_post_missing_config_rejected(fake_config, spawn_log):
    out, resp = post_config({})
    assert out["status"] == "400 Bad Request", (out["status"], resp)
    assert json.loads(resp)["success"] is False
    assert len(spawn_log) == 0


def test_post_syntax_error_rejected_file_unchanged(fake_config, spawn_log):
    module, path = fake_config
    out, resp = post_config({"config": "kwh_rate = = = 1.23\n((("})
    assert out["status"] == "400 Bad Request", (out["status"], resp)
    assert json.loads(resp)["success"] is False
    assert "kwh_rate = 0.1319" in path.read_text()
    assert module.kwh_rate == 0.1319
    assert len(spawn_log) == 0


def test_post_reload_error_rejected_config_restored(fake_config, spawn_log):
    module, path = fake_config
    evil = CONFIG_TMPL.replace("simulate = True", 'simulate = True\nraise RuntimeError("boom")')
    out, resp = post_config({"config": evil})
    assert out["status"] == "400 Bad Request", (out["status"], resp)
    assert json.loads(resp)["success"] is False
    assert module.kwh_rate == 0.1319
    assert len(spawn_log) == 0


def test_post_restart_greenlet_execs_process(fake_config, spawn_log, monkeypatch):
    execv_calls = []
    monkeypatch.setattr(controller.gevent, "sleep", lambda secs: None)
    monkeypatch.setattr(controller.os, "execv", lambda path, argv: execv_calls.append((path, argv)))
    monkeypatch.setattr(controller.logging, "shutdown", lambda: None)

    out, resp = post_config({"config": edit_rate(CONFIG_TMPL, 2.5)})
    assert out["status"] == "200 OK", (out["status"], resp)
    assert len(spawn_log) == 1

    spawn_log[0]()  # run the restart greenlet

    assert len(execv_calls) == 1
    assert execv_calls[0][0] == sys.executable


########################################################################
# a copy of the old config.py is kept after a good save
########################################################################


def backup_path(path):
    return path.with_name(path.name + ".bak")


def test_save_config_keeps_the_previous_file_as_a_backup(fake_config):
    module, path = fake_config
    controller.save_config(edit_rate(CONFIG_TMPL, 1.234))
    backup = backup_path(path)
    assert backup.exists()
    assert backup.read_text() == CONFIG_TMPL
    assert "kwh_rate = 1.234" in path.read_text()


def test_save_config_backup_holds_the_last_good_file_not_the_first(fake_config):
    module, path = fake_config
    first = edit_rate(CONFIG_TMPL, 1.1)
    controller.save_config(first)
    controller.save_config(edit_rate(CONFIG_TMPL, 2.2))
    assert backup_path(path).read_text() == first


def test_save_config_syntax_error_leaves_no_backup(fake_config):
    module, path = fake_config
    with pytest.raises(SyntaxError):
        controller.save_config("kwh_rate = = = 1\n")
    assert not backup_path(path).exists()


def test_save_config_still_saves_when_the_backup_cannot_be_written(fake_config, monkeypatch):
    module, path = fake_config
    real_open = open

    def refuse_bak(file, *args, **kwargs):
        if str(file).endswith(".bak"):
            raise OSError("read-only file system")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse_bak)
    controller.save_config(edit_rate(CONFIG_TMPL, 3.3))
    assert module.kwh_rate == 3.3


########################################################################
# a change of temperature scale must come with converted limits
########################################################################

SCALE_TMPL = """simulate = True
temp_scale = "f"
emergency_shutoff_temp = 2264
emergency_heat_rate = 23
throttle_below_temp = 300
thermocouple_offset = 0
"""

# the same file after a correct switch to Celsius
SCALE_TMPL_CONVERTED = """simulate = True
temp_scale = "c"
emergency_shutoff_temp = 1240
emergency_heat_rate = 13
throttle_below_temp = 150
thermocouple_offset = 0
"""


def use_scale_file(path, text=SCALE_TMPL):
    path.write_text(text)


def test_scale_change_with_unchanged_limits_is_refused(fake_config):
    module, path = fake_config
    use_scale_file(path)
    bad = SCALE_TMPL.replace('"f"', '"c"')
    with pytest.raises(ValueError) as err:
        controller.save_config(bad)
    assert "emergency_shutoff_temp" in str(err.value)
    assert path.read_text() == SCALE_TMPL
    assert not backup_path(path).exists()


def test_scale_change_with_converted_limits_is_saved(fake_config):
    module, path = fake_config
    use_scale_file(path)
    controller.save_config(SCALE_TMPL_CONVERTED)
    assert module.temp_scale == "c"
    assert module.emergency_shutoff_temp == 1240


def test_refusal_names_every_unchanged_setting_and_only_those(fake_config):
    module, path = fake_config
    use_scale_file(path)
    half = SCALE_TMPL_CONVERTED.replace("emergency_heat_rate = 13", "emergency_heat_rate = 23")
    half = half.replace("throttle_below_temp = 150", "throttle_below_temp = 300")
    with pytest.raises(ValueError) as err:
        controller.save_config(half)
    message = str(err.value)
    assert "emergency_heat_rate" in message
    assert "throttle_below_temp" in message
    assert "emergency_shutoff_temp" not in message


def test_a_zero_setting_is_not_flagged(fake_config):
    module, path = fake_config
    use_scale_file(path)
    controller.save_config(SCALE_TMPL_CONVERTED)  # thermocouple_offset stays 0
    assert module.thermocouple_offset == 0


def test_changing_back_to_fahrenheit_is_checked_too(fake_config):
    module, path = fake_config
    use_scale_file(path, SCALE_TMPL_CONVERTED)
    with pytest.raises(ValueError) as err:
        controller.save_config(SCALE_TMPL_CONVERTED.replace('"c"', '"f"'))
    assert "emergency_shutoff_temp" in str(err.value)


def test_editing_without_a_scale_change_is_not_checked(fake_config):
    module, path = fake_config
    use_scale_file(path)
    controller.save_config(SCALE_TMPL.replace("simulate = True", "simulate = False"))
    assert module.simulate is False


def test_a_change_of_letter_case_only_is_not_a_scale_change(fake_config):
    module, path = fake_config
    use_scale_file(path)
    controller.save_config(SCALE_TMPL.replace('"f"', '"F"'))
    assert module.temp_scale == "F"


def test_settings_that_are_not_plain_numbers_are_not_judged(fake_config):
    module, path = fake_config
    odd = SCALE_TMPL.replace(
        "emergency_shutoff_temp = 2264", "emergency_shutoff_temp = 1000 + 1264"
    )
    use_scale_file(path, odd)
    controller.save_config(odd.replace('"f"', '"c"').replace("23", "13").replace("300", "150"))
    assert module.temp_scale == "c"


def test_a_file_without_temp_scale_is_not_checked(fake_config):
    module, path = fake_config
    controller.save_config(CONFIG_TMPL + 'temp_scale = "c"\nemergency_shutoff_temp = 2264\n')
    assert module.temp_scale == "c"


def test_post_scale_change_with_unchanged_limits_is_rejected(fake_config, spawn_log):
    module, path = fake_config
    use_scale_file(path)
    out, resp = post_config({"config": SCALE_TMPL.replace('"f"', '"c"')})
    assert out["status"].startswith("400")
    body = json.loads(resp)
    assert body["success"] is False
    assert "emergency_shutoff_temp" in body["error"]
    assert spawn_log == []
    assert path.read_text() == SCALE_TMPL
