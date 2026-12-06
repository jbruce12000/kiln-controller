import json
import logging
import math
import os
import threading
import time
import uuid

import config

log = logging.getLogger(__name__)

# minutes a scheduled run may start after its time. config.schedule_max_late
# overrides this; the fallback covers a config.py that predates the setting.
DEFAULT_MAX_LATE = 60


class Scheduler(object):
    """Persists and fires kiln runs that have been scheduled to start at
    a specific date and time. Entries are saved to disk so scheduled runs
    survive a reboot."""

    def __init__(self, state_file=None, poll_interval=None):
        self.state_file = state_file or config.schedule_state_file
        self.poll_interval = poll_interval or config.schedule_poll_interval
        self.lock = threading.Lock()
        self.schedules = []
        self.fire_callback = None
        # optional alert emission callback (AlertManager.emit), set by
        # kiln-controller so a skipped run can raise scheduled_run_missed
        self.alert_emit = None
        self.load()

    def load(self):
        """read scheduled runs from disk. a file that is not a list of
        schedules is kept as <state_file>.corrupt (so the next save does
        not overwrite it) and the scheduler starts empty."""
        try:
            with open(self.state_file) as infile:
                schedules = json.load(infile)
            if not isinstance(schedules, list):
                raise ValueError("expected a list of schedules")
            self.schedules = schedules
        except FileNotFoundError:
            self.schedules = []
        except ValueError as e:
            self.schedules = []
            corrupt = self.state_file + ".corrupt"
            log.error(
                "SCHEDULES LOST: %s is not valid (%s), every pending scheduled run is "
                "gone. the file is kept as %s" % (self.state_file, e, corrupt)
            )
            try:
                os.replace(self.state_file, corrupt)
            except OSError as e2:
                log.error("could not keep the corrupt file as %s: %s" % (corrupt, e2))
        except IOError as e:
            self.schedules = []
            log.error("could not read %s, starting with no schedules: %s" % (self.state_file, e))

    def save(self):
        """write scheduled runs to disk so they survive a reboot. the file
        is replaced atomically so a crash or power cut mid-write cannot
        leave a torn file that loses every pending schedule."""
        dirname = os.path.dirname(self.state_file)
        if dirname and not os.path.isdir(dirname):
            os.makedirs(dirname)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w") as outfile:
            json.dump(self.schedules, outfile, indent=4, ensure_ascii=False)
            outfile.flush()
            os.fsync(outfile.fileno())
        os.replace(tmp, self.state_file)

    def add(self, profile, start_time, startat=0, chain_after=None):
        """schedule a firing of the given profile at start_time
        (unix epoch seconds). returns the new schedule entry.

        chain_after, if given, makes this firing start only after the
        firing it follows has actually ended (not its nominal end time,
        since a run can stretch past its profile duration while the kiln
        catches up). it is either 'run:<sequence>' for the firing in
        progress when this was scheduled, or 'sched:<id>' for a schedule
        already in the queue. start_time is then just an estimate used
        for display and ordering."""
        entry = {
            "id": uuid.uuid4().hex[:8],
            "profile": profile,
            "start_time": start_time,
            "startat": startat,
            "created_at": time.time(),
            "fired": False,
            "status": "pending",
        }
        if chain_after:
            entry["chain_after"] = chain_after
        with self.lock:
            self.schedules.append(entry)
            self.save()
        log.info("scheduled profile %s to start at %d" % (profile, start_time))
        return entry

    def cancel(self, sid):
        """cancel a scheduled run. returns True if it was cancelled.
        also cancels any firing chained after it."""
        with self.lock:
            kept = []
            removed = False
            for entry in self.schedules:
                if entry["id"] == sid or entry.get("chain_after") == "sched:" + sid:
                    removed = True
                else:
                    kept.append(entry)
            if removed:
                self.schedules = kept
                self.save()
                return True
        return False

    def list(self):
        """return all scheduled runs"""
        with self.lock:
            return list(self.schedules)

    def pending(self, now=None):
        """scheduled runs which should be (re)attempted. a plain run is
        pending once its start time arrives, unless it is overdue by more
        than config.schedule_max_late minutes (the process was down, or
        the clock jumped): that run is skipped instead of started with
        nobody expecting it. a chained run is pending immediately; its
        start_time is only an estimate, and the fire callback decides
        when the firing it follows really ends."""
        now = time.time() if now is None else now
        max_late = getattr(config, "schedule_max_late", DEFAULT_MAX_LATE) * 60
        pending = []
        too_late = []
        with self.lock:
            for entry in self.schedules:
                if entry.get("fired"):
                    continue
                if entry.get("chain_after"):
                    pending.append(entry)
                    continue
                try:
                    late = now - float(entry["start_time"])
                    if not math.isfinite(late):
                        raise ValueError("start_time is not finite")
                except (KeyError, TypeError, ValueError):
                    too_late.append((entry, "its start time is missing or not a number"))
                    continue
                if late < 0:
                    continue
                if max_late and late > max_late:
                    reason = "it is %d minutes late, more than the %d minute limit" % (
                        late // 60,
                        max_late // 60,
                    )
                    too_late.append((entry, reason))
                    continue
                pending.append(entry)
        # outside the lock: skipping saves, and the lock is not reentrant
        for entry, reason in too_late:
            self.skip(entry, reason)
        return pending

    def mark_waiting(self, entry):
        """record that a chained run could not fire yet (the firing it
        follows has not ended, or the oven is still busy). it stays
        pending and is retried on the next poll."""
        with self.lock:
            for e in self.schedules:
                if e["id"] == entry["id"]:
                    if e.get("status") != "waiting":
                        e["status"] = "waiting"
                        self.save()
                    return

    def mark_fired(self, entry, fired=True, status="fired"):
        """record that a scheduled run fired (or was skipped)"""
        with self.lock:
            for e in self.schedules:
                if e["id"] == entry["id"]:
                    e["fired"] = fired
                    e["status"] = status
                    e["fired_at"] = time.time()
                    self.save()
                    return

    def fire(self, entry):
        """attempt to start a due run using fire_callback. the callback
        returns True if the run started, False if it could not (oven busy,
        anchor firing not finished, profile missing, etc). a plain run
        that cannot fire is marked skipped; a chained run waits and is
        retried on the next poll. a callback that returns a string gives
        up on the run for good, chained or not: the string is the reason."""
        started = False
        if self.fire_callback:
            try:
                started = self.fire_callback(entry) or False
            except Exception as e:
                log.error("error firing schedule %s: %s" % (entry["id"], e))
        else:
            log.error("no fire_callback set, not firing schedule %s" % entry["id"])
        if isinstance(started, str):
            self.skip(entry, started)
        elif started:
            self.mark_fired(entry, fired=True, status="fired")
        elif entry.get("chain_after"):
            self.mark_waiting(entry)
        else:
            self.skip(entry, "it could not be started when its time arrived")

    def skip(self, entry, reason):
        """give up on a scheduled run for good: mark it skipped and raise
        scheduled_run_missed so someone knows it did not happen"""
        log.error("schedule %s (%s) skipped: %s" % (entry.get("id"), entry.get("profile"), reason))
        self.mark_fired(entry, fired=True, status="skipped")
        if self.alert_emit:
            try:
                self.alert_emit(
                    "scheduled_run_missed",
                    context={
                        "profile": entry.get("profile"),
                        "schedule_id": entry.get("id"),
                        "start_time": entry.get("start_time"),
                        "reason": reason,
                    },
                )
            except Exception as e:
                log.error("could not emit scheduled_run_missed: %s" % e)

    def fire_due(self):
        """attempt to fire every scheduled run whose time has arrived"""
        for entry in self.pending():
            self.fire(entry)

    def run(self):
        """background loop that fires due runs. call this from a greenlet
        or thread. NOTE: uses a blocking time.sleep so it is only safe in
        a dedicated thread, not inside a gevent hub. the kiln-controller
        drives the scheduler with a yielding ticker instead (see
        kiln-controller.py)."""
        log.info("scheduler started, checking every %d seconds" % self.poll_interval)
        while True:
            try:
                self.fire_due()
            except Exception as e:
                log.error("scheduler error: %s" % e)
            time.sleep(self.poll_interval)
