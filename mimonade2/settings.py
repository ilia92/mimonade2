"""Runtime-editable settings (web UI / API).

The config file stays the source of the defaults. Changes made from the UI are stored as
overrides in the state DB (``override:settings``), applied on top of the file at start-up
and after every reload, and take effect on the next poll - no restart. Resetting a setting
drops its override, so the config-file value applies again.

Secrets, network/listen options, rigs and the SSH commands are deliberately not editable here.
"""

from __future__ import annotations

import re

from .config import ACTIONS, MODES

STORE_KEY = "override:settings"

# (key, type, label, help, extra). Types: int, float, bool, str, enum, time, ladder.
# extra: unit, min, max, choices
_S = [
    # ---- auto-heal: detection
    ("autoheal.debounce_polls", "int", "Debounce polls",
     "A problem must be seen this many polls in a row before it counts.", {"min": 1, "max": 50}),
    ("autoheal.min_problem_s", "int", "Minimum problem duration",
     "…and it must last at least this long before any notice or action.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.degraded_pct", "float", "Degraded threshold",
     "This far below the target hashrate the rig counts as degraded.", {"unit": "%", "min": 0, "max": 100}),
    ("autoheal.degraded_action_pct", "float", "Large-loss threshold",
     "A loss at least this big uses the 'degraded' ladder (power cycle first); smaller losses use 'degraded_minor'.",
     {"unit": "%", "min": 0, "max": 100}),
    ("autoheal.degraded_minor_after_s", "int", "Small loss: act after",
     "How long a small hashrate loss must last before the first heal step.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.degraded_action_after_s", "int", "Large loss: act after",
     "How long a large hashrate loss must last before the first heal step.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.no_power_w", "float", "No-power threshold",
     "Relay ON but drawing less than this: the rig is off or its PSU failed.", {"unit": "W", "min": 0, "max": 5000}),
    # ---- auto-heal: recovery pacing
    ("autoheal.boot_grace_s", "int", "Boot grace",
     "After a (re)start, a rig that does not hash yet is not judged for this long.", {"unit": "s", "min": 0, "max": 7200}),
    ("autoheal.cooldown_s", "int", "Cooldown after manual action",
     "After you act on a rig by hand, auto-heal waits this long.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.wait_after.miner_restart", "int", "Wait after miner restart",
     "Recovery window before the next ladder step.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.wait_after.soft_reboot", "int", "Wait after soft reboot",
     "Recovery window before the next ladder step.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.wait_after.power_cycle", "int", "Wait after power cycle",
     "Recovery window before the next ladder step.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.wait_after.power_on", "int", "Wait after power on",
     "Recovery window before the next ladder step.", {"unit": "s", "min": 0, "max": 86400}),
    ("autoheal.shutdown_wait_s", "int", "Graceful shutdown wait",
     "Before cutting power, a reachable rig is shut down and given this long.", {"unit": "s", "min": 0, "max": 600}),
    ("autoheal.power_off_s", "int", "Power-off time",
     "How long the plug stays OFF during a power cycle.", {"unit": "s", "min": 1, "max": 600}),
    ("autoheal.wake_stagger_s", "int", "Power-on stagger",
     "At most one automatic power on / power cycle per this many seconds, fleet-wide (breaker inrush).",
     {"unit": "s", "min": 0, "max": 600}),
    # ---- auto-heal: budgets
    ("autoheal.budget.miner_restart", "int", "Daily budget: miner restarts",
     "Automatic miner restarts per rig per day.", {"min": 0, "max": 100}),
    ("autoheal.budget.soft_reboot", "int", "Daily budget: soft reboots",
     "Automatic soft reboots per rig per day.", {"min": 0, "max": 100}),
    ("autoheal.budget.power_cycle", "int", "Daily budget: power cycles",
     "Automatic power cycles / power ons per rig per day.", {"min": 0, "max": 100}),
    # ---- auto-heal: ladders
    ("autoheal.ladders.miner_down", "ladder", "Ladder: miner down",
     "Miner answers with 0 hashrate, or the host answers but the miner does not.", {}),
    ("autoheal.ladders.hung", "ladder", "Ladder: hung", "The rig does not answer at all.", {}),
    ("autoheal.ladders.degraded", "ladder", "Ladder: large hash loss",
     "Loss of at least the large-loss threshold.", {}),
    ("autoheal.ladders.degraded_minor", "ladder", "Ladder: small hash loss",
     "Loss below the large-loss threshold, only while the host answers. Empty = notify only.", {}),
    ("autoheal.ladders.no_power", "ladder", "Ladder: no power", "Relay ON but no power drawn.", {}),
    ("autoheal.ladders.relay_off", "ladder", "Ladder: relay off", "Plug relay is OFF but the rig should run.", {}),
    # ---- safety / outages
    ("autoheal.mass_event_fraction", "float", "Mass event: share of rigs",
     "If this share of rigs fails at once, auto-heal pauses (network/power/pool outage).", {"min": 0, "max": 1}),
    ("autoheal.mass_event_min_rigs", "int", "Mass event: minimum rigs",
     "…and at least this many rigs.", {"min": 1, "max": 1000}),
    ("autoheal.mass_event_unless_hashing", "bool", "No pause while any rig hashes",
     "If at least one rig still hashes, power, network and pool are fine: heal the others.", {}),
    ("autoheal.pool_outage_min_rigs", "int", "Pool outage: minimum rigs",
     "This many rigs on one pool at 0 hash while their miners run = pool problem, not restarted.",
     {"min": 1, "max": 1000}),
    ("autoheal.power_outage_min_plugs", "int", "Power outage: plugs",
     "This many plugs freshly booted with 'Power On' = a mains outage.", {"min": 1, "max": 1000}),
    ("autoheal.power_outage_window_s", "int", "Power outage: window",
     "…counted while the plug uptime is below this.", {"unit": "s", "min": 60, "max": 86400}),
    ("autoheal.outage_recovery_s", "int", "Outage recovery window",
     "After a mains outage: no fleet-wide pause, wake every rig that should run.", {"unit": "s", "min": 0, "max": 86400}),
    # ---- polling
    ("poll.interval_s", "int", "Poll interval", "How often every rig is polled.", {"unit": "s", "min": 5, "max": 3600}),
    ("poll.timeout_s", "float", "Poll timeout", "Timeout for one miner / plug request.", {"unit": "s", "min": 1, "max": 60}),
    ("poll.ping", "bool", "Ping rigs", "Ping a rig whose miner API does not answer, to tell 'miner down' from 'hung'.", {}),
    ("hive.interval_s", "int", "Hive poll interval", "How often HiveOS is queried.", {"unit": "s", "min": 30, "max": 3600}),
    ("hive.use_for_hashrate", "enum", "Hive hashrate", "Use the Hive hashrate when the local miner API is unavailable.",
     {"choices": ["fallback", "never"]}),
    ("hive.use_for_commands", "bool", "Hive for commands",
     "Send miner restart / reboot through Hive when the rig has no SSH.", {}),
    ("storage.target_learn_days", "float", "Target learn window",
     "target_hash: auto learns the median hashrate over this many days.", {"unit": "days", "min": 0.04, "max": 90}),
    ("storage.sample_interval_s", "int", "History sample interval", "How often history samples are stored.",
     {"unit": "s", "min": 30, "max": 86400}),
    ("storage.retention_days", "int", "History retention", "Events, actions and samples older than this are pruned.",
     {"unit": "days", "min": 1, "max": 3650}),
    # ---- alerts
    ("telegram.alert_repeat_limit", "int", "Escalation repeats",
     "How many times an unacknowledged escalation is sent.", {"min": 1, "max": 50}),
    ("telegram.escalation_repeat_s", "int", "Escalation repeat interval", "Time between repeated escalations.",
     {"unit": "s", "min": 60, "max": 86400}),
    ("telegram.daily_digest", "time", "Daily digest time", "HH:MM local time; empty = no digest.", {}),
    # ---- economics
    ("economics.enabled", "bool", "Economics", "Fetch prices and pool revenue.", {}),
    ("economics.fiat", "str", "Fiat currency", "e.g. eur, usd.", {}),
    ("economics.tariff_per_kwh", "float", "Electricity tariff", "Price per kWh in the fiat currency.",
     {"unit": "/kWh", "min": 0, "max": 10}),
    ("economics.interval_s", "int", "Economics refresh", "How often prices and pools are fetched.",
     {"unit": "s", "min": 60, "max": 86400}),
    ("economics.network_estimate", "bool", "Network estimate",
     "Pool without an API: estimate revenue from network hashrate and block reward.", {}),
    ("economics.network_fee", "float", "Estimated pool fee", "Deducted from the network estimate (0.01 = 1%).",
     {"min": 0, "max": 1}),
    # ---- AI
    ("ai.model", "str", "AI model", "Model used for L2 investigations.", {}),
    ("ai.effort", "enum", "AI effort", "", {"choices": ["low", "medium", "high", "xhigh", "max"]}),
    ("ai.max_turns", "int", "AI max turns", "Tool-use turns per incident.", {"min": 1, "max": 50}),
    ("ai.max_actions_per_incident", "int", "AI max actions", "Guarded actions the AI may take per incident.",
     {"min": 0, "max": 10}),
    ("ai.timeout_s", "int", "AI timeout", "", {"unit": "s", "min": 10, "max": 900}),
    # ---- schedules
    ("location.latitude", "float", "Latitude", "For sunrise/sunset schedules.", {"min": -90, "max": 90}),
    ("location.longitude", "float", "Longitude", "For sunrise/sunset schedules.", {"min": -180, "max": 180}),
]

GROUPS = {
    "autoheal.ladders": "Auto-heal ladders", "autoheal.budget": "Auto-heal budgets",
    "autoheal.wait_after": "Auto-heal pacing", "autoheal": "Auto-heal", "poll": "Polling", "hive": "Polling",
    "storage": "History", "telegram": "Alerts", "economics": "Economics", "ai": "AI (L2)", "location": "Location",
}
_PACING = {"boot_grace_s", "cooldown_s", "shutdown_wait_s", "power_off_s", "wake_stagger_s"}
_SAFETY = {"mass_event_fraction", "mass_event_min_rigs", "mass_event_unless_hashing", "pool_outage_min_rigs",
           "power_outage_min_plugs", "power_outage_window_s", "outage_recovery_s"}


def _group(key: str) -> str:
    sec, _, rest = key.partition(".")
    if sec == "autoheal":
        if rest in _PACING:
            return "Auto-heal pacing"
        if rest in _SAFETY:
            return "Outage safety"
        if rest.count("."):
            return GROUPS["autoheal." + rest.split(".")[0]]
        return "Auto-heal detection"
    return GROUPS.get(sec, sec)


SCHEMA: dict[str, dict] = {
    k: {"key": k, "type": t, "label": label, "help": help_, "group": _group(k), **extra}
    for k, t, label, help_, extra in _S
}
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def get(cfg, key: str):
    sec, *path = key.split(".")
    node = getattr(cfg, sec)
    for p in path:
        node = node.get(p) if isinstance(node, dict) else None
    return node


def _set(cfg, key: str, value):
    sec, *path = key.split(".")
    node = getattr(cfg, sec)
    for p in path[:-1]:
        node = node.setdefault(p, {})
    node[path[-1]] = value


def coerce(key: str, value):
    """Validate and normalise one value; raises ValueError with a readable message."""
    s = SCHEMA.get(key)
    if s is None:
        raise ValueError(f"{key}: not an editable setting")
    t, label = s["type"], s["label"]
    try:
        if t == "int":
            if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                raise ValueError
            v = int(str(value).strip()) if isinstance(value, str) else int(value)
        elif t == "float":
            if isinstance(value, bool):
                raise ValueError
            v = float(str(value).strip()) if isinstance(value, str) else float(value)
        elif t == "bool":
            if isinstance(value, str):
                if value.lower() not in ("true", "false", "1", "0", "on", "off", "yes", "no"):
                    raise ValueError
                v = value.lower() in ("true", "1", "on", "yes")
            else:
                v = bool(value)
        elif t == "ladder":
            items = value.replace(",", " ").split() if isinstance(value, str) else list(value or [])
            v = [str(x).strip() for x in items if str(x).strip()]
            bad = [x for x in v if x not in ACTIONS]
            if bad:
                raise ValueError(f"{label}: unknown action {', '.join(bad)} (use {', '.join(ACTIONS)})")
            if len(set(v)) != len(v):
                raise ValueError(f"{label}: each action may appear only once")
        elif t == "time":
            v = str(value or "").strip()
            if v and not _TIME_RE.match(v):
                raise ValueError(f"{label}: use HH:MM (24 h) or leave empty")
        else:
            v = str(value if value is not None else "").strip()
    except ValueError as e:
        if str(e):
            raise
        raise ValueError(f"{label}: {value!r} is not a valid {t}") from None
    if t == "enum" and v not in s["choices"]:
        raise ValueError(f"{label}: must be one of {', '.join(s['choices'])}")
    if t == "str" and not v:
        raise ValueError(f"{label}: must not be empty")
    if t in ("int", "float"):
        if "min" in s and v < s["min"]:
            raise ValueError(f"{label}: must be at least {s['min']}")
        if "max" in s and v > s["max"]:
            raise ValueError(f"{label}: must be at most {s['max']}")
    return v


class Settings:
    """Keeps the config-file values and the stored overrides, and applies them to app.cfg."""

    def __init__(self, app):
        self.app = app
        self.base: dict = {}

    def overrides(self) -> dict:
        raw = self.app.store.get(STORE_KEY) or {}
        return {k: v for k, v in raw.items() if k in SCHEMA}

    def apply(self, cfg):
        """Remember the file values of cfg, then lay the stored overrides on top. Bad overrides are skipped."""
        self.base = {k: get(cfg, k) for k in SCHEMA}
        for k, v in self.overrides().items():
            try:
                _set(cfg, k, coerce(k, v))
            except ValueError:
                pass
        mode = self.app.store.get("override:autoheal_mode")
        if mode in MODES:
            cfg.autoheal["mode"] = mode

    def update(self, values: dict, by: str = "") -> list[str]:
        """values: {key: value or None (= reset to the config file)}. All or nothing. Returns change lines."""
        cfg = self.app.cfg
        new = {}
        for k, v in (values or {}).items():
            if k not in SCHEMA:
                raise ValueError(f"{k}: not an editable setting")
            new[k] = None if v is None else coerce(k, v)
        old = {k: get(cfg, k) for k in new}
        for k, v in new.items():
            _set(cfg, k, self.base.get(k) if v is None else v)
        errs = cfg.validate()
        if errs:
            for k, v in old.items():
                _set(cfg, k, v)
            raise ValueError("; ".join(errs))
        stored = self.overrides()
        changes = []
        for k, v in new.items():
            if v is None or v == self.base.get(k):
                stored.pop(k, None)
            else:
                stored[k] = v
            cur = get(cfg, k)
            if cur != old[k]:
                changes.append(f"{k}: {_fmt(old[k])} → {_fmt(cur)}")
        self.app.store.set(STORE_KEY, stored)
        if changes:
            self.app.store.add_event(None, "info", "settings", ("settings changed" + (f" ({by})" if by else "")
                                                                + ": " + "; ".join(changes))[:2000])
        return changes

    def reset_all(self, by: str = "") -> list[str]:
        return self.update({k: None for k in self.overrides()}, by=by)

    def describe(self) -> list[dict]:
        cfg, ov = self.app.cfg, self.overrides()
        return [{**s, "value": get(cfg, k), "file_value": self.base.get(k), "overridden": k in ov}
                for k, s in SCHEMA.items()]


def _fmt(v) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(map(str, v)) + "]"
    return repr(v) if isinstance(v, str) else str(v)
