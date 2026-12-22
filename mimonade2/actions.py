"""Rig actions with safety checks, per-rig locking, budgets and an audit trail.

Every action - from the API, Telegram, a schedule, the L1 engine or the L2 AI -
goes through Actions.run(), so the same guards apply to all of them.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from .collectors import ssh, tasmota
from .config import Rig
from .util import HttpError, log, ping

AUTO_SOURCES = ("autoheal", "ai")
# sources that must not touch a rig in maintenance mode (manual api/telegram/cli still can)
MAINT_BLOCKED = AUTO_SOURCES + ("schedule",)
# budget key for each automatic action
BUDGET_KEY = {"miner_restart": "miner_restart", "soft_reboot": "soft_reboot",
              "power_cycle": "power_cycle", "power_on": "power_cycle"}
# user-facing verbs -> internal action
VERBS = {
    "start": "start", "rigstart": "start", "stop": "stop", "rigstop": "stop",
    "restart": "power_cycle", "rigres": "power_cycle", "hard_restart": "power_cycle",
    "power_cycle": "power_cycle", "softres": "soft_reboot", "soft_reboot": "soft_reboot",
    "reboot": "soft_reboot", "miner_restart": "miner_restart", "power_on": "power_on",
    "power_off": "power_off", "shutdown": "shutdown", "setzero": "reset_energy",
    "reset_energy": "reset_energy",
}
ALL_ACTIONS = ("start", "stop", "power_cycle", "soft_reboot", "miner_restart", "power_on",
               "power_off", "shutdown", "reset_energy")


@dataclass
class ActionResult:
    ok: bool
    rig: str
    action: str
    detail: str
    mode: str = "on"
    action_id: int | None = None
    started: bool = False      # True when running in background


def day_start(ts: float | None = None) -> float:
    t = time.localtime(ts or time.time())
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


class Actions:
    def __init__(self, app):
        self.app = app
        self._locks: dict[str, threading.Lock] = {}
        self._glock = threading.Lock()

    @property
    def cfg(self):
        return self.app.cfg

    def _lock(self, rig: str) -> threading.Lock:
        with self._glock:
            return self._locks.setdefault(rig, threading.Lock())

    def busy(self, rig: str) -> bool:
        return self._lock(rig).locked()

    # ---- intent / grace -------------------------------------------------
    def desired_on(self, rig: str) -> bool:
        return bool(self.app.store.get(f"desired:{rig}", True))

    def set_desired(self, rig: str, on: bool):
        self.app.store.set(f"desired:{rig}", bool(on))

    def boot_until(self, rig: str) -> float:
        return float(self.app.store.get(f"boot_until:{rig}", 0) or 0)

    def _grace(self, rig: str):
        self.app.store.set(f"boot_until:{rig}", time.time() + float(self.cfg.autoheal["boot_grace_s"]))

    # ---- maintenance: monitored only, never acted on automatically ----------
    def maintenance(self, rig: str) -> dict | None:
        """{"since", "until" (0 = until turned off), "reason"} while the rig is in maintenance, else None."""
        m = self.app.store.get(f"maint:{rig}")
        if not m:
            return None
        if m.get("until") and float(m["until"]) <= time.time():
            return None      # expired; the engine announces and clears it on its next tick
        return m

    def in_maintenance(self, rig: str) -> bool:
        return self.maintenance(rig) is not None

    def set_maintenance(self, rig: str, on: bool, minutes: float | None = None, reason: str = "",
                        by: str = "") -> bool:
        """Returns True if the state changed."""
        cur = self.maintenance(rig)
        was = self.app.store.get(f"maint:{rig}") is not None
        if on:
            now = time.time()
            self.app.store.set(f"maint:{rig}", {"since": cur["since"] if cur else now, "until": now + minutes * 60 if minutes else 0,
                                                "reason": reason, "by": by})
            until = f" for {minutes:g} min" if minutes else " until turned off"
            self.app.store.add_event(rig, "info", "maintenance",
                                     f"maintenance mode ON{until} ({by or 'manual'})" + (f": {reason}" if reason else ""))
        else:
            if not was:
                return False
            self.app.store.delete(f"maint:{rig}")
            # whatever the technician did last (reboot, swap a GPU...) gets the normal boot grace
            self._grace(rig)
            self.app.store.add_event(rig, "info", "maintenance", f"maintenance mode OFF ({by or 'manual'}): "
                                     "auto-heal resumes after the boot grace period")
        return on or was

    # ---- capability / budget ---------------------------------------------
    def channel(self, rig: Rig, action: str) -> str | None:
        """How a soft action would be delivered: 'ssh', 'hive' or None."""
        if action in ("miner_restart", "soft_reboot", "shutdown"):
            if rig.ssh and rig.ip:
                return "ssh"
            hive = self.app.hive
            if hive and hive.enabled and rig.has_hive and self.cfg.hive.get("use_for_commands", True):
                return "hive"
            return None
        if action in ("power_on", "power_off", "power_cycle", "reset_energy"):
            return "tasmota" if rig.has_plug else None
        return "internal"

    def budget_since(self, rig: str) -> float:
        """Automatic actions are counted from local midnight, or from the last manual refill today."""
        try:
            reset = float(self.app.store.get(f"budget_reset:{rig}", 0) or 0)
        except (TypeError, ValueError):
            reset = 0.0
        return max(day_start(), reset)

    def budget_limit(self, action: str) -> int | None:
        key = BUDGET_KEY.get(action)
        return int(self.cfg.autoheal["budget"].get(key, 0)) if key else None

    def budget_left(self, rig: str, action: str) -> int | None:
        key = BUDGET_KEY.get(action)
        if not key:
            return None
        limit = self.budget_limit(action)
        since = self.budget_since(rig)
        used = 0
        for a, k in BUDGET_KEY.items():
            if k == key:
                used += self.app.store.count_actions(rig, a, since)
        return max(0, limit - used)

    def reset_budget(self, rig: str, by: str = "") -> dict:
        """Refill the rig's daily auto-heal budget: actions before now no longer count (the audit trail stays)."""
        before = {a: self.budget_left(rig, a) for a in ("miner_restart", "soft_reboot", "power_cycle")}
        self.app.store.set(f"budget_reset:{rig}", time.time())
        self.app.store.add_event(rig, "info", "budget",
                                 "auto-heal budget refilled (%s), was: miner %s · soft %s · hard %s"
                                 % (by or "manual", before["miner_restart"], before["soft_reboot"], before["power_cycle"]))
        return {a: self.budget_left(rig, a) for a in before}

    def can(self, rig: Rig, action: str, source: str) -> tuple[bool, str]:
        if action not in ALL_ACTIONS:
            return False, f"unknown action {action}"
        if action in ("power_cycle", "soft_reboot", "miner_restart", "shutdown", "power_on",
                      "power_off") and self.channel(rig, action) is None:
            return False, f"no channel for {action} (configure tasmota/ssh/hive)"
        if self.busy(rig.name):
            return False, "another action is running on this rig"
        if source in MAINT_BLOCKED and self.in_maintenance(rig.name):
            return False, "rig is in maintenance mode (monitoring only)"
        if source in AUTO_SOURCES:
            if rig.protected or not rig.autoheal:
                return False, "rig is protected / excluded from auto-heal"
            if rig.autoheal_actions is not None and action not in rig.autoheal_actions:
                return False, f"{action} is not allowed automatically on this rig (autoheal_actions)"
            left = self.budget_left(rig.name, action)
            if left is not None and left <= 0:
                return False, f"daily budget for {BUDGET_KEY[action]} exhausted"
        return True, ""

    # ---- execution -----------------------------------------------------
    def run(self, rig_name: str, action: str, source: str, level: str = "manual",
            incident: str | None = None, background: bool = True, reason: str = "") -> ActionResult:
        action = VERBS.get(action, action)
        rig = self.cfg.rig(rig_name)
        if rig is None:
            return ActionResult(False, rig_name, action, "unknown rig", mode="refused")
        ok, why = self.can(rig, action, source)
        mode = self.cfg.autoheal["mode"] if source in AUTO_SOURCES else "on"
        if not ok:
            self.app.store.add_action(rig.name, action, source, level, "refused", False, why, incident)
            return ActionResult(False, rig.name, action, why, mode="refused")
        if mode == "off" and source in AUTO_SOURCES:
            return ActionResult(False, rig.name, action, "auto-heal is off", mode="refused")
        if mode == "dry_run":
            aid = self.app.store.add_action(rig.name, action, source, level, "dry_run", True,
                                            f"dry-run: would {action}. {reason}".strip(), incident)
            log.info("[dry-run] %s %s (%s)", rig.name, action, source)
            return ActionResult(True, rig.name, action, f"dry-run: would {action}", mode="dry_run",
                                action_id=aid)
        aid = self.app.store.add_action(rig.name, action, source, level, "on", None,
                                        f"started. {reason}".strip(), incident)
        lock = self._lock(rig.name)
        if not lock.acquire(blocking=False):
            self.app.store.finish_action(aid, False, "busy")
            return ActionResult(False, rig.name, action, "busy", action_id=aid)

        def work():
            try:
                ok2, detail = self._execute(rig, action)
            except Exception as e:  # noqa: BLE001
                log.exception("action %s on %s crashed", action, rig.name)
                ok2, detail = False, f"error: {e}"
            finally:
                lock.release()
            self.app.store.finish_action(aid, ok2, detail)
            self.app.on_action_done(rig.name, action, source, ok2, detail)
            return ok2, detail

        if background:
            threading.Thread(target=work, name=f"act-{rig.name}", daemon=True).start()
            return ActionResult(True, rig.name, action, "started", action_id=aid, started=True)
        ok2, detail = work()
        return ActionResult(ok2, rig.name, action, detail, action_id=aid)

    # -- primitives --
    def _plug(self, rig: Rig, on: bool) -> tuple[bool, str]:
        t = float(self.cfg.poll["timeout_s"]) + 2
        for attempt in range(3):
            try:
                state = tasmota.set_power(rig.tasmota_ip, on, t, rig.tasmota_user, rig.tasmota_password)
                if state == on:
                    return True, f"relay {'ON' if on else 'OFF'}"
            except HttpError as e:
                err = str(e)
                log.warning("tasmota %s %s attempt %d: %s", rig.name, on, attempt + 1, err)
            time.sleep(2)
        return False, f"relay did not switch {'ON' if on else 'OFF'}"

    def _soft(self, rig: Rig, action: str) -> tuple[bool, str]:
        ch = self.channel(rig, action)
        if ch == "ssh":
            cmd = rig.ssh_commands.get(action) or self.cfg.ssh["commands"][action]
            ok, out = ssh.run(rig.ssh_user, rig.ip, rig.ssh_port, cmd, self.cfg.ssh["options"], timeout=60)
            if ok or action != "miner_restart":
                return ok or action in ("soft_reboot", "shutdown"), f"ssh: {out[-200:]}"
            # fall through to Hive for miner restart if ssh failed
            if not (self.app.hive and rig.has_hive):
                return False, f"ssh: {out[-200:]}"
        hive = self.app.hive
        if hive and rig.has_hive:
            fn = {"miner_restart": hive.miner_restart, "soft_reboot": hive.reboot,
                  "shutdown": hive.shutdown}[action]
            try:
                fn(rig.hive_farm_id, rig.hive_worker_id)
                return True, f"hive: {action} sent"
            except HttpError as e:
                return False, f"hive: {e}"
        return False, "no channel"

    def _reachable(self, rig: Rig) -> bool:
        st = self.app.poller.states.get(rig.name)
        if st and st.miner and st.miner.ok:
            return True
        return bool(rig.ip) and ping(rig.ip)

    def _execute(self, rig: Rig, action: str) -> tuple[bool, str]:
        ah = self.cfg.autoheal
        if action == "miner_restart":
            ok, d = self._soft(rig, "miner_restart")
            if ok:
                self.app.store.set(f"boot_until:{rig.name}", time.time() + 180)
            return ok, d
        if action == "soft_reboot":
            ok, d = self._soft(rig, "soft_reboot")
            if ok:
                self._grace(rig.name)
            return ok, d
        if action == "shutdown":
            return self._soft(rig, "shutdown")
        if action == "power_on":
            ok, d = self._plug(rig, True)
            if ok:
                self._grace(rig.name)
            return ok, d
        if action == "power_off":
            return self._plug(rig, False)
        if action == "reset_energy":
            try:
                tasmota.reset_energy(rig.tasmota_ip, 5, rig.tasmota_user, rig.tasmota_password)
                return True, "energy counters reset"
            except HttpError as e:
                return False, str(e)
        if action == "power_cycle":
            steps = []
            if self._reachable(rig) and self.channel(rig, "shutdown"):
                ok, d = self._soft(rig, "shutdown")
                steps.append(f"shutdown: {d}")
                if ok:
                    time.sleep(float(ah["shutdown_wait_s"]))
            ok, d = self._plug(rig, False)
            steps.append(d)
            if not ok:
                return False, "; ".join(steps)
            time.sleep(float(ah["power_off_s"]))
            ok, d = self._plug(rig, True)
            steps.append(d)
            if ok:
                self._grace(rig.name)
            return ok, "; ".join(steps)
        if action == "start":
            self.set_desired(rig.name, True)
            self.app.store.delete(f"mute:{rig.name}")
            if not rig.has_plug:
                return True, "marked as wanted ON (no plug configured)"
            ok, d = self._plug(rig, True)
            if ok:
                self._grace(rig.name)
            return ok, d
        if action == "stop":
            # same safety guard as hash_manager: never soft-stop a rig whose plug we cannot reach,
            # otherwise it could not be powered back on remotely.
            if rig.has_plug:
                st = tasmota.status(rig.tasmota_ip, 5, rig.tasmota_user, rig.tasmota_password)
                if not st.ok:
                    return False, "plug unreachable - refusing to stop (could not power it back on)"
            self.set_desired(rig.name, False)
            steps = []
            if self._reachable(rig) and self.channel(rig, "shutdown"):
                ok, d = self._soft(rig, "shutdown")
                steps.append(f"shutdown: {d}")
                if ok and rig.has_plug:
                    time.sleep(20)
            if rig.has_plug:
                ok, d = self._plug(rig, False)
                steps.append(d)
                return ok, "; ".join(steps)
            return bool(steps), "; ".join(steps) or "no plug and no soft channel"
        return False, f"unknown action {action}"
