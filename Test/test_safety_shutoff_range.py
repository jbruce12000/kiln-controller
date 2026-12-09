"""An emergency shutoff above what the sensor can read can never trip."""
import importlib.util
import os
import types

import pytest

import limits
from settings import settings, sensor_max_c


@pytest.mark.parametrize("board,tc,top", [
    ("max6675", "K", 1023), ("max31855", "S", 1350), ("max31856", "K", 1372),
    ("max31856", "S", 1768), ("max31856", "T", 400), ("mcp9600", "B", 1820), ("max31865", "K", 850),
])
def test_sensor_max(board, tc, top):
    assert sensor_max_c(board, tc) == top


@pytest.fixture
def celsius(monkeypatch, tmp_path):
    # never write the real storage/settings.json
    monkeypatch.setattr(settings, "_path", str(tmp_path / "settings.json"))
    for k, v in {"temp_scale": "c", "sensor_board": "max31856", "thermocouple_type": "K",
                 "emergency_shutoff_temp": 1288.0}.items():
        monkeypatch.setitem(settings._values, k, v)
    monkeypatch.setattr(settings, "_overrides", dict(settings._overrides))


def test_fahrenheit_number_in_celsius_setting_is_refused(celsius):
    changed, restart, errors = settings.update_from_display({"emergency_shutoff_temp": "2350"})
    assert "emergency_shutoff_temp" in errors and "never trip" in errors["emergency_shutoff_temp"]
    assert settings.emergency_shutoff_temp == 1288.0


def test_switching_to_a_board_that_cannot_reach_the_shutoff_is_refused(celsius):
    changed, restart, errors = settings.update_from_display({"sensor_board": "max6675"})
    assert "emergency_shutoff_temp" in errors and settings.sensor_board == "max31856"
    # lowering the shutoff in the same save makes it valid
    changed, restart, errors = settings.update_from_display({"sensor_board": "max6675", "emergency_shutoff_temp": "1000"})
    assert not errors and settings.sensor_board == "max6675" and settings.emergency_shutoff_temp == 1000.0


def test_valid_shutoff_saves(celsius):
    changed, restart, errors = settings.update_from_display({"emergency_shutoff_temp": "1300"})
    assert not errors and settings.emergency_shutoff_temp == 1300.0


def test_schedule_warning_for_an_existing_bad_shutoff(celsius, monkeypatch):
    monkeypatch.setitem(settings._values, "thermocouple_type", "T")
    w = limits.warnings(300)
    assert any(x["level"] == "danger" and "never trip" in x["text"] for x in w)


def _pins_off():
    path = os.path.join(os.path.dirname(__file__), "..", "tools", "pins-off.py")
    spec = importlib.util.spec_from_file_location("pins_off", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pins_off_levels():
    mod = _pins_off()
    s = types.SimpleNamespace(gpio_heat=23, gpio_heat_invert=False, gpio_contactor=-1, gpio_contactor_invert=False)
    assert mod.commands(s) == [(23, "dl")]
    s = types.SimpleNamespace(gpio_heat=23, gpio_heat_invert=True, gpio_contactor=24, gpio_contactor_invert=False)
    assert mod.commands(s) == [(23, "dh"), (24, "dl")]
