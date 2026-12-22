"""Configuration loading (YAML if PyYAML is present, otherwise JSON) and validation.

Secrets may be written inline, or as "env:NAME" to read them from the environment
(systemd EnvironmentFile), which keeps them out of the config file.
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field

from .util import parse_hashrate

try:  # PyYAML ships with most distros; JSON config works without it.
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None

DEFAULTS: dict = {
    "server": {
        "listen": "0.0.0.0",
        "port": 9091,
        "api_token": "",
        "read_requires_token": False,
        "legacy_metrics": True,      # old mimonade metric names/labels
        "legacy_api": True,          # old hash_manager REST paths
    },
    "storage": {"path": "/var/lib/mimonade2/state.db", "retention_days": 90, "sample_interval_s": 300,
                "target_learn_days": 1},     # window for target_hash: auto (median hashrate)
    "poll": {"interval_s": 30, "timeout_s": 4, "workers": 16, "ping": True},
    "hive": {
        "enabled": True,
        "api_url": "https://api2.hiveos.farm/api/v2",
        "token": "",
        "interval_s": 120,
        "use_for_hashrate": "fallback",   # fallback | never
        "use_for_commands": True,
    },
    "ssh": {
        "options": ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                    "-o", "StrictHostKeyChecking=accept-new"],
        "commands": {
            "miner_restart": "bash -lc 'miner restart'",
            "soft_reboot": "sudo -n /hive/sbin/sreboot",
            "shutdown": "sudo -n /hive/sbin/sreboot shutdown",
            "logs": "bash -lc 'miner log 2>/dev/null | tail -n 60 || tail -n 60 /var/log/miner/*/*.log'",
        },
    },
    "telegram": {
        "enabled": False,
        "token": "",
        "chat_ids": [],          # allowed chats; the first one receives alerts
        "receive": True,         # poll for commands/buttons; false = send-only (another bot owns the token)
        "alert_repeat_limit": 2,
        "escalation_repeat_s": 7200,
        "daily_digest": "09:00",  # "" disables
    },
    "location": {"latitude": 0.0, "longitude": 0.0},
    "autoheal": {
        "mode": "dry_run",                 # off | dry_run | on
        "debounce_polls": 3,
        "min_problem_s": 300,
        "degraded_pct": 5,                 # below target by this much => DEGRADED (notify)
        "degraded_action_pct": 30,         # hard ladder (power cycle) only if hash loss is at least this...
        "degraded_action_after_s": 600,    # ...for at least this long
        "degraded_minor_after_s": 300,     # smaller losses: degraded_minor ladder after this long
        "boot_grace_s": 600,
        "cooldown_s": 600,
        "budget": {"miner_restart": 3, "soft_reboot": 1, "power_cycle": 3},
        "ladders": {
            "miner_down": ["miner_restart", "power_cycle", "soft_reboot"],
            "hung": ["power_cycle", "soft_reboot"],
            "degraded": ["power_cycle", "soft_reboot"],
            "degraded_minor": ["soft_reboot", "power_cycle"],   # loss < degraded_action_pct, host reachable
            "no_power": ["power_cycle"],
            "relay_off": ["power_on"],
        },
        "wait_after": {"miner_restart": 300, "soft_reboot": 600, "power_cycle": 900, "power_on": 900},
        "shutdown_wait_s": 30,
        "power_off_s": 60,
        "no_power_w": 15,
        "mass_event_fraction": 0.5,
        "mass_event_min_rigs": 3,
        "pool_outage_min_rigs": 2,
        "mass_event_unless_hashing": True,  # one rig still hashing => power and network are fine, no pause
        "power_outage_min_plugs": 2,       # this many plugs freshly booted with "Power On" => mains outage
        "power_outage_window_s": 900,      # ...counted while plug uptime is below this
        "outage_recovery_s": 3600,         # after an outage: no fleet-wide pause, wake every rig that should run
        "wake_stagger_s": 20,              # at most one automatic power_on / power_cycle per this many seconds
    },
    "ai": {
        "provider": "none",         # none | anthropic | openai_compatible
        "model": "claude-opus-5-5",
        "api_key": "",
        "base_url": "",
        "effort": "medium",
        "fallbacks": True,          # Anthropic server-side refusal fallback
        "max_turns": 8,
        "max_actions_per_incident": 2,
        "timeout_s": 120,
    },
    "economics": {
        "enabled": True,
        "fiat": "eur",
        "tariff_per_kwh": 0.1335,
        "interval_s": 900,
        "price_ids": {},            # extra/override coin symbol -> CoinGecko id
        "algo_coins": {},           # extra/override miner algo -> coin symbol
        "manual_revenue": {},       # coin -> fiat per day per H/s, for pools without an API
        "network_estimate": True,   # no pool API: estimate from network hashrate + block reward (WhatToMine)
        "network_fee": 0.01,        # pool fee deducted from that estimate
        "network_ids": {},          # extra/override coin symbol -> WhatToMine coin name
    },
    "custom_scripts": {},           # name -> shell command (explicit allow-list)
    "rigs": [],
}

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
MODES = ("off", "dry_run", "on")
ACTIONS = ("miner_restart", "soft_reboot", "power_cycle", "power_on", "power_off", "shutdown")


@dataclass
class Rig:
    name: str
    ip: str = ""
    miner: str = "auto"
    miner_port: int | None = None
    target_hash: float | None = None     # H/s; None = learn; 0 = power-only
    phase: str = ""
    coin: str = ""
    hive_farm_id: int | None = None
    hive_worker_id: int | None = None
    tasmota_ip: str = ""
    tasmota_user: str = "admin"
    tasmota_password: str = ""
    ssh: bool = False
    ssh_user: str = "user"
    ssh_port: int = 22
    autoheal: bool = True
    autoheal_actions: list | None = None   # allow-list for automatic actions (auto-heal + AI); None = all
    ssh_commands: dict = field(default_factory=dict)   # per-rig overrides of ssh.commands
    protected: bool = False
    hidden: bool = False          # parked: out of monitoring/alerts/view until recovered (toggle at runtime)
    legacy_currency: str = ""
    tags: list = field(default_factory=list)

    @property
    def has_plug(self) -> bool:
        return bool(self.tasmota_ip)

    @property
    def has_hive(self) -> bool:
        return bool(self.hive_farm_id and self.hive_worker_id)


class ConfigError(Exception):
    pass


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _resolve_env(obj):
    if isinstance(obj, dict):
        return {k: _resolve_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env(v) for v in obj]
    if isinstance(obj, str) and obj.startswith("env:"):
        return os.environ.get(obj[4:], "")
    return obj


def _rig_from_dict(d: dict) -> Rig:
    if not isinstance(d, dict) or "name" not in d:
        raise ConfigError(f"rig entry without name: {d!r}")
    hive = d.get("hive") or {}
    tas = d.get("tasmota") or {}
    if isinstance(tas, str):
        tas = {"ip": tas}
    ssh = d.get("ssh") or {}
    if isinstance(ssh, bool):
        ssh = {"enabled": ssh}
    th = d.get("target_hash", "auto")
    try:
        target = parse_hashrate(th)
    except ValueError as e:
        raise ConfigError(f"rig {d['name']}: {e}") from None
    return Rig(
        name=str(d["name"]),
        ip=str(d.get("ip") or ""),
        miner=str(d.get("miner") or "auto").lower(),
        miner_port=int(d["miner_port"]) if d.get("miner_port") else None,
        target_hash=target,
        phase=str(d.get("phase") or ""),
        coin=str(d.get("coin") or "").upper(),
        hive_farm_id=int(hive["farm_id"]) if hive.get("farm_id") else None,
        hive_worker_id=int(hive["worker_id"]) if hive.get("worker_id") else None,
        tasmota_ip=str(tas.get("ip") or ""),
        tasmota_user=str(tas.get("user") or "admin"),
        tasmota_password=str(tas.get("password") or ""),
        ssh=bool(ssh.get("enabled", False)),
        ssh_user=str(ssh.get("user") or "user"),
        ssh_port=int(ssh.get("port") or 22),
        autoheal=bool(d.get("autoheal", True)),
        autoheal_actions=(None if d.get("autoheal_actions") is None
                          else [str(a) for a in (d.get("autoheal_actions") or [])]),
        ssh_commands={str(k): str(v) for k, v in (ssh.get("commands") or {}).items()},
        protected=bool(d.get("protected", False)),
        hidden=bool(d.get("hidden", False)),
        legacy_currency=str(d.get("legacy_currency") or ""),
        tags=list(d.get("tags") or []),
    )


class Config:
    """Merged configuration. Access sections as cfg.section['key']; rigs as cfg.rigs."""

    def __init__(self, raw: dict, path: str | None = None):
        self.path = path
        merged = _resolve_env(_deep_merge(DEFAULTS, raw or {}))
        self.raw = merged
        for section in DEFAULTS:
            if section != "rigs":
                setattr(self, section, merged[section])
        self.rigs: list[Rig] = [_rig_from_dict(r) for r in merged.get("rigs") or []]
        # environment overrides for the common secrets
        env_map = {
            "MIMONADE2_API_TOKEN": (self.server, "api_token"),
            "MIMONADE2_HIVE_TOKEN": (self.hive, "token"),
            "MIMONADE2_TELEGRAM_TOKEN": (self.telegram, "token"),
            "MIMONADE2_AI_API_KEY": (self.ai, "api_key"),
        }
        for env, (sec, key) in env_map.items():
            if os.environ.get(env) and not sec.get(key):
                sec[key] = os.environ[env]
        if not self.ai.get("api_key") and self.ai.get("provider") == "anthropic":
            self.ai["api_key"] = os.environ.get("ANTHROPIC_API_KEY", "")

    def rig(self, name: str) -> Rig | None:
        for r in self.rigs:
            if r.name == name:
                return r
        return None

    def validate(self) -> list[str]:
        errs = []
        seen = set()
        for r in self.rigs:
            if not NAME_RE.match(r.name):
                errs.append(f"rig name {r.name!r} must match {NAME_RE.pattern}")
            if r.name.lower() in seen:
                errs.append(f"duplicate rig name {r.name!r}")
            seen.add(r.name.lower())
            if r.name.lower() == "all":
                errs.append("'all' is reserved and cannot be a rig name")
            if not r.ip and r.miner not in ("hive", "none"):
                errs.append(f"rig {r.name}: ip is required unless miner is 'hive' or 'none'")
            for a in r.autoheal_actions or []:
                if a not in ACTIONS:
                    errs.append(f"rig {r.name}: autoheal_actions: unknown action {a!r}")
            for a in r.ssh_commands:
                if a not in self.ssh["commands"]:
                    errs.append(f"rig {r.name}: ssh.commands: unknown command {a!r}")
        if self.autoheal["mode"] not in MODES:
            errs.append(f"autoheal.mode must be one of {MODES}")
        for cond, ladder in self.autoheal["ladders"].items():
            for step in ladder:
                if step not in ACTIONS:
                    errs.append(f"autoheal.ladders.{cond}: unknown action {step!r}")
        if self.telegram["enabled"] and (not self.telegram["token"] or not self.telegram["chat_ids"]):
            errs.append("telegram.enabled requires token and at least one chat_id")
        if self.ai["provider"] not in ("none", "anthropic", "openai_compatible"):
            errs.append("ai.provider must be none, anthropic or openai_compatible")
        return errs


def load(path: str) -> Config:
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if path.endswith(".json"):
        raw = json.loads(text)
    else:
        if yaml is None:
            raise ConfigError("PyYAML is not available; use a .json config file")
        raw = yaml.safe_load(text) or {}
    cfg = Config(raw, path)
    errs = cfg.validate()
    if errs:
        raise ConfigError("; ".join(errs))
    return cfg
