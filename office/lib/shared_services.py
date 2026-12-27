"""The local services that shared tools need. Office starts one when a run needs it, and stops it once nobody has for a while.

One that the user starts in the App stays until they stop it. One that something else started is never touched.
"""
import json
import sqlite3
import threading
from functools import partial

from delivery.process_observer import births
from lib import shared_runs
from storage import StorageError

KEY = "shared_tool.service:"    # What Office started, by the address that says whether it runs. Outlives a restart of Office.


class Services:
    def __init__(self, core, runs, log):
        """`runs()` gives the runs of shared tools; each knows the service it needs."""
        self.core, self.runs, self.log = core, runs, log
        self.logs = core.home / "shared-resources" / "service-logs"
        self.lock, self.timers, self.failed, self.closed = threading.Lock(), {}, {}, False

    # ---- what there is
    def ours(self):
        """{check: record} of the services Office started that still run."""
        with self.core._txn(read_only=True) as conn:
            found = {row["k"].removeprefix(KEY): json.loads(row["v"]) for row in conn.execute("SELECT k, v FROM meta WHERE k GLOB ?", (KEY + "*",))}
        born = births(one["pid"] for one in found.values()) or {}
        # Preview 6.2 wrote down only the process, which led its own group.
        return {check: {"group": one["pid"], "keep": False, "service": None, **one} for check, one in found.items()
                if born.get(one["pid"]) == one["birth"]}

    def _write(self, check, record):
        with self.core._txn() as conn:
            conn.execute("DELETE FROM meta WHERE k=?", (KEY + check,))
            if record:
                conn.execute("INSERT INTO meta(k,v) VALUES(?,?)", (KEY + check, json.dumps(record, ensure_ascii=False)))

    def _keep(self, service, record):
        """One that something else runs is only on loan for a run; once the user starts it, it is no longer Office's."""
        self._write(service["check"], None if record["keep"] and service.get("stop") else record)

    def using(self, check, but=None):
        return [run for run in self.runs() if run.service == check and run is not but and run.ended is None and not run.stop.is_set()]

    def shown(self, service, mine):
        """One service as the App shows it."""
        check, state = service["check"], shared_runs.service_state(service["check"], 1)
        waiting = self.using(check)
        if state != "up":
            state = "starting" if waiting or state == "wait" else "down"
        pids = shared_runs.members(mine["group"]) if mine and mine["group"] else shared_runs.listeners(check) if state != "down" else []
        failed = self.failed.get(check) if state == "down" else None
        return {"state": state, "memory": shared_runs.memory(pids or []), "in_use": state == "up" and bool(waiting),
                "can_stop": bool(mine or state == "starting" and waiting or state != "down" and service.get("stop")), "ours": bool(mine),
                "idle_minutes": shared_runs.IDLE // 60 if mine and not mine["keep"] else None,
                "error": failed and failed.zh, "error_en": failed and failed.en}

    # ---- on
    def started(self, service, keep, process):
        self.failed.pop(service["check"], None)
        self._keep(service, {**process, "keep": keep, "service": service})

    def start(self, tool, run):
        """The user starts it, and it stays."""
        service = tool["service"]
        self.failed.pop(service["check"], None)
        try:
            fresh = shared_runs.bring_up(tool["name"], service, self.logs, run.stop, partial(self.started, service, True))
        except shared_runs.Failed as exc:
            if not run.stop.is_set():
                self.failed[service["check"]] = exc
            return
        if not fresh:                               # A run had it started just before.
            with shared_runs.holding(service["check"]):
                if mine := self.ours().get(service["check"]):
                    self._keep(service, {**mine, "keep": True})

    # ---- off
    def _end(self, check, service=None):
        """Call it holding the service. `service` says how to stop one that Office did not start."""
        mine = self.ours().get(check)
        service = mine["service"] if mine else service
        if service and service.get("stop") and (mine or shared_runs.service_state(check) != "down"):
            shared_runs.hand_back(service)
        if mine and mine["group"]:
            shared_runs.end(mine)
        self._write(check, None)

    def stop(self, check, service=None):
        """Whatever is running on it ends too. Raises `shared_runs.Failed`."""
        for run in self.using(check):
            run.stop.set()
        with shared_runs.holding(check):
            self._end(check, service)

    def outdated(self, service, but):
        """It runs with another command than the one being registered: end it, so that the new one is tried."""
        check = service["check"]
        with shared_runs.holding(check):
            mine = self.ours().get(check)
            if mine and mine["service"] != service and not self.using(check, but):
                self._end(check)

    def keep_only(self, needed, but=None):
        """Stop what no tool needs any more."""
        for check in self.ours().keys() - needed:
            if not self.using(check, but):
                try:
                    self.stop(check)
                except shared_runs.Failed as exc:
                    self.log(f"service not stopped {check}: {exc.en}")

    # ---- nobody uses it
    def later(self, check):
        """A run just ended: look again when nobody has used the service for a while."""
        with self.lock:
            if timer := self.timers.pop(check, None):
                timer.cancel()
            if self.closed:
                return
            timer = self.timers[check] = threading.Timer(shared_runs.IDLE, self._idle, (check,))
            timer.daemon = True
            timer.start()

    def _idle(self, check):
        try:
            with shared_runs.holding(check):        # A run that comes now waits, and starts it again.
                mine = self.ours().get(check)
                if not mine or mine["keep"]:
                    return
                if not self.using(check) and not shared_runs.connected(check):
                    self._end(check)
                    return
        except (self.core.CoreError, StorageError, sqlite3.Error, OSError, shared_runs.Failed) as exc:
            self.log(f"idle service not stopped {check}: {exc}")
        self.later(check)

    # ---- with Office
    def recover(self):
        for check in self.ours():
            self.later(check)

    def close(self):
        """The services stay; Office finds them again when it is back."""
        with self.lock:
            self.closed = True
            for timer in self.timers.values():
                timer.cancel()
