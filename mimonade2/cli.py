"""Command line: `python3 -m mimonade2 <command>`.

serve / check-config / import-legacy run locally; everything else talks to the
running service's API (so the CLI and the bot always share one source of truth).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import urllib.parse

from . import __version__
from . import config as config_mod
from .util import HttpError, http_json

DEFAULT_CONFIG = os.environ.get("MIMONADE2_CONFIG", "/etc/mimonade2/config.yaml")
ACTION_VERBS = ("rigstart", "rigstop", "rigres", "softres", "minerres", "setzero",
                "start", "stop", "restart", "power_cycle", "soft_reboot", "miner_restart",
                "power_on", "power_off", "shutdown", "reset_energy")
VERB_MAP = {"minerres": "miner_restart", "setzero": "reset_energy"}


def _client(args):
    base = args.url.rstrip("/")
    token = args.token or os.environ.get("MIMONADE2_API_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def call(method, path, body=None):
        return http_json(base + path, method=method, body=body, headers=headers, timeout=180)
    return call


def _print_rigs(rigs, full=False):
    from .util import fmt_hash
    for r in rigs:
        pct = ""
        if r.get("target") and r.get("hashrate") is not None:
            pct = f"{100 * r['hashrate'] / r['target']:5.0f}%"
        plug = r.get("plug") or {}
        pw = f"{plug.get('power'):.0f}W" if plug.get("power") is not None else "-"
        print(f"{r['name']:<14} {r.get('condition', ''):<13} {fmt_hash(r.get('hashrate')):>12} {pct:>6} "
              f"{pw:>7}  {r.get('coin') or '':<6} {r.get('detail') or ''}")
        if full and (r.get("miner") or {}).get("gpus"):
            for g in r["miner"]["gpus"]:
                print(f"    gpu{g['idx']:<2} {fmt_hash(g.get('hashrate')):>12} {g.get('temp')}°C {g.get('power')}W")


def main(argv=None):
    p = argparse.ArgumentParser(prog="mimonade2", description="mining rig monitor / manager / auto-healer")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--config", "-c", default=DEFAULT_CONFIG)
    p.add_argument("--url", default=os.environ.get("MIMONADE2_URL", "http://127.0.0.1:9091"))
    p.add_argument("--token", default="")
    p.add_argument("--log-level", default=os.environ.get("MIMONADE2_LOG_LEVEL", "INFO"))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the service")
    sub.add_parser("check-config", help="validate the config file")
    imp = sub.add_parser("import-legacy", help="build a config from old mimonade/hash_manager files")
    imp.add_argument("--mimonade-dir")
    imp.add_argument("--hash-manager-dir")
    imp.add_argument("--out", default="config.yaml")
    imp.add_argument("--env-out", default="mimonade2.env")
    imp.add_argument("--keep-targets", action="store_true", help="convert old MH targets instead of 'auto'")
    sub.add_parser("status", help="fleet overview")
    for name in ("pinger", "full", "recheck", "cache"):
        sp = sub.add_parser(name)
        sp.add_argument("rigs", nargs="*")
    for v in ACTION_VERBS:
        sp = sub.add_parser(v, help=f"{v} rigs (names or 'all')")
        sp.add_argument("rigs", nargs="+")
    ah = sub.add_parser("autoheal")
    ah.add_argument("mode", nargs="?", choices=config_mod.MODES)
    sc = sub.add_parser("schedule")
    sc.add_argument("args", nargs="*", help="list | rm ID|all | start|stop TIME RIGS... [--days daily]")
    sc.add_argument("--days", default="daily")
    sc.add_argument("--repeat", action="store_true", help="repeat on the given days (default: run once)")
    ev = sub.add_parser("events")
    ev.add_argument("--limit", type=int, default=30)
    mu = sub.add_parser("mute")
    mu.add_argument("rig")
    mu.add_argument("minutes", nargs="?", type=float, default=240)
    mt = sub.add_parser("maint", help="maintenance mode: monitor only, no automatic actions")
    mt.add_argument("rigs", nargs="+")
    mt.add_argument("--minutes", type=float, default=None, help="end automatically after N minutes")
    mt.add_argument("--reason", default="")
    um = sub.add_parser("unmaint", help="leave maintenance mode")
    um.add_argument("rigs", nargs="+")
    for v in ("hide", "unhide"):
        sp = sub.add_parser(v, help=f"{v} (park/restore) rigs - names or 'all'")
        sp.add_argument("rigs", nargs="+")
    sub.add_parser("budget")
    rf = sub.add_parser("refill", help="refill the daily auto-restart budget of rigs - names or 'all'")
    rf.add_argument("rigs", nargs="+")
    sub.add_parser("metrics")
    args = p.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(threadName)s %(message)s")

    if args.cmd == "serve":
        from .app import App
        try:
            cfg = config_mod.load(args.config)
        except (OSError, config_mod.ConfigError) as e:
            print(f"config error: {e}", file=sys.stderr)
            return 2
        App(cfg).run()
        return 0
    if args.cmd == "check-config":
        try:
            cfg = config_mod.load(args.config)
        except (OSError, config_mod.ConfigError) as e:
            print(f"INVALID: {e}")
            return 1
        print(f"OK: {len(cfg.rigs)} rigs, auto-heal {cfg.autoheal['mode']}, hive "
              f"{'on' if cfg.hive.get('token') else 'off'}, telegram {'on' if cfg.telegram['enabled'] else 'off'}, "
              f"ai {cfg.ai['provider']}")
        return 0
    if args.cmd == "import-legacy":
        from .legacy import build, dump_yaml
        cfg, secrets = build(args.mimonade_dir, args.hash_manager_dir, args.keep_targets)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write("# generated by `mimonade2 import-legacy` - review before use\n")
            f.write(dump_yaml(cfg))
        old = os.umask(0o077)
        try:
            with open(args.env_out, "w", encoding="utf-8") as f:
                for k, v in secrets.items():
                    f.write(f"{k}={v}\n")
        finally:
            os.umask(old)
        print(f"wrote {args.out} ({len(cfg['rigs'])} rigs) and {args.env_out} ({len(secrets)} secrets, mode 600)")
        return 0

    call = _client(args)
    try:
        if args.cmd == "metrics":
            import urllib.request
            with urllib.request.urlopen(args.url.rstrip("/") + "/metrics", timeout=10) as r:
                sys.stdout.write(r.read().decode())
            return 0
        if args.cmd in ("status", "pinger", "full", "recheck", "cache"):
            if args.cmd == "recheck":
                call("POST", "/api/v1/poll")
            if args.cmd == "cache":
                print(json.dumps(call("GET", "/api/v1/incidents"), indent=2))
                return 0
            d = call("GET", "/api/v1/status")
            rigs = d["rigs"]
            wanted = getattr(args, "rigs", None)
            if wanted and wanted != ["all"]:
                rigs = [r for r in rigs if r["name"] in wanted]
            if args.cmd == "recheck":
                rigs = [r for r in rigs if r.get("condition") not in ("ok", "off_intended")]
            if args.cmd == "status":
                print(f"auto-heal: {d['autoheal']['mode']}  hold: {d['autoheal']['hold'] or '-'}  "
                      f"hive: {d['hive']}  power: {d['fleet']['power_w']:.0f} W")
            _print_rigs(rigs, full=args.cmd == "full")
            return 0
        if args.cmd in ACTION_VERBS:
            verb = VERB_MAP.get(args.cmd, args.cmd)
            for r in args.rigs:
                res = call("POST", f"/api/v1/rigs/{urllib.parse.quote(r)}/actions/{verb}")
                for x in res["results"]:
                    print(f"{x['rig']}: {x['action']} -> {x['detail']}")
            return 0
        if args.cmd == "autoheal":
            if args.mode:
                call("POST", "/api/v1/autoheal", {"mode": args.mode})
            print(call("GET", "/api/v1/autoheal"))
            return 0
        if args.cmd == "schedule":
            a = args.args or ["list"]
            if a[0] == "list":
                for s in call("GET", "/api/v1/schedules"):
                    print(s)
            elif a[0] == "rm" and len(a) > 1:
                print(call("DELETE", f"/api/v1/schedules/{a[1]}"))
            elif a[0] in ("start", "stop") and len(a) >= 3:
                print(call("POST", "/api/v1/schedules", {"action": a[0], "at": a[1], "rigs": a[2:],
                                                         "days": args.days, "once": not args.repeat}))
            else:
                print("usage: schedule list | rm ID|all | start|stop TIME RIGS... [--days mon,tue] [--repeat]")
                return 2
            return 0
        if args.cmd == "events":
            for e in call("GET", f"/api/v1/events?limit={args.limit}"):
                print(e["ts"], e["rig"], e["kind"], e["message"])
            return 0
        if args.cmd == "mute":
            print(call("POST", f"/api/v1/rigs/{args.rig}/mute", {"minutes": args.minutes}))
            return 0
        if args.cmd in ("maint", "unmaint"):
            for r in args.rigs:
                path = f"/api/v1/rigs/{urllib.parse.quote(r)}/maintenance"
                if args.cmd == "maint":
                    print(r, call("POST", path, {"minutes": args.minutes, "reason": args.reason}))
                else:
                    print(r, call("DELETE", path))
            return 0
        if args.cmd in ("hide", "unhide"):
            verb = "hide" if args.cmd == "hide" else "unhide"
            for r in args.rigs:
                print(r, call("POST", f"/api/v1/rigs/{urllib.parse.quote(r)}/{verb}"))
            return 0
        if args.cmd == "budget":
            print(json.dumps(call("GET", "/api/v1/budget"), indent=2))
            return 0
        if args.cmd == "refill":
            for r in args.rigs:
                print(r, call("POST", f"/api/v1/rigs/{urllib.parse.quote(r)}/budget/reset"))
            return 0
    except HttpError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
