"""The elements must be off whenever the controller exits."""
import signal
import sys
import types

import pytest

import oven as oven_mod
from settings import settings


class FakePin:
    def __init__(self, pin):
        self.pin = pin
        self.value = None
        self.direction = None


@pytest.fixture
def output(monkeypatch):
    fake_dio = types.SimpleNamespace(DigitalInOut=FakePin, Direction=types.SimpleNamespace(OUTPUT=1))
    monkeypatch.setitem(sys.modules, "digitalio", fake_dio)
    import sensors
    monkeypatch.setattr(sensors, "pin", lambda bcm: bcm)
    monkeypatch.setitem(settings._values, "gpio_heat", 23)
    monkeypatch.setitem(settings._values, "gpio_heat_invert", False)
    monkeypatch.setitem(settings._values, "gpio_contactor", 24)
    monkeypatch.setitem(settings._values, "gpio_contactor_invert", False)
    monkeypatch.setattr(oven_mod.time, "sleep", lambda s: None)
    return oven_mod.Output()


def test_shutdown_turns_relay_and_contactor_off_and_latches(output):
    output.heater_on()
    assert output.heater.value is True and output.contactor.value is True
    output.shutdown()
    assert output.heater.value is False and output.contactor.value is False
    # a control loop still running cannot switch them back on
    output.heater_on()
    output.heat(0)
    output.close_contactor()
    assert output.heater.value is False and output.contactor.value is False
    output.shutdown()   # twice is harmless
    assert output.heater.value is False


def test_shutdown_respects_inverted_outputs(output, monkeypatch):
    monkeypatch.setitem(settings._values, "gpio_heat_invert", True)
    monkeypatch.setitem(settings._values, "gpio_contactor_invert", True)
    out = oven_mod.Output()
    out.heater_on()
    assert out.heater.value is False and out.contactor.value is False
    out.shutdown()
    assert out.heater.value is True and out.contactor.value is True


def test_shutdown_never_raises(output):
    class Broken:
        @property
        def value(self):
            return None

        @value.setter
        def value(self, v):
            raise OSError("gpio gone")
    output.heater = Broken()
    output.contactor = Broken()
    output.shutdown()   # must not raise
    assert output.shut


def test_exit_hooks_registered_and_signal_handler_exits_cleanly(output):
    calls = []
    fake_oven = types.SimpleNamespace(shutdown=lambda: (calls.append("off"), output.shutdown()))
    registered, handlers = [], {}
    oven_mod.install_exit_hooks(fake_oven, register=registered.append,
                                set_signal=lambda sig, h: handlers.__setitem__(sig, h))
    assert registered == [fake_oven.shutdown]
    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}
    output.heater_on()
    with pytest.raises(SystemExit) as e:
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert e.value.code == 0
    assert calls == ["off"] and output.heater.value is False


def test_simulated_oven_shutdown_is_harmless(tmp_path, monkeypatch):
    from profiles import ProfileStore
    from history import RunHistory
    sim = oven_mod.SimulatedOven(store=ProfileStore(str(tmp_path / "p")), history=RunHistory(str(tmp_path / "h.json")))
    sim.shutdown()
    assert sim.output_level == 0.0
