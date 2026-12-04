import config

########################################################################
# temperature unit conversions
#
# The server works internally in celsius. config.py settings that are
# temperatures (or temperature deltas) are written in the display scale
# (config.temp_scale). Convert at the boundaries:
#
#   to_c / delta_to_c        : display scale -> internal celsius
#   to_display / delta_to_display : internal celsius -> display scale
#
# config.temp_scale is accepted in either case ("f" or "F") but must be
# c or f: anything else raises ValueError rather than being read as
# celsius. Compare the scale only through display_scale().
########################################################################


def c_to_f(value):
    return (value * 9 / 5) + 32


def f_to_c(value):
    return (5 / 9) * (value - 32)


def display_scale():
    """config.temp_scale as "c" or "f". raises ValueError for any other
    value so a typo cannot silently run as celsius."""
    scale = config.temp_scale
    if isinstance(scale, str) and scale.lower() in ("c", "f"):
        return scale.lower()
    raise ValueError("config.temp_scale must be 'c' or 'f', not %r" % (scale,))


def profile_units(profile):
    """the scale a stored profile's data is in, as "c" or "f". a profile
    with no temp_units key predates the tag and is fahrenheit. raises
    ValueError for any other value rather than guessing."""
    if "temp_units" not in profile:
        return "f"
    units = profile["temp_units"]
    if isinstance(units, str) and units.lower() in ("c", "f"):
        return units.lower()
    raise ValueError("profile temp_units must be 'c' or 'f', not %r" % (units,))


def profile_to_c(profile):
    """convert a profile dict (in place) to celsius and tag it
    temp_units "c". raises ValueError, leaving the profile untouched,
    if its temp_units is not recognised."""
    if profile_units(profile) == "f":
        profile["data"] = [(secs, f_to_c(temp)) for (secs, temp) in profile["data"]]
    profile["temp_units"] = "c"
    return profile


def to_display(temp):
    """convert an absolute celsius temperature to the display scale."""
    if display_scale() == "f":
        return c_to_f(temp)
    return temp


def to_c(temp):
    """convert an absolute display-scale temperature to celsius."""
    if display_scale() == "f":
        return f_to_c(temp)
    return temp


def delta_to_display(delta):
    """convert a celsius temperature difference to the display scale."""
    if display_scale() == "f":
        return delta * (9 / 5)
    return delta


def delta_to_c(delta):
    """convert a display-scale temperature difference to celsius."""
    if display_scale() == "f":
        return delta * (5 / 9)
    return delta


def display_profile_data(data):
    """convert a list of (time, celsius) points to the display scale."""
    return [(t, to_display(temp)) for (t, temp) in data]


def display_pidstats(pidstats):
    """convert pid stats (celsius internally) to the display scale."""
    out = dict(pidstats)
    for key in ("setpoint", "ispoint"):
        if key in out:
            out[key] = to_display(out[key])
    for key in ("err", "errDelta", "p", "i", "d"):
        if key in out:
            out[key] = delta_to_display(out[key])
    return out
