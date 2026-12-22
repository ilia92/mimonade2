"""Application container: wires components together and runs the background loops."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import threading
import time

from . import config as config_mod
from .actions import Actions
from .ai import AI
from .collectors.hive import HiveClient
from .economics import Economics
from .health import ICON, PROBLEMS, Engine
from .poller import Poller
from .scheduler import Scheduler
from .settings import Settings
from .store import Store
from .telegram import TelegramBot, esc
from .util import fmt_duration, fmt_hash, log


def sd_notify(msg: str):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


class App:
    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        self.store = Store(cfg.storage["path"])
        self.settings = Settings(self)
        self.settings.apply(cfg)      # UI overrides (incl. auto-heal mode) on top of the config file
        self.hive = self._make_hive(cfg)
        self.actions = Actions(self)
        self.poller = Poller(self)
        self.engine = Engine(self)
        self.ai = AI(self)
        self.scheduler = Scheduler(self)
        self.economics = Economics(self)
        self.bot = TelegramBot(self)
        self._stop = threading.Event()
        self._last_sample = 0.0
        self._last_prune = 0.0
        self._poll_lock = threading.Lock()
        self.started = time.time()

    @staticmethod
    def _make_hive(cfg) -> HiveClient | None:
        if cfg.hive.get("enabled") and cfg.hive.get("token"):
            return HiveClient(cfg.hive["api_url"], cfg.hive["token"])
        return None

    # ---- notifications -------------------------------------------------------
    def notify(self, text: str, buttons=None):
        log.info("notify: %s", text.replace("\n", " | "))
        self.bot.send(text, buttons=buttons)

    def notify_info(self, text: str, kind: str = "info"):
        self.store.add_event(None, "info", kind, text)
        self.notify(text)

    def escalate(self, rig: str | None, text: str, buttons=None):
        log.warning("ESCALATION: %s", text.replace("\n", " | "))
        if not self.bot.send(text, buttons=buttons):
            log.error("escalation could not be delivered (telegram disabled or failing)")

    def on_action_done(self, rig: str, action: str, source: str, ok: bool, detail: str):
        self.store.add_event(rig, "info" if ok else "error", "action",
                             f"{action} ({source}) {'done' if ok else 'FAILED'}: {detail}")
        if self.engine.muted(rig) and ok:
            return
        self.notify(f"{'✅' if ok else '⛔'} <b>{esc(rig)}</b> {action} ({source}) "
                    f"{'done' if ok else 'FAILED'}: {esc(detail[:300])}")

    # ---- helpers -------------------------------------------------------------
    def is_hidden(self, name: str) -> bool:
        """A rig is parked if flagged in config or toggled hidden at runtime (state DB)."""
        r = self.cfg.rig(name)
        if r is None:
            return False
        return bool(r.hidden) or bool(self.store.get(f"hidden:{name}", False))

    def set_hidden(self, name: str, hidden: bool):
        if hidden:
            self.store.set(f"hidden:{name}", True)
        else:
            self.store.delete(f"hidden:{name}")
        self.store.add_event(name, "info", "hidden", "parked (hidden from monitoring)" if hidden
                             else "un-parked (back under monitoring)")

    def active_rigs(self):
        return [r for r in self.cfg.rigs if not self.is_hidden(r.name)]

    def hidden_rigs(self) -> list[str]:
        return [r.name for r in self.cfg.rigs if self.is_hidden(r.name)]

    def expand_rigs(self, names) -> list[str]:
        out = []
        for n in names:
            for part in str(n).replace(",", " ").split():
                if part == "all":
                    out += [r.name for r in self.active_rigs()]   # 'all' skips parked rigs
                elif self.cfg.rig(part):
                    out.append(part)                              # explicit name still works (to un-park/act)
                else:
                    raise ValueError(f"unknown rig {part!r}")
        seen, uniq = set(), []
        for n in out:
            if n not in seen:
                seen.add(n)
                uniq.append(n)
        return uniq

    def expand_rigs_any(self, names) -> list[str]:
        """Like expand_rigs but 'all' includes parked rigs (used by hide/unhide)."""
        out = []
        for n in names:
            for part in str(n).replace(",", " ").split():
                if part == "all":
                    out += [r.name for r in self.cfg.rigs]
                elif self.cfg.rig(part):
                    out.append(part)
                else:
                    raise ValueError(f"unknown rig {part!r}")
        seen, uniq = set(), []
        for n in out:
            if n not in seen:
                seen.add(n)
                uniq.append(n)
        return uniq

    def set_autoheal_mode(self, mode: str):
        if mode not in config_mod.MODES:
            raise ValueError(f"mode must be one of {config_mod.MODES}")
        self.cfg.autoheal["mode"] = mode
        self.store.set("override:autoheal_mode", mode)
        self.store.add_event(None, "info", "autoheal_mode", f"auto-heal mode set to {mode}")

    def run_custom(self, name: str) -> tuple[bool, str]:
        cmd = (self.cfg.custom_scripts or {}).get(name)
        if not cmd:
            return False, f"custom script {name!r} is not configured"
        try:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return False, "timeout"
        self.store.add_event(None, "info", "custom", f"custom {name} rc={r.returncode}")
        return r.returncode == 0, (r.stdout + r.stderr)[-3000:]

    def reload(self):
        new = config_mod.load(self.cfg.path)
        self.settings.apply(new)      # UI overrides survive a reload
        if (new.hive.get("token"), new.hive.get("api_url")) != (self.cfg.hive.get("token"), self.cfg.hive.get("api_url")):
            self.hive = self._make_hive(new)
        self.cfg = new
        self.store.add_event(None, "info", "reload", f"config reloaded ({len(new.rigs)} rigs)")
        log.info("config reloaded: %d rigs", len(new.rigs))

    def poll_now(self):
        with self._poll_lock:
            self.poller.cycle()
            self.engine.tick()

    # ---- views -----------------------------------------------------------------
    def status_dict(self) -> dict:
        states = self.poller.snapshot()
        eco = self.economics.snapshot()
        incidents = {i["rig"]: i for i in self.engine.summary()}
        rigs = []
        for r in self.active_rigs():
            st = states.get(r.name)
            d = st.to_dict() if st else {"name": r.name, "condition": "unknown"}
            d.update({
                "phase": r.phase, "protected": r.protected or not r.autoheal,
                "autoheal_actions": r.autoheal_actions,
                "desired_on": self.actions.desired_on(r.name), "muted": self.engine.muted(r.name),
                "maintenance": self.actions.maintenance(r.name),
                "busy": self.actions.busy(r.name), "incident": incidents.get(r.name),
                "budget": {a: self.actions.budget_left(r.name, a) for a in ("miner_restart", "soft_reboot", "power_cycle")},
                "budget_limit": {a: self.actions.budget_limit(a) for a in ("miner_restart", "soft_reboot", "power_cycle")},
                "economics": eco["rigs"].get(r.name), "last_action": self.store.last_action(r.name),
                "has_plug": r.has_plug,
            })
            rigs.append(d)
        total_hash = {}
        for s in states.values():
            if s.hashrate:
                total_hash[s.coin or "?"] = total_hash.get(s.coin or "?", 0) + s.hashrate
        power = sum(s.plug.power for s in states.values() if s.plug and s.plug.ok and s.plug.power)
        counts = {}
        for s in states.values():
            counts[s.condition] = counts.get(s.condition, 0) + 1
        profit = [e.get("profit_fiat") for e in eco["rigs"].values() if e.get("profit_fiat") is not None]
        revenue = [e.get("revenue_fiat") for e in eco["rigs"].values() if e.get("revenue_fiat") is not None]
        return {
            "ts": time.time(), "version": __import__("mimonade2").__version__,
            "uptime_s": time.time() - self.started,
            "autoheal": {"mode": self.cfg.autoheal["mode"], "hold": self.engine.hold_reason},
            "hive": {"enabled": bool(self.hive), "up": self.hive.up if self.hive else None,
                     "last_ok": self.hive.last_ok if self.hive else None},
            "ai": {"enabled": self.ai.enabled, "provider": self.cfg.ai.get("provider")},
            "telegram": self.bot.enabled,
            "fleet": {"counts": counts, "hashrate_by_coin": total_hash, "power_w": power,
                      "revenue_per_day": sum(revenue) if revenue else None,
                      "profit_per_day": sum(profit) if profit else None, "fiat": eco.get("fiat")},
            "prices": eco.get("prices"), "pools": eco.get("pools"),
            "rigs": rigs, "parked": self.hidden_rigs(),
            "schedules": [s for s in self.scheduler.list() if s["enabled"]],
            "last_poll": self.poller.last_cycle_ts,
        }

    def text_status(self) -> str:
        d = self.status_dict()
        f = d["fleet"]
        lines = [f"<b>Fleet</b> · auto-heal: <b>{d['autoheal']['mode']}</b>"
                 + (f" · ⏸ {esc(d['autoheal']['hold'])}" if d["autoheal"]["hold"] else "")]
        if d["hive"]["enabled"]:
            lines.append(f"Hive API: {'up' if d['hive']['up'] else 'DOWN (monitoring continues locally)'}")
        lines.append(" · ".join(f"{ICON.get(k, '')} {k}: {v}" for k, v in sorted(f["counts"].items())))
        lines.append(" · ".join(f"{c} {fmt_hash(h)}" for c, h in f["hashrate_by_coin"].items()) or "no hashrate")
        lines.append(f"Power: {f['power_w']:.0f} W")
        if f["profit_per_day"] is not None:
            lines.append(f"Profit/day: {f['profit_per_day']:.2f} {f['fiat']}")
        lines.append("")
        lines.append(self.text_rigs(["all"]))
        if d["parked"]:
            lines.append(f"\n💤 parked ({len(d['parked'])}): {', '.join(d['parked'])}  (/unhide to restore)")
        return "\n".join(lines)

    def text_rigs(self, names, full: bool = False, problems_only: bool = False) -> str:
        try:
            names = self.expand_rigs(names)
        except ValueError as e:
            return str(e)
        states = self.poller.snapshot()
        out = []
        for n in names:
            st = states.get(n)
            if not st:
                continue
            if problems_only and st.condition not in PROBLEMS:
                continue
            p = f" {st.plug.power:.0f}W" if st.plug and st.plug.ok and st.plug.power is not None else ""
            pct = f" ({100 * st.hashrate / st.target:.0f}%)" if st.target and st.hashrate is not None else ""
            m = " 🛠 maintenance" if self.actions.in_maintenance(n) else ""
            out.append(f"{ICON.get(st.condition, '')} <b>{esc(n)}</b>{m} {fmt_hash(st.hashrate)}{pct}{p} "
                       f"{st.coin} – {esc(st.detail)}")
            if full and st.miner and st.miner.ok:
                for g in st.miner.gpus:
                    out.append(f"   gpu{g.idx} {fmt_hash(g.hashrate)} {g.temp or '-'}°C "
                               f"{g.power or '-'}W fan {g.fan or '-'}{'rpm' if g.fan_unit == 'rpm' else '%'}")
                out.append(f"   {st.miner.miner} {st.miner.version} · {st.algo} · {esc(st.pool)} · "
                           f"up {fmt_duration(st.miner.uptime_s)} · shares {st.miner.accepted}/{st.miner.rejected}")
            if full and st.plug and st.plug.ok:
                out.append(f"   plug {'ON' if st.plug.relay else 'OFF'} {st.plug.voltage}V {st.plug.current}A "
                           f"today {st.plug.energy_today}kWh")
        return "\n".join(out)

    def text_power(self) -> str:
        states = self.poller.snapshot()
        phases: dict[str, float] = {}
        lines = []
        for r in self.cfg.rigs:
            st = states.get(r.name)
            if st and st.plug and st.plug.ok and st.plug.power is not None:
                phases[r.phase or "-"] = phases.get(r.phase or "-", 0) + st.plug.power
                lines.append(f"{esc(r.name)}: {st.plug.power:.0f} W · {st.plug.voltage} V · "
                             f"relay {'ON' if st.plug.relay else 'OFF'}")
        lines.append("")
        lines += [f"phase {p}: {w:.0f} W" for p, w in sorted(phases.items())]
        lines.append(f"<b>total: {sum(phases.values()):.0f} W</b>")
        return "\n".join(lines)

    def text_profit(self) -> str:
        eco = self.economics.snapshot()
        fiat = eco.get("fiat", "eur")
        lines = [f"prices: " + ", ".join(f"{c} {p:.4g}" for c, p in (eco.get("prices") or {}).items())]
        tot = {"rev": 0.0, "cost": 0.0}
        for name, e in sorted(eco["rigs"].items()):
            rev, cost = e.get("revenue_fiat"), e.get("cost_fiat")
            tot["rev"] += rev or 0
            tot["cost"] += cost or 0
            up = e.get("uptime_24h")
            rev_s = "-" if rev is None else f"{rev:.2f}" + (" (est.)" if e.get("revenue_source") == "network" else "")
            cost_s = "-" if cost is None else f"{cost:.2f}"
            up_s = "-" if up is None else f"{100 * up:.0f}%"
            lines.append(f"{esc(name)} {e.get('coin') or ''}: rev {rev_s} · cost {cost_s} · uptime24h {up_s}")
        lines.append(f"<b>total/day: revenue {tot['rev']:.2f} · cost {tot['cost']:.2f} · "
                     f"profit {tot['rev'] - tot['cost']:.2f} {fiat}</b>")
        if not eco["rigs"]:
            lines.append("(no economics data yet)")
        return "\n".join(lines)

    # ---- loops -----------------------------------------------------------------
    def _poll_loop(self):
        interval = float(self.cfg.poll["interval_s"])
        while not self._stop.is_set():
            t0 = time.time()
            try:
                self.poll_now()
                self._housekeeping()
                sd_notify("WATCHDOG=1")
            except Exception:  # noqa: BLE001
                log.exception("poll loop error")
            self._stop.wait(max(1.0, interval - (time.time() - t0)))

    def _housekeeping(self):
        now = time.time()
        if now - self._last_sample >= float(self.cfg.storage["sample_interval_s"]):
            self._last_sample = now
            for st in self.poller.snapshot().values():
                self.store.add_sample(st.name, st.hashrate,
                                      st.plug.power if st.plug and st.plug.ok else None, st.condition,
                                      st.plug.relay if st.plug and st.plug.ok else None)
        if now - self._last_prune > 86400:
            self._last_prune = now
            self.store.prune(int(self.cfg.storage["retention_days"]))
        self._digest()

    def _digest(self):
        at = self.cfg.telegram.get("daily_digest") or ""
        if not at or not self.bot.enabled:
            return
        today = time.strftime("%Y-%m-%d")
        if time.strftime("%H:%M") < at or self.store.get("digest_last") == today:
            return
        self.store.set("digest_last", today)
        since = time.time() - 86400
        acts = self.store.actions(limit=1000, since=since)
        auto = [a for a in acts if a["source"] in ("autoheal", "ai") and a["mode"] in ("on", "dry_run")]
        lines = ["📊 <b>Daily digest</b>"]
        for r in self.cfg.rigs:
            up = self.store.uptime(r.name, since)
            n = sum(1 for a in auto if a["rig"] == r.name)
            lines.append(f"{esc(r.name)}: uptime {'-' if up is None else f'{100 * up:.1f}%'}"
                         + (f" · auto-actions {n}" if n else ""))
        lines.append(f"manual actions: {sum(1 for a in acts if a['source'] not in ('autoheal', 'ai'))}")
        lines.append(self.text_profit())
        self.notify("\n".join(lines))

    def _loop(self, fn, interval_key, initial_delay: float = 0):
        if initial_delay:
            self._stop.wait(initial_delay)
        while not self._stop.is_set():
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("%s failed", getattr(fn, "__name__", fn))
            self._stop.wait(float(interval_key()))

    def start_background(self):
        threading.Thread(target=self._poll_loop, name="poll", daemon=True).start()
        threading.Thread(target=self._loop, args=(self.scheduler.tick, lambda: 20), name="sched",
                         daemon=True).start()
        threading.Thread(target=self._loop, args=(self.economics.refresh,
                                                  lambda: self.cfg.economics.get("interval_s", 900),
                                                  2 * float(self.cfg.poll["interval_s"]) + 15),
                         name="eco", daemon=True).start()
        if self.bot.enabled and self.cfg.telegram.get("receive", True):
            threading.Thread(target=self.bot.run_forever, name="telegram", daemon=True).start()

    def run(self):
        from .web import serve
        srv = serve(self)
        self.start_background()

        def _term(*_):
            log.info("stopping")
            self._stop.set()
            self.bot.stop()
            threading.Thread(target=srv.shutdown, daemon=True).start()

        def _hup(*_):
            try:
                self.reload()
            except Exception as e:  # noqa: BLE001
                log.error("reload failed: %s", e)

        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
        signal.signal(signal.SIGHUP, _hup)
        log.info("mimonade2 listening on %s:%s (%d rigs, auto-heal %s)", self.cfg.server["listen"],
                 self.cfg.server["port"], len(self.cfg.rigs), self.cfg.autoheal["mode"])
        self.store.add_event(None, "info", "start", "mimonade2 started")
        sd_notify("READY=1")
        srv.serve_forever()

