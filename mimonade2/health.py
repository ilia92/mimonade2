"""Health classification and the escalation ladder.

L1  deterministic rules: debounce -> least-invasive working fix -> wait -> next
L2  AI agent (optional) with the same guarded tools and the same budget
L3  the owner, via Telegram, with action buttons
"""

from __future__ import annotations

import threading
import time
import uuid

from .config import Rig
from .poller import RigState
from .util import fmt_duration, fmt_hash, log

OK, DEGRADED, MINER_DOWN, HUNG, NO_POWER, RELAY_OFF, OFF_INTENDED, BOOTING, UNKNOWN = (
    "ok", "degraded", "miner_down", "hung", "no_power", "relay_off", "off_intended", "booting", "unknown")
CONDITIONS = (OK, DEGRADED, MINER_DOWN, HUNG, NO_POWER, RELAY_OFF, OFF_INTENDED, BOOTING, UNKNOWN)
PROBLEMS = (DEGRADED, MINER_DOWN, HUNG, NO_POWER, RELAY_OFF)
HEALTHY = (OK, OFF_INTENDED)
# legacy mimonade is_issue: 0 ok, 1 degraded, 2 down
LEGACY_ISSUE = {OK: 0, OFF_INTENDED: 0, BOOTING: 0, UNKNOWN: 0, DEGRADED: 1,
                MINER_DOWN: 2, HUNG: 2, NO_POWER: 2, RELAY_OFF: 2}
ICON = {OK: "🟢", DEGRADED: "🟡", MINER_DOWN: "🔴", HUNG: "🔴", NO_POWER: "⚫", RELAY_OFF: "⚪",
        OFF_INTENDED: "⏸", BOOTING: "🔄", UNKNOWN: "❔"}


def classify(rig: Rig, st: RigState, desired_on: bool, boot_until: float, ah: dict,
             now: float | None = None) -> tuple[str, str]:
    """Pure function: current raw condition + human detail for one rig."""
    now = now or time.time()
    plug = st.plug if st.plug and st.plug.ok else None
    hashing = st.hashrate is not None and st.hashrate > 0

    if not desired_on:
        return OFF_INTENDED, "stopped on purpose"
    if plug and plug.relay is False:
        return RELAY_OFF, "plug relay is OFF but the rig should be running"
    if plug and plug.relay and plug.power is not None and plug.power < float(ah["no_power_w"]) and not hashing:
        return NO_POWER, f"relay ON but only {plug.power:.0f} W drawn (rig off / PSU fault)"
    if rig.target_hash == 0:    # power-only rig (the old "0 hash" feature)
        if plug or st.reachable:
            return OK, "power-only"
        return UNKNOWN, "plug unreachable"

    target = st.target
    if hashing:
        if target and st.hashrate < target * (1 - float(ah["degraded_pct"]) / 100):
            loss = 100 * (1 - st.hashrate / target)
            return DEGRADED, f"{fmt_hash(st.hashrate)} of {fmt_hash(target)} (-{loss:.0f}%)"
        return OK, fmt_hash(st.hashrate)

    if now < boot_until:
        return BOOTING, "recently (re)started - grace period"
    if st.miner is not None and st.miner.ok:
        return MINER_DOWN, "miner API answers but hashrate is 0"
    if st.miner is None and st.hash_source == "":
        # no local miner API configured: rely on Hive
        if st.hive is None:
            return UNKNOWN, "no data source (Hive unreachable?)"
        return (MINER_DOWN, "Hive: online, no hashrate") if st.hive.get("online") else (HUNG, "Hive: offline")
    if st.reachable:
        return MINER_DOWN, "host answers but the miner API does not"
    if st.reachable is None:
        return UNKNOWN, "miner API down and reachability unknown"
    if plug and plug.power is not None:
        return HUNG, f"not reachable, drawing {plug.power:.0f} W"
    return HUNG, "not reachable"


def host_answers(st: RigState) -> bool:
    """The rig's OS is up (ping or miner API answers), so a soft restart can reach it."""
    return bool(st.reachable) or (st.miner is not None and st.miner.ok)


def degraded_loss(st: RigState) -> float:
    if not st.target or st.hashrate is None:
        return 0.0
    return max(0.0, 100 * (1 - st.hashrate / st.target))


class Engine:
    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()
        self.incidents: dict[str, dict] = {}
        for k in app.store.keys("incident:"):
            inc = app.store.get(k)
            if inc:
                self.incidents[inc["rig"]] = inc
        self.hold_reason = ""
        self._mass_notified = False
        self._last_power_ts = 0.0   # last automatic power_on / power_cycle (fleet-wide stagger)

    @property
    def ah(self):
        return self.app.cfg.autoheal

    def _save(self, inc: dict):
        self.app.store.set(f"incident:{inc['rig']}", inc)

    def muted(self, rig: str) -> bool:
        return float(self.app.store.get(f"mute:{rig}", 0) or 0) > time.time()

    def mute(self, rig: str, seconds: float):
        self.app.store.set(f"mute:{rig}", time.time() + seconds)

    def unmute(self, rig: str):
        self.app.store.delete(f"mute:{rig}")

    # ------------------------------------------------------------------
    def tick(self):
        """Classify every rig, then advance incidents. Called after each poll cycle."""
        app = self.app
        now = time.time()
        states = app.poller.snapshot()
        self._expire_maintenance(now)
        recovering = self._power_outage(states, now)
        confirmed: dict[str, RigState] = {}
        debounce = int(self.ah["debounce_polls"])
        min_s = float(self.ah["min_problem_s"])
        for rig in app.cfg.rigs:
            st = states.get(rig.name)
            if not st:
                continue
            if app.store.get(f"desired:{rig.name}") is None:
                self._init_desired(rig, st)
            cond, detail = classify(rig, st, app.actions.desired_on(rig.name),
                                    app.actions.boot_until(rig.name), self.ah, now)
            with app.poller.lock:
                if cond != st.condition:
                    st.condition, st.condition_since, st.streak = cond, now, 1
                else:
                    st.streak += 1
                st.detail = detail
            if cond in PROBLEMS and st.streak >= debounce and now - st.condition_since >= min_s:
                confirmed[rig.name] = st

        # rigs in maintenance are expected to go up and down: they say nothing about an outage
        maint = {r.name for r in app.cfg.rigs if app.actions.in_maintenance(r.name)}
        monitored = [r for r in app.active_rigs() if app.actions.desired_on(r.name) and r.name not in maint]
        self.hold_reason = "" if recovering else self._mass_hold(
            {k: v for k, v in confirmed.items() if k not in maint}, monitored, states)
        pool_hold = self._pool_outage(confirmed)

        for rig in app.cfg.rigs:
            st = states.get(rig.name)
            if not st:
                continue
            with self.lock:
                inc = self.incidents.get(rig.name)
                if st.condition in HEALTHY:
                    if inc:
                        self._resolve(rig, st, inc)
                    continue
                if rig.name in confirmed:
                    if not inc:
                        inc = self._open(rig, st)
                    elif inc["cond"] != st.condition:
                        inc["history"].append(st.condition)
                        inc["cond"] = st.condition
                    # relay OFF while the plug answers: mains is back, switching it on is always safe
                    hold = "" if st.condition == RELAY_OFF else self.hold_reason or pool_hold.get(rig.name, "")
                    self._advance(rig, st, inc, hold)
                    self._save(inc)

        if self.hold_reason and not self._mass_notified:
            self._mass_notified = True
            app.escalate(None, f"🚨 Fleet-wide problem: {self.hold_reason}. Auto-restarts are paused "
                               f"(likely network/power/pool outage).", buttons=None)
        elif not self.hold_reason:
            self._mass_notified = False

    def _expire_maintenance(self, now: float):
        for k in self.app.store.keys("maint:"):
            m = self.app.store.get(k) or {}
            if m.get("until") and float(m["until"]) <= now:
                rig = k.split(":", 1)[1]
                self.app.actions.set_maintenance(rig, False, by="expired")
                self.app.notify(f"🛠 <b>{rig}</b> maintenance window ended – auto-heal resumes")

    def _init_desired(self, rig: Rig, st: RigState):
        """First time we see a rig: anything not running is treated as stopped on purpose,
        so installing mimonade2 never powers up rigs that were deliberately switched off."""
        plug = st.plug if st.plug and st.plug.ok else None
        hashing = bool(st.hashrate)
        if plug is None and not hashing and st.miner is not None and not st.miner.ok and st.reachable is None:
            return  # no information yet - decide on a later poll
        running = hashing or (plug is not None and plug.relay and (plug.power or 0) >= float(self.ah["no_power_w"]))
        if plug is None and st.reachable:
            running = True
        self.app.actions.set_desired(rig.name, bool(running))
        if not running:
            self.app.store.add_event(rig.name, "info", "init", "not running at first sight: treated as stopped "
                                     "on purpose (use start to bring it under management)")
            self.app.notify(f"ℹ️ <b>{rig.name}</b> is not running at first sight – treated as stopped on purpose. "
                            f"Use /rigstart {rig.name} to manage it again.")

    def _power_outage(self, states: dict, now: float) -> bool:
        """Several plugs freshly booted with "Power On" => the mains went away and came back.
        Announce it once, give the rigs their boot grace, and return True while in the recovery window."""
        ah = self.ah
        window = float(ah["power_outage_window_s"])
        booted = {}
        for name, st in states.items():
            p = st.plug if st.plug and st.plug.ok else None
            if p and p.uptime_s is not None and p.uptime_s < window and "power" in p.restart_reason.lower():
                booted[name] = now - p.uptime_s
        last = float(self.app.store.get("power_outage_at", 0) or 0)
        if len(booted) >= max(1, int(ah["power_outage_min_plugs"])) and min(booted.values()) - last > window:
            at = min(booted.values())
            last = at
            self.app.store.set("power_outage_at", at)
            for name, t in booted.items():
                grace = t + float(ah["boot_grace_s"])
                if grace > self.app.actions.boot_until(name):
                    self.app.store.set(f"boot_until:{name}", grace)
            wake = [r.name for r in self.app.active_rigs() if self.app.actions.desired_on(r.name)
                    and not self.app.actions.in_maintenance(r.name)]
            mode = "" if ah["mode"] == "on" else f" (auto-heal is {ah['mode']}: nothing will be switched)"
            self.app.store.add_event(None, "warning", "power_outage", f"{len(booted)} plugs restarted after "
                                     f"a mains outage {fmt_duration(now - at)} ago")
            self.app.notify(f"⚡ Power outage: {len(booted)} plugs restarted {fmt_duration(now - at)} ago "
                            f"({', '.join(sorted(booted))}). Waking the rigs that should run: "
                            f"{', '.join(wake) or 'none'}{mode}.")
        return bool(last) and now - last < float(ah["outage_recovery_s"])

    def _mass_hold(self, confirmed: dict, monitored: list, states: dict) -> str:
        n = len(monitored)
        # a rig that is just switched off is not a sign of an external outage
        bad = [s for s in confirmed.values() if s.condition not in (DEGRADED, RELAY_OFF)]
        hashing = [r.name for r in monitored if (states.get(r.name) and states[r.name].hashrate or 0) > 0]
        if hashing and self.ah["mass_event_unless_hashing"]:
            bad = []   # someone still hashes: power, network and pool are up, so heal the rest
        if n and len(bad) >= max(int(self.ah["mass_event_min_rigs"]), float(self.ah["mass_event_fraction"]) * n):
            return f"{len(bad)}/{n} rigs down at once"
        by_phase: dict[str, list] = {}
        for r in monitored:
            if r.phase:
                by_phase.setdefault(r.phase, []).append(r.name)
        for phase, names in by_phase.items():
            if len(names) >= 2 and all(confirmed.get(x) and confirmed[x].condition == NO_POWER for x in names):
                return f"all rigs on phase {phase} have no power"
        return ""

    def _pool_outage(self, confirmed: dict) -> dict[str, str]:
        """Rigs whose miner runs but hashes 0, grouped by pool: likely a pool problem, not a rig problem."""
        groups: dict[str, list] = {}
        for name, st in confirmed.items():
            if st.condition == MINER_DOWN and st.miner and st.miner.ok and st.pool:
                groups.setdefault(st.pool.split(":")[0], []).append(name)
        out = {}
        for pool, names in groups.items():
            if len(names) >= int(self.ah["pool_outage_min_rigs"]):
                for n in names:
                    out[n] = f"pool {pool} looks down ({len(names)} rigs at 0 hash)"
        return out

    # ------------------------------------------------------------------
    def _open(self, rig: Rig, st: RigState) -> dict:
        inc = {"id": uuid.uuid4().hex[:8], "rig": rig.name, "cond": st.condition, "history": [st.condition],
               "opened": time.time(), "steps": [], "last_action_ts": 0, "last_action": "",
               "level": "L1", "notified": 0, "escalated": 0, "escalated_ts": 0, "acked": False,
               "ai_rounds": 0, "ai_running": False, "ai_actions": 0, "notes": []}
        self.incidents[rig.name] = inc
        self.app.store.add_event(rig.name, "warning", "incident_open", f"{st.condition}: {st.detail}",
                                 {"incident": inc["id"]})
        if not self.muted(rig.name):
            inc["notified"] = 1
            maint = " 🛠 (maintenance: monitoring only, no auto-heal)" if self.app.actions.in_maintenance(rig.name) else ""
            self.app.notify(f"{ICON.get(st.condition, '')} <b>{rig.name}</b> {st.condition.upper()} – "
                            f"{st.detail} (since {fmt_duration(time.time() - st.condition_since)}){maint}")
        return inc

    def _resolve(self, rig: Rig, st: RigState, inc: dict):
        dur = fmt_duration(time.time() - inc["opened"])
        steps = ", ".join(inc["steps"]) or "none"
        self.app.store.add_event(rig.name, "info", "incident_resolved",
                                 f"recovered after {dur}; actions: {steps}", {"incident": inc["id"]})
        if inc.get("notified") and not self.muted(rig.name):
            self.app.notify(f"✅ <b>{rig.name}</b> back to {st.condition.upper()} after {dur} (actions: {steps})")
        self.incidents.pop(rig.name, None)
        self.app.store.delete(f"incident:{rig.name}")

    def _ladder_key(self, rig: Rig, st: RigState, inc: dict) -> str | None:
        c = st.condition
        if c == DEGRADED:
            loss = degraded_loss(st)
            minor = loss < float(self.ah["degraded_action_pct"])
            if minor and not (self.ah["ladders"].get("degraded_minor") and host_answers(st)):
                return None      # small loss on a host we cannot reach softly: notify only
            # wait only before the first step; afterwards the wait_after windows pace the ladder
            # (a restart briefly shows BOOTING, which would otherwise restart this clock every step)
            after = float(self.ah["degraded_minor_after_s" if minor else "degraded_action_after_s"])
            if not inc["steps"] and time.time() - st.condition_since < after:
                return "wait"
            # small loss: gentlest first (miner restart, reboot) before any power cycle
            return "degraded_minor" if minor else "degraded"
        return c

    def _advance(self, rig: Rig, st: RigState, inc: dict, hold: str):
        app, now = self.app, time.time()
        if inc.get("ai_running"):
            return
        if app.actions.in_maintenance(rig.name):
            return   # monitoring only: no L1/L2 action and no L3 escalation while someone works on it
        # still inside the recovery window of the previous step?
        if inc["last_action"]:
            wait = float(self.ah["wait_after"].get(inc["last_action"], 600))
            if now - inc["last_action_ts"] < wait:
                return
        last = app.store.last_action(rig.name)
        if last and last["source"] not in ("autoheal", "ai") and now - last["ts"] < float(self.ah["cooldown_s"]):
            return   # someone acted manually just now - give it time
        if app.actions.busy(rig.name):
            return

        mode = self.ah["mode"]
        blocked = hold or ("muted" if self.muted(rig.name) else "") or \
            ("auto-heal is off" if mode == "off" else "") or \
            ("rig is protected / excluded from auto-heal" if (rig.protected or not rig.autoheal) else "")
        key = self._ladder_key(rig, st, inc)
        if key == "wait":
            return
        if key is None:
            # minor degradation: one notice (already sent on open), no action, no escalation
            return
        if blocked:
            if key == "degraded_minor":
                return   # a small dip is not worth a page just because auto-heal may not act
            if blocked != "muted":
                self._escalate(rig, st, inc, f"auto-heal not attempted: {blocked}")
            return

        step = self._next_step(rig, inc, key)
        if step in ("power_on", "power_cycle"):
            # don't switch many rigs on at once (inrush on the breaker); the others go on later ticks
            if now - self._last_power_ts < float(self.ah["wake_stagger_s"]):
                return
            self._last_power_ts = now
        if step:
            res = app.actions.run(rig.name, step, source="autoheal", level="L1", incident=inc["id"],
                                  reason=f"{st.condition}: {st.detail}")
            if res.ok:
                inc["steps"].append(step)
                inc["last_action"], inc["last_action_ts"] = step, now
                left = app.actions.budget_left(rig.name, step)
                prefix = "🧪 [dry-run] would run" if res.mode == "dry_run" else "🔧 L1:"
                if not self.muted(rig.name):
                    app.notify(f"{prefix} <b>{step}</b> on <b>{rig.name}</b> ({st.condition}: {st.detail})"
                               + (f" – budget left today: {left}" if left is not None else ""))
            else:
                inc["notes"].append(f"{step} refused: {res.detail}")
                inc["steps"].append(f"{step}(refused)")
            return

        if key == "degraded_minor":
            if not inc["steps"]:
                return   # no soft channel / budget: nothing was tried, stay at the open notice
            # the whole ladder did not bring the hashrate back: likely hardware (a dead GPU/riser).
            # No AI round for a small loss - tell the owner.
            self._escalate(rig, st, inc, "restarts did not restore the hashrate (hardware? check the GPUs)")
            return

        # L1 exhausted -> L2 (AI) once, then L3
        if app.ai and app.ai.enabled and inc["ai_rounds"] < 1:
            inc["ai_rounds"] += 1
            inc["level"] = "L2"
            inc["ai_running"] = True
            self._save(inc)
            threading.Thread(target=self._run_ai, args=(rig, inc), daemon=True, name=f"ai-{rig.name}").start()
            return
        self._escalate(rig, st, inc, "automatic recovery exhausted")

    def _next_step(self, rig: Rig, inc: dict, key: str) -> str | None:
        ladder = list(self.ah["ladders"].get(key, []))
        done = {s.split("(")[0] for s in inc["steps"]}
        for step in ladder:
            if step in done:
                continue
            ok, why = self.app.actions.can(rig, step, "autoheal")
            if ok:
                return step
            if why and f"{step}: {why}" not in inc["notes"]:
                inc["notes"].append(f"{step}: {why}")
        return None

    def _run_ai(self, rig: Rig, inc: dict):
        try:
            summary, acted = self.app.ai.handle_incident(rig, inc)
        except Exception as e:  # noqa: BLE001
            log.exception("AI failed")
            summary, acted = f"AI error: {e}", False
        with self.lock:
            inc["ai_running"] = False
            inc["notes"].append(f"AI: {summary[:500]}")
            if acted:
                inc["last_action"] = inc["steps"][-1].split("(")[0] if inc["steps"] else "power_cycle"
                inc["last_action_ts"] = time.time()
            self._save(inc)
        self.app.store.add_event(rig.name, "info", "ai", summary[:2000], {"incident": inc["id"]})
        if not self.muted(rig.name):
            self.app.notify(f"🤖 L2 on <b>{rig.name}</b>: {summary[:1500]}")

    def _escalate(self, rig: Rig, st: RigState, inc: dict, why: str):
        if inc.get("acked") or self.muted(rig.name):
            return
        now = time.time()
        limit = int(self.app.cfg.telegram["alert_repeat_limit"])
        if inc["escalated"] >= limit:
            return
        if inc["escalated"] and now - inc["escalated_ts"] < float(self.app.cfg.telegram["escalation_repeat_s"]):
            return
        inc["level"] = "L3"
        inc["escalated"] += 1
        inc["escalated_ts"] = now
        notes = "\n".join(f"• {n}" for n in inc["notes"][-5:])
        text = (f"🆘 <b>{rig.name}</b> needs attention: {st.condition.upper()} – {st.detail}\n"
                f"Open for {fmt_duration(now - inc['opened'])}. {why}.\n"
                f"Tried: {', '.join(inc['steps']) or 'nothing'}" + (f"\n{notes}" if notes else ""))
        self.app.store.add_event(rig.name, "critical", "escalation", why, {"incident": inc["id"]})
        self.app.escalate(rig.name, text, buttons=[
            [("⚡ Power cycle", f"act:power_cycle:{rig.name}"), ("🔁 Soft reboot", f"act:soft_reboot:{rig.name}")],
            [("🔕 Mute 4h", f"mute:{rig.name}:14400"), ("✔ Ack", f"ack:{rig.name}")],
            [("🛠 Maintenance", f"maint:{rig.name}")],
        ])

    def ack(self, rig: str) -> bool:
        with self.lock:
            inc = self.incidents.get(rig)
            if not inc:
                return False
            inc["acked"] = True
            self._save(inc)
            return True

    def summary(self) -> list[dict]:
        with self.lock:
            return [dict(i) for i in self.incidents.values()]
