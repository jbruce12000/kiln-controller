import types

import pytest

import config
import lib.tuner as tuner_module
from lib.tuner import Tuner
from lib.temp import to_c


class StubOven:
    def __init__(self, state="IDLE"):
        self.state = state
        self.output = types.SimpleNamespace(cool=lambda secs: None)
        self.heat = 0


def make_tuner(oven_state="IDLE"):
    oven = StubOven(oven_state)
    return Tuner(oven), oven


def stub_tuning_steps(tuner, monkeypatch, calls):
    """replace the blocking/hardware parts so start() runs instantly"""
    monkeypatch.setattr(tuner, "_record", lambda target: calls.append("record"))

    def fake_calculate():
        calls.append("calc")
        tuner.pid_values = {"kp": 1.0, "ki": 1.0, "kd": 1.0}

    monkeypatch.setattr(tuner, "_calculate", fake_calculate)
    monkeypatch.setattr(tuner, "_apply_pid", lambda: calls.append("apply"))


def test_start_runs_full_sequence(monkeypatch):
    tuner, oven = make_tuner()
    calls = []
    stub_tuning_steps(tuner, monkeypatch, calls)

    tuner.start(100.0)

    assert tuner.state == Tuner.DONE
    assert oven.state == "IDLE"
    assert calls == ["record", "calc", "apply"]


def test_start_allowed_again_after_done(monkeypatch):
    '''the tuner must be re-runnable without a process restart; it used to
    lock up after its first run because DONE was treated as "running"'''
    tuner, oven = make_tuner()
    calls = []
    stub_tuning_steps(tuner, monkeypatch, calls)

    tuner.start(100.0)
    assert tuner.state == Tuner.DONE

    tuner.start(150.0)
    assert tuner.state == Tuner.DONE
    assert calls == ["record", "calc", "apply"] * 2


def test_start_allowed_again_after_error(monkeypatch):
    """a failed tuning run must not block future attempts"""
    tuner, oven = make_tuner()
    calls = []
    stub_tuning_steps(tuner, monkeypatch, calls)

    def boom():
        raise ValueError("no usable data")

    monkeypatch.setattr(tuner, "_record", lambda target: calls.append("record"))
    monkeypatch.setattr(tuner, "_calculate", boom)

    tuner.start(100.0)
    assert tuner.state == Tuner.ERROR

    stub_tuning_steps(tuner, monkeypatch, calls)
    tuner.start(100.0)
    assert tuner.state == Tuner.DONE


def test_stop_during_record_returns_to_idle(monkeypatch):
    """stopping mid-tune used to leave the state stuck at HEATING forever"""
    tuner, oven = make_tuner()
    started = []

    def fake_record(target):
        started.append(1)
        tuner.stop()  # user hits stop while the heating loop is running

    monkeypatch.setattr(tuner, "_record", fake_record)

    tuner.start(100.0)  # record exits early on _stop_requested

    assert started == [1]
    assert tuner.state == Tuner.IDLE
    assert oven.state == "IDLE"


def test_stop_from_the_main_button_clears_the_heat_display(monkeypatch):
    """the main Stop button (abort_run) puts the oven back to IDLE while the
    tuner's last loop pass has just set oven.heat; the tuner must not leave
    that stale heat value behind, or the page shows the heater on"""
    tuner, oven = make_tuner()
    oven.time_step = 2

    def fake_record(target):
        oven.heat = oven.time_step  # the loop's last pass before it noticed
        oven.state = "IDLE"  # what abort_run did

    monkeypatch.setattr(tuner, "_record", fake_record)

    tuner.start(100.0)

    assert oven.state == "IDLE"
    assert oven.heat == 0


def test_a_new_runs_heat_value_is_left_alone(monkeypatch):
    """if a run has since started, oven.heat belongs to that run"""
    tuner, oven = make_tuner()

    def fake_record(target):
        oven.state = "RUNNING"  # a run took over from the tune
        oven.heat = 0.4

    monkeypatch.setattr(tuner, "_record", fake_record)

    tuner.start(100.0)

    assert oven.state == "RUNNING"
    assert oven.heat == 0.4


def test_start_rejected_when_oven_busy():
    tuner, oven = make_tuner(oven_state="RUNNING")

    tuner.start(100.0)

    assert tuner.state == Tuner.ERROR
    assert "busy" in tuner.error
    assert oven.state == "RUNNING"


########################################################################
# the record loop: stop from outside, sensor faults, time and
# temperature limits. these drive the real tuner loop against a stub
# relay and a crude thermal model (+5 C per heating cycle, -5 C per cooling cycle).
########################################################################


class LoopOven:
    """enough of an Oven for Tuner._record: a relay log, a sensor and,
    for the simulated branch, heat_then_cool"""

    def __init__(self, temp_c=20.0):
        self.state = "IDLE"
        self.target = 0
        self.runtime = 0
        self.heat = 0
        self.time_step = 2
        self.temp_c = temp_c
        self.cool_step = 5
        self.relay = []  # "on" / "off", in the order commanded
        self.on_cycle = None  # callback(oven, n_cycles) run on each duty cycle
        self.cycles = 0
        self.over_errors = False
        self.stale_for = 0
        self.output = types.SimpleNamespace(heat=self._heat, cool=self._cool)
        status = types.SimpleNamespace(over_error_limit=lambda: self.over_errors)
        sensor = types.SimpleNamespace(
            temperature=lambda: self.temp_c,
            status=status,
            seconds_since_good_read=lambda: self.stale_for,
        )
        self.board = types.SimpleNamespace(temp_sensor=sensor)

    def _cycle(self, on):
        self.cycles += 1
        self.relay.append("on" if on else "off")
        self.temp_c += 5 if on else -self.cool_step
        if self.on_cycle:
            self.on_cycle(self, self.cycles)

    def _heat(self, secs):
        self._cycle(True)

    def _cool(self, secs):
        if secs:
            self._cycle(False)
        else:  # cool(0): the tuner's final shutoff, not a duty cycle
            self.relay.append("off")

    def heat_then_cool(self):  # simulated branch
        self._cycle(bool(self.heat))


def assert_relay_off(oven):
    """the real output was last told to switch off. the simulated oven
    has no relay, so there is nothing to check on that branch."""
    if not config.simulate:
        assert oven.relay[-1] == "off"


@pytest.fixture(params=[False, True], ids=["hardware", "simulated"])
def loop(request, monkeypatch):
    monkeypatch.setattr(config, "simulate", request.param)
    oven = LoopOven()
    tuner = Tuner(oven)

    def never_write_config():
        raise AssertionError("a test reached _apply_pid, which rewrites config.py")

    monkeypatch.setattr(tuner, "_apply_pid", never_write_config)
    return tuner, oven


def test_loop_reaches_target_and_cools(loop):
    """baseline for the tests below: the loop still does a normal tune"""
    tuner, oven = loop
    oven.temp_c = to_c(300)
    tuner.state = Tuner.HEATING
    oven.state = "TUNING"
    tuner.start_time = tuner_module.time.time()

    tuner._record(to_c(320))

    # 300 F -> 320 F at 9 F per cycle, then back down
    assert oven.relay[0] == "on" and oven.relay[-1] == "off"
    assert not tuner._stop_requested


@pytest.mark.parametrize("new_state", ["IDLE", "RUNNING"])
def test_oven_leaving_tuning_ends_the_tune_with_relay_off(loop, new_state):
    """the main Stop button (abort_run -> IDLE) and a new run request
    (run_profile -> RUNNING) change oven.state but never told the tuner,
    so the loop carried on and switched the relay back on"""
    tuner, oven = loop

    def stop_button(o, n):
        if n == 3:
            o.state = new_state

    oven.on_cycle = stop_button

    tuner.start(to_c(1000))

    assert oven.cycles == 3
    assert tuner.state == Tuner.IDLE
    assert tuner.error is None
    # the relay is left off, never switched back on after the stop
    assert_relay_off(oven)
    # a run that took the oven over keeps its state
    assert oven.state == new_state


@pytest.mark.parametrize("when", ["mid_cooling", "last_cooling_cycle"])
def test_oven_leaving_tuning_during_cooling_ends_the_tune(loop, when):
    """Stop pressed while cooling, or in the cycle that reaches the end
    of the tune, must not go on to calculate and write PID values"""
    tuner, oven = loop
    oven.temp_c = to_c(300)
    oven.cool_step = 1  # slow cooling, so there are several cooling cycles
    target_c = to_c(310)

    def stop_button(o, n):
        if o.relay[-1] != "off":
            return
        if when == "mid_cooling" or o.temp_c <= target_c:
            o.state = "IDLE"

    oven.on_cycle = stop_button

    tuner.start(target_c)

    assert tuner.state == Tuner.IDLE
    assert tuner.pid_values is None
    assert tuner.error is None
    assert_relay_off(oven)


def test_thermocouple_error_limit_aborts_the_tune(loop):
    """a failing thermocouple means the readings are stale or junk; the
    loop used to heat on regardless"""
    tuner, oven = loop

    def go_bad(o, n):
        if n == 2:
            o.over_errors = True

    oven.on_cycle = go_bad

    tuner.start(to_c(1000))

    assert tuner.state == Tuner.ERROR
    assert "thermocouple" in tuner.error
    assert oven.cycles == 2
    assert_relay_off(oven)
    assert oven.state == "IDLE"


def test_thermocouple_error_limit_aborts_cooling_too(loop):
    tuner, oven = loop
    oven.temp_c = to_c(300)

    def go_bad(o, n):
        if "off" in o.relay:
            o.over_errors = True

    oven.on_cycle = go_bad

    tuner.start(to_c(310))

    assert tuner.state == Tuner.ERROR
    assert "thermocouple" in tuner.error


def test_stale_reading_aborts_the_tune(loop, monkeypatch):
    """a sensor that stops producing readings leaves temperature()
    frozen at its last value with no errors counted; the loop used to
    keep the elements on at full power regardless"""
    monkeypatch.setattr(config, "emergency_stale_reading_seconds", 30, raising=False)
    tuner, oven = loop

    def go_stale(o, n):
        if n == 2:
            o.stale_for = 31

    oven.on_cycle = go_stale

    tuner.start(to_c(1000))

    assert tuner.state == Tuner.ERROR
    assert "stale" in tuner.error
    assert oven.cycles == 2
    assert_relay_off(oven)
    assert oven.state == "IDLE"


def test_stale_reading_aborts_cooling_too(loop, monkeypatch):
    monkeypatch.setattr(config, "emergency_stale_reading_seconds", 30, raising=False)
    tuner, oven = loop
    oven.temp_c = to_c(300)

    def go_stale(o, n):
        if "off" in o.relay:
            o.stale_for = 31

    oven.on_cycle = go_stale

    tuner.start(to_c(310))

    assert tuner.state == Tuner.ERROR
    assert "stale" in tuner.error


def test_stale_reading_uses_a_default_limit(loop, monkeypatch):
    """a config.py written before the setting existed still gets a cap"""
    monkeypatch.delattr(config, "emergency_stale_reading_seconds", raising=False)
    tuner, oven = loop
    oven.stale_for = 31

    tuner.start(to_c(1000))

    assert tuner.state == Tuner.ERROR
    assert "stale" in tuner.error


def test_fresh_reading_keeps_tuning(loop, monkeypatch):
    """a reading exactly at the stale limit is still fresh enough: the
    check must not end a healthy tune"""
    monkeypatch.setattr(config, "emergency_stale_reading_seconds", 30, raising=False)
    tuner, oven = loop
    oven.temp_c = to_c(300)
    oven.stale_for = 30
    tuner.state = Tuner.HEATING
    oven.state = "TUNING"
    tuner.start_time = tuner_module.time.time()

    tuner._record(to_c(320))

    assert not tuner._stop_requested
    assert tuner.error is None


def test_zero_stale_limit_disables_the_check(loop, monkeypatch):
    """config documents 0 as "disabled", so the tuner must honor it"""
    monkeypatch.setattr(config, "emergency_stale_reading_seconds", 0, raising=False)
    tuner, oven = loop
    oven.temp_c = to_c(300)
    oven.stale_for = 3600
    tuner.state = Tuner.HEATING
    oven.state = "TUNING"
    tuner.start_time = tuner_module.time.time()

    tuner._record(to_c(320))

    assert not tuner._stop_requested
    assert tuner.error is None


def test_wall_clock_limit_aborts_the_tune(loop, monkeypatch):
    """a frozen reading below target used to keep the elements on for
    hours; now the run is capped"""
    tuner, oven = loop
    monkeypatch.setattr(config, "tuner_max_minutes", 30, raising=False)
    now = [1000.0]
    monkeypatch.setattr(tuner_module, "time", types.SimpleNamespace(time=lambda: now[0]))

    def minute_passes(o, n):
        now[0] += 60
        o.temp_c = 20.0  # sensor frozen

    oven.on_cycle = minute_passes

    tuner.start(to_c(1000))

    assert tuner.state == Tuner.ERROR
    assert "time limit" in tuner.error
    assert 30 <= oven.cycles <= 32
    assert_relay_off(oven)
    assert oven.state == "IDLE"


def test_wall_clock_limit_has_a_default(loop, monkeypatch):
    """a config.py written before the setting existed still gets a cap"""
    monkeypatch.delattr(config, "tuner_max_minutes", raising=False)
    tuner, oven = loop
    now = [1000.0]
    monkeypatch.setattr(tuner_module, "time", types.SimpleNamespace(time=lambda: now[0]))

    def hour_passes(o, n):
        now[0] += 3600
        o.temp_c = 20.0

    oven.on_cycle = hour_passes

    tuner.start(to_c(1000))

    assert tuner.state == Tuner.ERROR
    assert "time limit" in tuner.error
    assert oven.cycles <= 12


def test_emergency_temp_is_not_skipped_when_target_is_reached(loop):
    """the target-reached break used to come before the emergency check,
    so a reading past both was treated as a normal end of heating"""
    tuner, oven = loop
    limit_c = to_c(config.emergency_shutoff_temp)

    def jump(o, n):
        o.temp_c = limit_c + 10

    oven.on_cycle = jump

    tuner.start(limit_c - 100)

    assert tuner.state == Tuner.ERROR
    assert "emergency" in tuner.error
    assert oven.cycles == 1
    assert_relay_off(oven)
