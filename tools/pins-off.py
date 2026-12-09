#!/usr/bin/env python3
'''Drive the relay and safety contactor pins to "off".

Run by systemd after the controller stops (ExecStopPost), so the elements are
off even when the process was killed (watchdog, OOM, SIGKILL) and its own
exit handler never ran. Uses the Pi's pinctrl tool (raspi-gpio on older
images). Never fails: a missing tool or pin is only reported.'''
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def commands(settings):
    '''(pin, level) pairs to set, level "dl" (low) or "dh" (high)'''
    out = [(settings.gpio_heat, "dh" if settings.gpio_heat_invert else "dl")]
    if settings.gpio_contactor is not None and settings.gpio_contactor >= 0:
        out.append((settings.gpio_contactor, "dh" if settings.gpio_contactor_invert else "dl"))
    return out


def main():
    try:
        from settings import settings
    except Exception as e:
        print("pins-off: could not read settings: %s" % e)
        return 0
    if settings.simulate:
        return 0
    tool = shutil.which("pinctrl") or shutil.which("raspi-gpio")
    if not tool:
        print("pins-off: neither pinctrl nor raspi-gpio found")
        return 0
    for pin, level in commands(settings):
        cmd = [tool, "set", str(pin), "op", level]
        try:
            subprocess.run(cmd, timeout=5, check=False)
            print("pins-off: BCM %d %s" % (pin, level))
        except Exception as e:
            print("pins-off: %s failed: %s" % (" ".join(cmd), e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
