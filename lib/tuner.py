import math
import os
import re
import time
import logging

import config
from temp import to_display, to_c, delta_to_c

log = logging.getLogger(__name__)

########################################################################
# Ziegler-Nichols open loop (process reaction curve) tuning
#
# See kiln-tuner.py for the full theory. This module wraps the same
# logic for use inside the running kiln-controller process.
#
# The tuner drives the oven directly (bypassing PID) to produce a
# process reaction curve, then fits a tangent line to the steepest
# section and derives L (dead time) and T (time constant) for the
# Ziegler-Nichols formulas.

ZN_TABLES = {
    "quarter_decay": {
        "factor": 1.2,
        "ti": 2.0,
        "td": 0.5,
        "desc": "classic Ziegler-Nichols, quarter amplitude decay (~25% overshoot)",
    },
    "some_overshoot": {
        "factor": 1.0,
        "ti": 4.0,
        "td": 1.0,
        "desc": "Ziegler-Nichols, some overshoot (~20% overshoot)",
    },
    "critically_damped": {
        "factor": 0.6,
        "ti": 4.0,
        "td": 1.0,
        "desc": "Ziegler-Nichols, critically damped (no overshoot)",
    },
}

DEFAULT_METHOD = "critically_damped"

# used when config.py predates the tuner_max_minutes setting
DEFAULT_MAX_MINUTES = 480

# a tune needs a real temperature rise to measure, and the kiln coasts
# upward after the relay goes off, so a target must sit this far (degrees
# celsius) above the current temperature and below emergency_shutoff_temp
MIN_TARGET_ABOVE_CURRENT = 10
MIN_TARGET_BELOW_EMERGENCY = 50


def check_target(target_c, current_c):
    """return an error message if target_c (celsius) is not a safe
    target for a tune starting at current_c, otherwise None"""
    lowest = current_c + MIN_TARGET_ABOVE_CURRENT
    highest = to_c(config.emergency_shutoff_temp) - MIN_TARGET_BELOW_EMERGENCY
    if target_c < lowest:
        return "target_temp must be at least %.0f %s (current temperature plus a margin)" % (
            math.ceil(to_display(lowest)),
            config.temp_scale,
        )
    if target_c > highest:
        return "target_temp must be at most %.0f %s (emergency_shutoff_temp minus a margin)" % (
            math.floor(to_display(highest)),
            config.temp_scale,
        )
    return None


def _line(a, b, x):
    return a * x + b


def _invline(a, b, y):
    return (y - b) / a


def _find_tangent(xdata, ydata, tangentdivisor):
    """measure the dead time L and time constant T from the process
    reaction curve."""
    miny = min(ydata)
    maxy = max(ydata)
    midy = (maxy + miny) / 2
    yoffset = int((maxy - miny) / tangentdivisor)
    tangent_min = tangent_max = None
    for i in range(len(xdata)):
        rowx = xdata[i]
        rowy = ydata[i]
        if rowy >= (midy - yoffset) and tangent_min is None:
            tangent_min = (rowx, rowy)
        elif rowy >= (midy + yoffset) and tangent_max is None:
            tangent_max = (rowx, rowy)

    if tangent_min is None or tangent_max is None:
        raise ValueError(
            "could not find tangent points. is the heating curve "
            "monotonic? try a different tangent divisor."
        )
    if tangent_max[0] == tangent_min[0]:
        raise ValueError(
            "could not compute a tangent slope. the heating curve "
            "is too flat. try a different tangent divisor."
        )

    tangent_slope = (tangent_max[1] - tangent_min[1]) / (tangent_max[0] - tangent_min[0])
    if tangent_slope == 0:
        raise ValueError(
            "could not compute a tangent line. the heating curve "
            "is too flat. try a different tangent divisor."
        )
    tangent_offset = tangent_min[1] - _line(tangent_slope, 0, tangent_min[0])

    lower_crossing_x = _invline(tangent_slope, tangent_offset, miny)
    upper_crossing_x = _invline(tangent_slope, tangent_offset, maxy)

    L = lower_crossing_x - min(xdata)
    T = upper_crossing_x - lower_crossing_x

    if L <= 0 or T <= 0:
        raise ValueError(
            "invalid process parameters L=%s, T=%s. the heating curve "
            "does not look like a step response." % (L, T)
        )

    return L, T


class Tuner:
    """Drives the oven at full power to produce a process reaction curve,
    then computes Ziegler-Nichols PID values and applies them to
    config.py."""

    IDLE = "IDLE"
    HEATING = "HEATING"
    COOLING = "COOLING"
    CALCULATING = "CALCULATING"
    DONE = "DONE"
    ERROR = "ERROR"

    def __init__(self, oven):
        self.oven = oven
        self.state = self.IDLE
        self.csv_data = []
        self.pid_values = None
        self.error = None
        self.target_temp_c = None
        self.start_time = None
        self.method = DEFAULT_METHOD
        self.tangent_divisor = 8
        self._stop_requested = False

    def start(self, target_temp_c, method=DEFAULT_METHOD, tangent_divisor=8):
        """Run the full tuning sequence. Must be called from a gevent
        greenlet or background thread since it blocks during recording."""
        if self.oven.state not in ("IDLE", "TUNING"):
            log.error("cannot tune, oven state is %s" % self.oven.state)
            self.state = self.ERROR
            self.error = "oven is busy (state: %s)" % self.oven.state
            return

        self.state = self.HEATING
        self.phase = "heating"
        self.csv_data = []
        self.pid_values = None
        self.error = None
        self.target_temp_c = target_temp_c
        self.start_time = time.time()
        self.method = method
        self.tangent_divisor = tangent_divisor
        self._stop_requested = False

        log.info("========================================")
        log.info("tuner starting")
        log.info("  target: %.1f %s" % (to_display(target_temp_c), config.temp_scale))
        log.info("  method: %s" % method)
        log.info("  tangent divisor: %d" % tangent_divisor)
        log.info("  simulate: %s" % config.simulate)
        log.info("========================================")

        # take control of the oven
        self.oven.state = "TUNING"
        self.oven.target = target_temp_c

        try:
            self._record(target_temp_c)

            if self._stop_requested:
                log.info("tuning stopped by user")
                # back to idle so another tuning run can be started;
                # leaving this at HEATING made the tuner un-startable
                self.state = self.IDLE
                return

            self.state = self.CALCULATING
            self.phase = None
            log.info("recording complete -- analyzing %d data points" % len(self.csv_data))
            self._calculate()

            if not self._stop_requested:
                self._apply_pid()
                self.state = self.DONE
                log.info("========================================")
                log.info("tuner COMPLETE")
                log.info("  kp = %.3f" % self.pid_values["kp"])
                log.info("  ki = %.3f" % self.pid_values["ki"])
                log.info("  kd = %.3f" % self.pid_values["kd"])
                log.info("========================================")
        except Exception as e:
            log.error("tuner error: %s" % e)
            self.state = self.ERROR
            self.error = str(e)
        finally:
            # always shut off the relay, whatever ended the tune
            try:
                if not config.simulate:
                    self.oven.output.cool(0)
            except Exception:
                pass
            # return the oven to idle, but only if it is still ours. if
            # Stop or a new run already changed the state, leave it be
            if self.oven.state == "TUNING":
                if config.simulate:
                    self.oven.target = 0
                self.oven.state = "IDLE"
                self.oven.heat = 0
            elif self.oven.state == "IDLE":
                # Stop already returned the oven to idle, but this loop's last
                # pass may have set oven.heat after that. clear it so the page
                # does not show the heater on for an idle kiln
                self.oven.heat = 0

    def _record(self, target_temp_c):
        """Heat to target, then cool back to target, recording temperature
        every config.sensor_time_wait seconds."""
        sleepfor = config.sensor_time_wait
        using_sim = config.simulate

        # --- heating phase ---
        self.phase = "heating"
        self.oven.heat = self.oven.time_step
        log.info(
            "HEATING PHASE -- ramping to %.1f %s" % (to_display(target_temp_c), config.temp_scale)
        )

        while True:
            if self._aborted("heating"):
                return

            if using_sim:
                self.oven.heat_then_cool()
            else:
                self.oven.output.heat(sleepfor)

            temp = self.oven.board.temp_sensor.temperature() + delta_to_c(
                config.thermocouple_offset
            )
            self._check_limits(temp)
            self.csv_data.append((time.time(), to_display(temp)))

            # update oven attributes so OvenWatcher broadcasts progress
            self.oven.runtime = time.time() - self.start_time
            self.oven.target = target_temp_c
            self.oven.heat = self.oven.time_step

            elapsed = time.time() - self.start_time
            log.info(
                "  heating: %.1f / %.1f %s  (elapsed: %.0fs, %d points)"
                % (
                    to_display(temp),
                    to_display(target_temp_c),
                    config.temp_scale,
                    elapsed,
                    len(self.csv_data),
                )
            )

            if to_display(temp) >= to_display(target_temp_c):
                log.info(
                    "heating phase COMPLETE -- reached %.1f %s in %.0fs"
                    % (to_display(temp), config.temp_scale, elapsed)
                )
                break

        if self._aborted("heating"):
            return

        # --- cooling phase ---
        self.phase = "cooling"
        self.oven.heat = 0
        if using_sim:
            self.oven.target = 0
        log.info(
            "COOLING PHASE -- cooling back to %.1f %s"
            % (to_display(target_temp_c), config.temp_scale)
        )

        while True:
            if self._aborted("cooling"):
                return

            if using_sim:
                self.oven.heat_then_cool()
            else:
                self.oven.output.cool(sleepfor)

            temp = self.oven.board.temp_sensor.temperature() + delta_to_c(
                config.thermocouple_offset
            )
            self._check_limits(temp)
            self.csv_data.append((time.time(), to_display(temp)))

            self.oven.runtime = time.time() - self.start_time
            self.oven.heat = 0

            elapsed = time.time() - self.start_time
            log.info(
                "  cooling: %.1f / %.1f %s  (elapsed: %.0fs, %d points)"
                % (
                    to_display(temp),
                    to_display(target_temp_c),
                    config.temp_scale,
                    elapsed,
                    len(self.csv_data),
                )
            )

            if to_display(temp) <= to_display(target_temp_c):
                log.info(
                    "cooling phase COMPLETE -- reached %.1f %s in %.0fs"
                    % (to_display(temp), config.temp_scale, elapsed)
                )
                break

        # a Stop in the final cycle must still prevent the calculation
        # and the write to config.py; start() reads _stop_requested
        self._aborted("cooling")

    def _aborted(self, phase):
        """True if the tune should end quietly because it was stopped.
        besides the tuner's own stop(), this notices the oven leaving
        TUNING: Stop (abort_run) sets it to IDLE and a new run sets it to
        RUNNING, and neither calls the tuner."""
        if self._stop_requested:
            log.info("%s phase aborted by user" % phase)
            return True
        if self.oven.state != "TUNING":
            log.info("%s phase aborted, oven state is now %s" % (phase, self.oven.state))
            self._stop_requested = True
            return True
        return False

    def _check_limits(self, temp):
        """raise ValueError if the tune must end for safety. the oven's
        own emergency checks do not run while it is TUNING, so the
        sensor, temperature and time limits are checked here after every
        reading, in both phases. temp is celsius.

        unlike the oven, the tuner ignores the ignore_* settings: a tune
        needs valid readings and a working thermocouple to produce usable
        PID values, so it always stops rather than fire blind."""
        if self.oven.board.temp_sensor.status.over_error_limit():
            raise ValueError("too many thermocouple errors, tune aborted")

        if to_display(temp) >= config.emergency_shutoff_temp:
            raise ValueError(
                "emergency shutoff: temperature %.1f reached "
                "emergency_shutoff_temp %.1f" % (to_display(temp), config.emergency_shutoff_temp)
            )

        max_minutes = getattr(config, "tuner_max_minutes", DEFAULT_MAX_MINUTES)
        if time.time() - self.start_time > max_minutes * 60:
            raise ValueError("tuner time limit of %s minutes exceeded" % max_minutes)

        # a sensor thread that died, or one whose reads never succeed,
        # leaves temperature() returning its last (or zero) value with no
        # errors counted. heating at full power on that blind reading is
        # the thermal-runaway risk this check exists to stop. getattr: an
        # older config.py without the setting must stay protected.
        stale_limit = getattr(config, "emergency_stale_reading_seconds", 30)
        stale_for = self.oven.board.temp_sensor.seconds_since_good_read()
        if stale_limit and stale_for > stale_limit:
            raise ValueError(
                "temperature reading stale for %d seconds during autotune, aborting"
                % round(stale_for)
            )

    def _calculate(self):
        """Parse recorded data and compute Ziegler-Nichols PID values."""
        tangentdivisor = self.tangent_divisor
        method = self.method

        if tangentdivisor < 2:
            raise ValueError("tangent_divisor must be >= 2")
        if method not in ZN_TABLES:
            raise ValueError("unknown tuning method %s" % method)

        # parse recorded data
        xdata = []
        ydata = []
        if not self.csv_data:
            raise ValueError("no tuning data recorded")

        filemintime = self.csv_data[0][0]
        for rowtime, temp in self.csv_data:
            xdata.append(rowtime - filemintime)
            ydata.append(temp)

        if len(xdata) < 2:
            raise ValueError("not enough data points to tune")

        # only use the heating portion (up to first time max temp is reached)
        max_temp = max(ydata)
        heating_end = ydata.index(max_temp) + 1
        log.info(
            "heating data: %d of %d points, temp range %.1f - %.1f %s"
            % (heating_end, len(xdata), min(ydata), max(ydata), config.temp_scale)
        )
        xdata = xdata[:heating_end]
        ydata = ydata[:heating_end]

        if len(xdata) < 2:
            raise ValueError("not enough heating data to tune against")

        L, T = _find_tangent(xdata, ydata, tangentdivisor)
        log.info("tangent analysis: L (dead time) = %.1fs, T (time constant) = %.1fs" % (L, T))

        rule = ZN_TABLES[method]
        Kp = rule["factor"] * (T / L)
        Ti = rule["ti"] * L
        Td = rule["td"] * L

        # oven.py uses inverted integral: iterm += err * dt * (1/pid_ki)
        # so pid_ki = Ti / Kp makes integral gain match Ki = Kp / Ti
        pid_kp = Kp
        pid_ki = Ti / Kp
        pid_kd = Kp * Td

        self.pid_values = {
            "kp": round(pid_kp, 3),
            "ki": round(pid_ki, 3),
            "kd": round(pid_kd, 3),
        }
        log.info("Ziegler-Nichols (%s): Kp=%.3f Ti=%.1f Td=%.1f" % (method, Kp, Ti, Td))
        log.info("PID values: kp=%.3f ki=%.3f kd=%.3f" % (pid_kp, pid_ki, pid_kd))

    def _apply_pid(self):
        """Write the calculated PID values into config.py and reload."""
        if not self.pid_values:
            return

        kp = self.pid_values["kp"]
        ki = self.pid_values["ki"]
        kd = self.pid_values["kd"]

        # read current config.py
        config_path = config.__file__
        with open(config_path, "r") as f:
            text = f.read()

        # replace pid lines
        text = re.sub(r"pid_kp\s*=\s*[\d.]+", "pid_kp = %s" % kp, text)
        text = re.sub(r"pid_ki\s*=\s*[\d.]+", "pid_ki = %s" % ki, text)
        text = re.sub(r"pid_kd\s*=\s*[\d.]+", "pid_kd = %s" % kd, text)

        # validate syntax before writing
        compile(text, "config.py", "exec")

        # write the file
        with open(config_path, "w") as f:
            f.write(text)

        log.info("wrote new PID values to %s" % config_path)

        # reload config module
        cached = getattr(config, "__cached__", None)
        if cached:
            try:
                os.remove(cached)
            except OSError:
                pass
        import importlib

        importlib.reload(config)
        log.info("reloaded config module -- new values are active")

    def stop(self):
        """Abort tuning. The record loop will exit on next iteration."""
        self._stop_requested = True
        log.info("tuner stop requested")

    def get_status(self):
        """Return current tuning status."""
        elapsed = 0
        if self.start_time:
            elapsed = time.time() - self.start_time

        temperature = None
        try:
            temperature = to_display(
                self.oven.board.temp_sensor.temperature() + delta_to_c(config.thermocouple_offset)
            )
        except Exception:
            pass

        return {
            "state": self.state,
            "phase": getattr(self, "phase", None),
            "temperature": temperature,
            "target": to_display(self.target_temp_c) if self.target_temp_c else None,
            "elapsed": round(elapsed),
            "data_points": len(self.csv_data),
            "pid_values": self.pid_values,
            "method": self.method,
            "error": self.error,
        }
