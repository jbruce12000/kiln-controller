"""Plausibility checks on config.py. They only raise an alert: the
controller still starts and still runs, because this software is used for
more than pottery kilns and only the person who owns the config knows what
is meant. An alert can be switched off in the Alerts panel.

The one check so far is the emergency shutoff. It trips when the kiln
reaches emergency_shutoff_temp, so a value above anything the thermocouple
can measure can never trip. The usual cause is a temp_scale change that
left the shipped Fahrenheit number (2264) in a Celsius file."""

import logging

log = logging.getLogger(__name__)

ALERT_ID = "config_limit_implausible"

# highest temperature in celsius each thermocouple type can measure (the
# standard measuring ranges, IEC 60584).
MAX_MEASURABLE_C = {
    "B": 1820,
    "E": 1000,
    "J": 1200,
    "K": 1372,
    "N": 1300,
    "R": 1768,
    "S": 1768,
    "T": 400,
}

# adafruit_max31856.ThermocoupleType values. the voltage modes (G8, G32)
# are left out on purpose: they have no temperature range to judge by.
MAX31856_TYPES = {0: "B", 1: "E", 2: "J", 3: "K", 4: "N", 5: "R", 6: "S", 7: "T"}


def _thermocouple_type(cfg):
    """the letter of the thermocouple type the config selects, or None if
    it cannot be told."""
    if getattr(cfg, "max31856", 0):
        return MAX31856_TYPES.get(getattr(cfg, "thermocouple_type", None))
    return "K"  # the max31855 only reads type K


def _to_celsius(value, scale):
    if scale == "f":
        return (value - 32) * 5 / 9
    if scale == "c":
        return value
    return None


def implausible_limits(cfg):
    """return a list of dicts, one per setting in cfg that cannot work. an
    empty list means nothing looks wrong, or nothing could be judged."""
    if getattr(cfg, "ignore_temp_too_high", False):
        return []  # the shutoff was switched off on purpose
    value = getattr(cfg, "emergency_shutoff_temp", None)
    scale = str(getattr(cfg, "temp_scale", "")).lower()
    kind = _thermocouple_type(cfg)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return []
    celsius = _to_celsius(value, scale)
    ceiling = MAX_MEASURABLE_C.get(kind)
    if celsius is None or ceiling is None:
        return []
    if celsius <= ceiling:
        return []
    message = (
        "emergency_shutoff_temp is %s in temp_scale %s (%d C), above %d C, the highest a type %s "
        "thermocouple can measure, so it can never trip. If you changed temp_scale, convert "
        "every temperature setting in config.py with it."
        % (value, scale.upper(), round(celsius), ceiling, kind)
    )
    return [
        {
            "setting": "emergency_shutoff_temp",
            "value": value,
            "scale": scale,
            "thermocouple": kind,
            "ceiling_c": ceiling,
            "message": message,
        }
    ]


def emit_limit_alerts(cfg, manager):
    """raise one alert for each implausible setting and return how many were
    found. never raises: a problem here must not stop the controller."""
    if manager is None:
        return 0
    try:
        problems = implausible_limits(cfg)
        for problem in problems:
            log.warning(problem["message"])
            manager.emit(ALERT_ID, context=problem)
        return len(problems)
    except Exception as e:
        log.error("could not check config limits: %s" % e)
        return 0
