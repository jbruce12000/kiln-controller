"""Tests for lib/config_check.py: a plausibility check on config.py that
only raises an alert and never stops the controller, because this software
is used for more than pottery kilns."""

import types

from lib.alerts import ALERT_DEFS, EVENT_ALERTS, WARNING
from lib import config_check

K, S = 3, 6  # adafruit_max31856.ThermocoupleType values


def cfg(**kw):
    base = dict(
        temp_scale="c",
        emergency_shutoff_temp=1250,
        ignore_temp_too_high=False,
        max31855=1,
        max31856=0,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


class RecordingManager:
    def __init__(self, fail=False):
        self.emitted = []
        self.fail = fail

    def emit(self, alert_id, context=None):
        if self.fail:
            raise RuntimeError("alert pipeline down")
        self.emitted.append((alert_id, context))
        return True


def settings(problems):
    return [p["setting"] for p in problems]


def test_sensible_celsius_limit_raises_nothing():
    assert config_check.implausible_limits(cfg()) == []


def test_shipped_fahrenheit_limit_raises_nothing():
    # 2264 F is 1240 C, inside a type K thermocouple's range
    assert config_check.implausible_limits(cfg(temp_scale="f", emergency_shutoff_temp=2264)) == []


def test_fahrenheit_number_in_celsius_is_flagged():
    problems = config_check.implausible_limits(cfg(emergency_shutoff_temp=2264))
    assert settings(problems) == ["emergency_shutoff_temp"]
    assert problems[0]["ceiling_c"] == 1372
    assert problems[0]["thermocouple"] == "K"
    assert "2264" in problems[0]["message"]


def test_limit_exactly_at_the_ceiling_is_fine():
    assert config_check.implausible_limits(cfg(emergency_shutoff_temp=1372)) == []


def test_limit_one_degree_over_the_ceiling_is_flagged():
    assert settings(config_check.implausible_limits(cfg(emergency_shutoff_temp=1373))) == [
        "emergency_shutoff_temp"
    ]


def test_ceiling_follows_the_thermocouple_type():
    s_kiln = dict(max31855=0, max31856=1, thermocouple_type=S)
    assert config_check.implausible_limits(cfg(emergency_shutoff_temp=1700, **s_kiln)) == []
    assert settings(config_check.implausible_limits(cfg(emergency_shutoff_temp=2264, **s_kiln)))
    k_kiln = dict(max31855=0, max31856=1, thermocouple_type=K)
    assert settings(config_check.implausible_limits(cfg(emergency_shutoff_temp=1700, **k_kiln)))


def test_max31855_is_treated_as_type_k():
    problems = config_check.implausible_limits(cfg(emergency_shutoff_temp=1500))
    assert problems and problems[0]["thermocouple"] == "K"


def test_ignore_temp_too_high_switches_the_check_off():
    assert (
        config_check.implausible_limits(cfg(emergency_shutoff_temp=2264, ignore_temp_too_high=True))
        == []
    )


def test_unknown_or_missing_thermocouple_type_is_not_judged():
    no_type = cfg(max31855=0, max31856=1, emergency_shutoff_temp=5000)
    assert config_check.implausible_limits(no_type) == []
    voltage_mode = cfg(max31855=0, max31856=1, thermocouple_type=12, emergency_shutoff_temp=5000)
    assert config_check.implausible_limits(voltage_mode) == []


def test_missing_or_odd_settings_do_not_crash():
    assert config_check.implausible_limits(types.SimpleNamespace()) == []
    assert config_check.implausible_limits(cfg(emergency_shutoff_temp="hot")) == []
    assert config_check.implausible_limits(cfg(temp_scale="kelvin")) == []


def test_emit_raises_one_alert_per_problem_with_the_details():
    manager = RecordingManager()
    n = config_check.emit_limit_alerts(cfg(emergency_shutoff_temp=2264), manager)
    assert n == 1
    alert_id, context = manager.emitted[0]
    assert alert_id == "config_limit_implausible"
    assert context["setting"] == "emergency_shutoff_temp"
    assert context["value"] == 2264
    assert "message" in context


def test_emit_raises_nothing_for_a_sensible_config():
    manager = RecordingManager()
    assert config_check.emit_limit_alerts(cfg(), manager) == 0
    assert manager.emitted == []


def test_emit_never_raises_even_if_the_alert_pipeline_is_down():
    assert (
        config_check.emit_limit_alerts(cfg(emergency_shutoff_temp=2264), RecordingManager(True))
        == 0
    )


def test_emit_with_no_manager_is_a_no_op():
    assert config_check.emit_limit_alerts(cfg(emergency_shutoff_temp=2264), None) == 0


def test_the_alert_is_registered_as_a_warning_and_as_a_lifecycle_event():
    assert ALERT_DEFS["config_limit_implausible"]["criticality"] == WARNING
    # an event alert bypasses the 300 s cooldown, so the start-up alert
    # cannot hide the one raised when a firing starts
    assert "config_limit_implausible" in EVENT_ALERTS


########################################################################
# wiring in kiln-controller.py
########################################################################


def _controller():
    import test_config_editor

    return test_config_editor.controller


def test_controller_check_uses_the_live_config_and_alert_manager(monkeypatch):
    controller = _controller()
    manager = RecordingManager()
    monkeypatch.setattr(controller, "config", cfg(emergency_shutoff_temp=2264))
    monkeypatch.setattr(controller, "alert_manager", manager)
    assert controller.check_config_limits() == 1
    assert manager.emitted[0][0] == "config_limit_implausible"


def test_controller_check_is_quiet_for_a_sensible_config(monkeypatch):
    controller = _controller()
    manager = RecordingManager()
    monkeypatch.setattr(controller, "config", cfg())
    monkeypatch.setattr(controller, "alert_manager", manager)
    assert controller.check_config_limits() == 0
    assert manager.emitted == []
