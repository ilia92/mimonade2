"""Import the old mimonade + hash_manager configuration into a mimonade2 config.

Reads translator.conf / manager.conf (shell-style KEY=value) and both workers.txt
formats, merges rigs by name, and writes:
  - config.yaml  (no secrets; secrets referenced as env:NAME)
  - an env file with the secrets (HiveOS token, Telegram token) - keep it private.
"""

from __future__ import annotations

import os
import re

KV_RE = re.compile(r"""^\s*([A-Za-z_][A-Za-z0-9_]*)=(?:"([^"]*)"|'([^']*)'|(\S*))""")

MIMONADE_COLS = ("name", "hash", "farm_id", "worker_id", "ip", "currency", "tasmota_ip", "phase", "comment")
HASHMGR_COLS = ("name", "hash", "farm_id", "worker_id", "ip", "miner", "tasmota_ip", "comment")


def read_shell_conf(path: str) -> dict:
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.lstrip().startswith("#"):
                continue
            m = KV_RE.match(line)
            if m:
                out[m.group(1)] = next(g for g in m.groups()[1:] if g is not None)
    return out


def read_workers(path: str, cols: tuple) -> list[dict]:
    rigs = []
    if not os.path.exists(path):
        return rigs
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.split("#", 1)[0].strip() if not line.lstrip().startswith("#") else ""
            if not line:
                continue
            parts = line.split()
            d = dict(zip(cols, parts))
            if len(parts) > len(cols):
                d["comment"] = " ".join(parts[len(cols) - 1:])
            rigs.append(d)
    return rigs


def _valid_ip(v: str | None) -> str:
    return v if v and re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", v) else ""


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _coord(v: str) -> float:
    if not v:
        return 0.0
    v = v.strip()
    sign = -1.0 if v[:1] in "SWsw" else 1.0
    v = v.lstrip("NSEWnsew")
    try:
        return sign * float(v)
    except ValueError:
        return 0.0


def build(mimonade_dir: str | None, hashmgr_dir: str | None, keep_targets: bool = False) -> tuple[dict, dict]:
    """Returns (config dict, secrets dict)."""
    tconf = read_shell_conf(os.path.join(mimonade_dir, "translator.conf")) if mimonade_dir else {}
    mconf = read_shell_conf(os.path.join(hashmgr_dir, "manager.conf")) if hashmgr_dir else {}
    mim = {r["name"]: r for r in read_workers(os.path.join(mimonade_dir, "workers.txt"), MIMONADE_COLS)} \
        if mimonade_dir else {}
    hm = {r["name"]: r for r in read_workers(os.path.join(hashmgr_dir, "workers.txt"), HASHMGR_COLS)} \
        if hashmgr_dir else {}

    names = list(dict.fromkeys([*hm.keys(), *mim.keys()]))
    rigs = []
    for n in names:
        a, b = mim.get(n, {}), hm.get(n, {})
        comment = f"{a.get('comment', '')} {b.get('comment', '')}"
        rig = {"name": n,
               "ip": _valid_ip(b.get("ip")) or _valid_ip(a.get("ip")),
               "miner": "auto"}
        target = b.get("hash") or a.get("hash")
        if a.get("hash") == "0":
            rig["target_hash"] = 0            # power-only rig
            rig["miner"] = "none"
        elif keep_targets and target:
            rig["target_hash"] = f"{target}M"
        else:
            rig["target_hash"] = "auto"
        if a.get("phase"):
            rig["phase"] = a["phase"]
        if a.get("currency"):
            rig["legacy_currency"] = a["currency"]
        farm = _int(b.get("farm_id")) or _int(a.get("farm_id"))
        worker = _int(b.get("worker_id")) or _int(a.get("worker_id"))
        if farm and worker:
            rig["hive"] = {"farm_id": farm, "worker_id": worker}
        tip = _valid_ip(b.get("tasmota_ip")) or _valid_ip(a.get("tasmota_ip"))
        if tip:
            rig["tasmota"] = {"ip": tip}
        if "--exclude" in comment:
            rig["autoheal"] = False
        rigs.append(rig)

    secrets = {}
    hive_key = mconf.get("hive_api_key") or tconf.get("hive_api_key")
    if hive_key:
        secrets["MIMONADE2_HIVE_TOKEN"] = hive_key
    if mconf.get("telegram_api_key"):
        secrets["MIMONADE2_TELEGRAM_TOKEN"] = mconf["telegram_api_key"]

    cfg = {
        "server": {"port": int(tconf.get("server_port", "9091").split()[-1] or 9091)},
        "hive": {"enabled": bool(hive_key), "token": "env:MIMONADE2_HIVE_TOKEN",
                 "api_url": mconf.get("hiveAPIUrl") or tconf.get("hiveAPIUrl") or "https://api2.hiveos.farm/api/v2"},
        "telegram": {"enabled": bool(mconf.get("telegram_api_key") and mconf.get("chat_id")),
                     "token": "env:MIMONADE2_TELEGRAM_TOKEN",
                     "chat_ids": [mconf["chat_id"]] if mconf.get("chat_id") else [],
                     "alert_repeat_limit": _int(mconf.get("messages_giveup")) or 2},
        "location": {"latitude": _coord(mconf.get("coordinate_latitude", "")),
                     "longitude": _coord(mconf.get("coordinate_longitude", ""))},
        "autoheal": {"mode": "dry_run"},
        "rigs": rigs,
    }
    return cfg, secrets


def dump_yaml(cfg: dict) -> str:
    try:
        import yaml  # type: ignore
        return yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    except ImportError:  # pragma: no cover
        import json
        return json.dumps(cfg, indent=2)
