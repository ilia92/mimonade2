"""Prometheus text exposition (hand-written, no client library needed)."""

from __future__ import annotations

import re
import time

from . import __version__
from .health import CONDITIONS, LEGACY_ISSUE, OK, DEGRADED

P = "mimonade2_"
# stable numeric codes for state-timeline panels (keep in sync with tools/gen_dashboards.py)
CONDITION_CODES = {"ok": 0, "degraded": 1, "booting": 2, "off_intended": 3, "unknown": 4,
                   "miner_down": 5, "hung": 6, "no_power": 7, "relay_off": 8}


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n")


def _labels(d: dict) -> str:
    if not d:
        return ""
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in d.items()) + "}"


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    f = float(v)
    if f == int(f) and abs(f) < 1e15:
        return str(int(f))
    return repr(f)


class Writer:
    """Collects samples per metric family so each family is emitted as one contiguous group."""

    def __init__(self):
        self._families: dict[str, tuple[str, str, list[str]]] = {}

    def metric(self, name: str, help_: str, typ: str = "gauge"):
        if name not in self._families:
            self._families[name] = (help_, typ, [])

    def sample(self, name: str, labels: dict, value):
        if value is None:
            return
        self._families[name][2].append(f"{name}{_labels(labels)} {_fmt(value)}")

    def text(self) -> str:
        out = []
        for name, (help_, typ, lines) in self._families.items():
            if lines:
                out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", *lines]
        return "\n".join(out) + "\n"


def _legacy_name(name: str) -> str:
    n = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    return n if re.match(r"[a-zA-Z_]", n) else f"_{n}"


def render(app) -> str:
    w = Writer()
    cfg = app.cfg
    states = app.poller.snapshot()
    eco = app.economics.snapshot() if app.economics else {"rigs": {}, "prices": {}, "pools": [], "fiat": "eur"}
    fiat = eco.get("fiat", "eur")

    def g(name, help_, labels, value, typ="gauge"):
        w.metric(P + name, help_, typ)
        w.sample(P + name, labels, value)

    g("build_info", "Build information", {"version": __version__}, 1)
    g("poll_duration_seconds", "Duration of the last poll cycle", {}, round(app.poller.last_cycle_s, 3))
    g("last_poll_timestamp_seconds", "Time of the last completed poll cycle", {}, round(app.poller.last_cycle_ts))
    if app.hive and app.hive.enabled:
        g("hive_up", "HiveOS API reachable (1) or not (0)", {}, 1 if app.hive.up else 0)
    for m in ("off", "dry_run", "on"):
        g("autoheal_mode", "Active auto-heal mode", {"mode": m}, 1 if cfg.autoheal["mode"] == m else 0)
    g("fleet_hold", "1 when auto-heal is paused fleet-wide (mass event)", {}, 1 if app.engine.hold_reason else 0)

    incidents = {i["rig"]: i for i in app.engine.summary()}
    for rig in cfg.rigs:
        st = states.get(rig.name)
        if not st:
            continue
        base = {"rig": rig.name, "phase": rig.phase or "", "coin": st.coin or ""}
        rl = {"rig": rig.name}
        g("rig_hashrate_hs", "Current hashrate (H/s)", base, st.hashrate)
        g("rig_target_hashrate_hs", "Expected hashrate (H/s)", base, st.target)
        for c in CONDITIONS:
            g("rig_condition", "Rig condition (1 = current)", {"rig": rig.name, "condition": c},
              1 if st.condition == c else 0)
        g("rig_condition_code", "Condition as a number (see dashboards' value mappings)", rl,
          CONDITION_CODES.get(st.condition, 4))
        g("rig_issue", "0 ok, 1 degraded, 2 down", rl, LEGACY_ISSUE.get(st.condition, 0))
        g("rig_up", "1 if mining (ok or degraded)", rl, 1 if st.condition in (OK, DEGRADED) else 0)
        g("rig_reachable", "Rig answers on the network", rl, st.reachable)
        g("rig_desired_on", "Rig is wanted ON (not stopped on purpose)", rl, app.actions.desired_on(rig.name))
        g("rig_muted", "Alerts and auto-heal muted", rl, app.engine.muted(rig.name))
        g("rig_maintenance", "Maintenance mode: monitored only, no automatic actions", rl,
          app.actions.in_maintenance(rig.name))
        g("rig_protected", "Excluded from automatic actions", rl, rig.protected or not rig.autoheal)
        inc = incidents.get(rig.name)
        g("rig_incident_open", "Open incident (1) with escalation level label", {**rl, "level": inc["level"] if inc else ""},
          1 if inc else 0)
        g("rig_condition_since_seconds", "Seconds in the current condition", rl, round(time.time() - st.condition_since))
        if st.plug and st.plug.ok:
            p = st.plug
            pl = {"rig": rig.name, "phase": rig.phase or ""}
            g("rig_relay_on", "Plug relay state", pl, p.relay)
            g("rig_power_watts", "Active power (W)", pl, p.power)
            g("rig_voltage_volts", "Voltage (V)", pl, p.voltage)
            g("rig_current_amps", "Current (A)", pl, p.current)
            g("rig_energy_kwh_total", "Plug energy counter (kWh)", pl, p.energy_total, "counter")
            g("rig_energy_today_kwh", "Energy today (kWh)", pl, p.energy_today)
        if rig.has_plug:
            g("rig_plug_up", "Plug reachable", rl, bool(st.plug and st.plug.ok))
        m = st.miner
        if m is not None:
            g("rig_miner_up", "Local miner API answers", {**rl, "miner": m.miner or ""}, m.ok)
        if m and m.ok:
            g("rig_shares_accepted_total", "Accepted shares (miner session)", rl, m.accepted, "counter")
            g("rig_shares_rejected_total", "Rejected shares (miner session)", rl, m.rejected, "counter")
            g("rig_miner_uptime_seconds", "Miner process uptime", rl, m.uptime_s)
            g("rig_info", "Miner/pool info", {**rl, "miner": m.miner, "version": m.version, "algo": m.algo,
                                               "pool": (m.pool or "").split(":")[0]}, 1)
            for gpu in m.gpus:
                gl = {"rig": rig.name, "gpu": str(gpu.idx), "model": gpu.name}
                g("gpu_temp_celsius", "GPU temperature", gl, gpu.temp)
                if gpu.fan_unit == "rpm":
                    g("gpu_fan_rpm", "GPU fan speed (rpm)", gl, gpu.fan)
                else:
                    g("gpu_fan_percent", "GPU fan speed (%)", gl, gpu.fan)
                g("gpu_power_watts", "GPU power (W)", gl, gpu.power)
                g("gpu_hashrate_hs", "GPU hashrate (H/s)", gl, gpu.hashrate)
        for a in ("miner_restart", "soft_reboot", "power_cycle"):
            g("restart_budget_remaining", "Automatic actions left today", {**rl, "action": a},
              app.actions.budget_left(rig.name, a))
        e = eco["rigs"].get(rig.name) or {}
        el = {"rig": rig.name, "coin": st.coin or "", "currency": fiat}
        g("rig_revenue_per_day", "Estimated revenue per day (fiat)", el, e.get("revenue_fiat"))
        g("rig_revenue_coins_per_day", "Estimated revenue per day (coins)", {"rig": rig.name, "coin": st.coin or ""},
          e.get("revenue_coin"))
        g("rig_power_cost_per_day", "Electricity cost per day at current draw (fiat)", el, e.get("cost_fiat"))
        g("rig_profit_per_day", "Estimated profit per day (fiat)", el, e.get("profit_fiat"))
        g("rig_pool_hashrate", "Hashrate as reported by the pool (pool units)", rl, e.get("pool_hashrate"))
        g("rig_efficiency_hs_per_watt", "Hashrate per watt", rl, e.get("efficiency"))
        g("rig_uptime_ratio", "Fraction of time mining while wanted ON", {**rl, "window": "24h"}, e.get("uptime_24h"))
        g("rig_uptime_ratio", "Fraction of time mining while wanted ON", {**rl, "window": "7d"}, e.get("uptime_7d"))

    for coin, price in (eco.get("prices") or {}).items():
        g("coin_price", "Coin price", {"coin": coin, "currency": fiat}, price)
    for p in eco.get("pools") or []:
        pl = {"pool": p["pool"], "coin": p.get("coin") or ""}
        g("pool_balance_coins", "Unpaid balance on the pool", pl, p.get("balance"))
        g("pool_paid_coins_total", "Total paid by the pool", pl, p.get("paid"), "counter")
        g("pool_daily_income_coins", "Average daily payouts (last 7 days)", pl, p.get("daily_income"))
    for row in app.store.payout_totals():
        pl = {"pool": row["pool"], "coin": row["coin"] or ""}
        g("pool_payouts_coins_total", "Sum of pool payouts recorded by mimonade2", pl, row["amount"], "counter")
        g("pool_payouts_total", "Number of pool payouts recorded by mimonade2", pl, row["n"], "counter")

    for row in app.store.action_totals():
        result = "dry_run" if row["mode"] == "dry_run" else ("refused" if row["mode"] == "refused"
                                                              else ("ok" if row["ok"] else "failed"))
        g("actions_total", "Actions executed", {"rig": row["rig"], "action": row["action"],
                                                 "source": row["source"], "result": result}, row["n"], "counter")

    text = w.text()
    if cfg.server.get("legacy_metrics", True):
        text += render_legacy(app, states)
    return text


def render_legacy(app, states) -> str:
    """Exactly the label set the old mimonade exporter produced (dashboards keep working)."""
    out = []
    for rig in app.cfg.rigs:
        st = states.get(rig.name)
        if not st:
            continue
        name = _legacy_name(rig.name)
        cur = (st.coin or "").lower() or rig.legacy_currency
        if st.hashrate is not None and rig.target_hash != 0:
            v = st.hashrate / 1e6     # MH/s, as the old exporter did for non-flux coins
            out.append(f'{name}{{rigs="hash", currency="{_esc(cur)}"}} {_fmt(round(v, 3))}')
        if st.plug and st.plug.ok:
            ph = _esc(rig.phase)
            if st.plug.energy_total is not None:
                out.append(f'sonoff_{name}{{sonoffs="energy", phaseE="{ph}"}} {_fmt(st.plug.energy_total)}')
            if st.plug.power is not None:
                out.append(f'sonoff_{name}{{sonoffs="power", phaseP="{ph}"}} {_fmt(st.plug.power)}')
            if st.plug.voltage is not None:
                out.append(f'sonoff_{name}{{sonoffs="voltage", phaseV="{ph}"}} {_fmt(st.plug.voltage)}')
        out.append(f'issue_{name}{{issues="is_issue"}} {LEGACY_ISSUE.get(st.condition, 0)}')
    return "\n".join(out) + ("\n" if out else "")
