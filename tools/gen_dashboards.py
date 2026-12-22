#!/usr/bin/env python3
"""Generate the mimonade2 Grafana dashboards (grafana/*.json).

Datasource is a dashboard variable (${datasource}), so nothing installation-specific
ends up in the files. Run: python3 tools/gen_dashboards.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from mimonade2.metrics import CONDITION_CODES  # noqa: E402

OUT = os.path.join(os.path.dirname(__file__), "..", "grafana")
DS = {"type": "prometheus", "uid": "${datasource}"}

# reserved status colours (never reused for series identity), always paired with text
STATUS = {"good": "green", "warn": "#E0B400", "bad": "red", "neutral": "#8A96A3", "info": "blue"}
COND_STYLE = {
    "ok": ("OK", STATUS["good"]), "degraded": ("Degraded", STATUS["warn"]),
    "booting": ("Booting", STATUS["info"]), "off_intended": ("Stopped", STATUS["neutral"]),
    "unknown": ("Unknown", "#B0B7BF"), "miner_down": ("Miner down", STATUS["bad"]),
    "hung": ("Hung", "dark-red"), "no_power": ("No power", "purple"), "relay_off": ("Relay off", "orange"),
}


class Board:
    def __init__(self, title, uid, description):
        self.title, self.uid, self.description = title, uid, description
        self.panels, self._id, self._y = [], 1, 0
        self.variables = [{"name": "datasource", "type": "datasource", "query": "prometheus",
                           "label": "Prometheus", "current": {}, "hide": 0}]
        self.annotations = []

    def var_query(self, name, query, label, multi=False, include_all=False, hide=0):
        self.variables.append({
            "name": name, "label": label, "type": "query", "datasource": DS,
            "query": {"query": query, "refId": name}, "definition": query, "refresh": 2,
            "multi": multi, "includeAll": include_all, "sort": 1, "hide": hide, "current": {}})

    def row(self, title):
        self.panels.append({"type": "row", "title": title, "id": self._next(), "collapsed": False,
                            "gridPos": {"h": 1, "w": 24, "x": 0, "y": self._y}, "panels": []})
        self._y += 1
        self._x = 0

    def _next(self):
        self._id += 1
        return self._id

    def add(self, panel, w, h):
        if getattr(self, "_x", 0) + w > 24:
            self._x = 0
            self._y += self._row_h
        panel["id"] = self._next()
        panel["gridPos"] = {"h": h, "w": w, "x": getattr(self, "_x", 0), "y": self._y}
        panel.setdefault("datasource", DS)
        self.panels.append(panel)
        self._x = getattr(self, "_x", 0) + w
        self._row_h = h
        if self._x >= 24:
            self._x = 0
            self._y += h

    def end_row(self):
        if getattr(self, "_x", 0):
            self._y += self._row_h
            self._x = 0

    def json(self):
        return {
            "title": self.title, "uid": self.uid, "description": self.description,
            "tags": ["mimonade2", "mining"], "timezone": "browser", "schemaVersion": 39,
            "refresh": "1m", "time": {"from": "now-24h", "to": "now"}, "editable": True,
            "graphTooltip": 1, "templating": {"list": self.variables},
            "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                      "enable": True, "hide": True, "name": "Annotations & Alerts",
                                      "type": "dashboard", "iconColor": "rgba(0, 211, 255, 1)"},
                                     *self.annotations]},
            "panels": self.panels,
        }


def t(expr, legend="", instant=False, fmt=None):
    d = {"expr": expr, "legendFormat": legend, "refId": "A", "range": not instant, "instant": instant}
    if fmt:
        d["format"] = fmt
    return d


INFINITY = {"type": "yesoreyeram-infinity-datasource", "uid": "${infinity}"}


def payouts_query(root, columns, group="day"):
    """Infinity query against mimonade2's GET /api/v1/payouts (last 30 days).
    columns: [(json selector, field name, infinity type)]"""
    return {"datasource": INFINITY, "type": "json", "source": "url", "parser": "backend", "format": "table",
            "url": "${mimonade2_url}/api/v1/payouts",
            "url_options": {"method": "GET", "data": "", "params": [
                {"key": "days", "value": "30"}, {"key": "group", "value": group},
                {"key": "tz_offset", "value": "${payout_tz}"}]},
            "root_selector": root,
            "columns": [{"selector": s, "text": n, "type": ty} for s, n, ty in columns]}


def targets(*ts):
    out = []
    for i, x in enumerate(ts):
        x = dict(x)
        x["refId"] = chr(ord("A") + i)
        out.append(x)
    return out


def stat(title, exprs, unit="none", thresholds=None, mappings=None, decimals=None, desc="", color_mode="value",
         text_mode="auto", reduce="lastNotNull"):
    return {"type": "stat", "title": title, "description": desc, "targets": targets(*exprs),
            "options": {"reduceOptions": {"calcs": [reduce], "fields": "", "values": False},
                        "colorMode": color_mode, "graphMode": "none", "textMode": text_mode,
                        "justifyMode": "center", "orientation": "auto"},
            "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals, "mappings": mappings or [],
                                         "color": {"mode": "thresholds"},
                                         "thresholds": {"mode": "absolute", "steps": thresholds or
                                                        [{"color": "text", "value": None}]}},
                            "overrides": []}}


def ts(title, exprs, unit="none", desc="", stack=False, min_=None, max_=None, legend_calcs=("lastNotNull", "mean"),
       draw="line", fill=0, thresholds=None, threshold_style="off"):
    return {"type": "timeseries", "title": title, "description": desc, "targets": targets(*exprs),
            "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": list(legend_calcs),
                                   "showLegend": True},
                        "tooltip": {"mode": "multi", "sort": "desc"}},
            "fieldConfig": {"defaults": {
                "unit": unit, "min": min_, "max": max_, "color": {"mode": "palette-classic"},
                "thresholds": {"mode": "absolute", "steps": thresholds or [{"color": "transparent", "value": None}]},
                "custom": {"drawStyle": draw, "lineWidth": 2, "fillOpacity": fill, "pointSize": 8,
                           "showPoints": "never", "spanNulls": 600000, "lineInterpolation": "linear",
                           "axisSoftMin": None, "gradientMode": "none",
                           "thresholdsStyle": {"mode": threshold_style},
                           "stacking": {"mode": "normal" if stack else "none", "group": "A"}}},
                "overrides": []}}


def bargauge(title, exprs, unit="none", thresholds=None, min_=None, max_=None, desc="", mappings=None):
    return {"type": "bargauge", "title": title, "description": desc, "targets": targets(*exprs),
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                        "valueMode": "color", "namePlacement": "left", "sizing": "auto"},
            "fieldConfig": {"defaults": {"unit": unit, "min": min_, "max": max_, "mappings": mappings or [],
                                         "color": {"mode": "thresholds"},
                                         "thresholds": {"mode": "absolute", "steps": thresholds or
                                                        [{"color": "blue", "value": None}]}},
                            "overrides": []}}


def table(title, exprs, desc="", organize=None, overrides=None, unit="none"):
    p = {"type": "table", "title": title, "description": desc, "targets": targets(*exprs),
         "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
         "fieldConfig": {"defaults": {"unit": unit, "custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                         "overrides": overrides or []},
         "transformations": []}
    if organize:
        p["transformations"] = organize
    return p


COND_MAPPINGS = [{"type": "value", "options": {
    str(code): {"text": COND_STYLE[name][0], "color": COND_STYLE[name][1], "index": code}
    for name, code in CONDITION_CODES.items()}}]

HIVE_MAP = [{"type": "value", "options": {"0": {"text": "DOWN (local monitoring continues)", "color": STATUS["warn"]},
                                          "1": {"text": "up", "color": STATUS["good"]}}}]
GOOD_ZERO = [{"color": STATUS["good"], "value": None}, {"color": STATUS["bad"], "value": 1}]
WARN_ZERO = [{"color": STATUS["good"], "value": None}, {"color": STATUS["warn"], "value": 1}]
NEUTRAL = [{"color": "text", "value": None}]


def overview() -> dict:
    b = Board("Mining fleet", "mimonade2-fleet",
              "mimonade2: fleet health, power, auto-heal activity. Data from local miner APIs and smart plugs.")
    b.row("Now")
    cnt = 'count(mimonade2_rig_condition{condition=~"%s"} == 1) or vector(0)'
    b.add(stat("Mining OK", [t(cnt % "ok", instant=True)], thresholds=[{"color": STATUS["good"], "value": None}]), 3, 4)
    b.add(stat("Degraded", [t(cnt % "degraded", instant=True)], thresholds=WARN_ZERO,
               desc="Mining below target by more than the degraded threshold."), 3, 4)
    b.add(stat("Down", [t(cnt % "miner_down|hung|no_power|relay_off", instant=True)], thresholds=GOOD_ZERO,
               desc="Miner down, hung, no power or relay unexpectedly off."), 3, 4)
    b.add(stat("Stopped on purpose", [t(cnt % "off_intended", instant=True)], thresholds=NEUTRAL), 3, 4)
    b.add(stat("Fleet power", [t("sum(mimonade2_rig_power_watts)", instant=True)], unit="suffix: W", decimals=0), 3, 4)
    b.add(stat("Profit / day", [t("sum(mimonade2_rig_profit_per_day)", instant=True)], unit="currencyEUR",
               decimals=2, desc="Revenue (pool payouts, manual, or network estimate) minus electricity at current draw. "
                                "Currency follows economics.fiat."), 3, 4)
    b.add(stat("Auto-heal", [t('max by (mode) (mimonade2_autoheal_mode == 1)', "{{mode}}", instant=True)],
               text_mode="name", thresholds=NEUTRAL, color_mode="none"), 3, 4)
    b.add(stat("HiveOS API", [t("mimonade2_hive_up", instant=True)], mappings=HIVE_MAP, thresholds=NEUTRAL,
               desc="Hive is optional: rigs are monitored locally even when Hive is down."), 3, 4)
    b.end_row()
    b.add({"type": "state-timeline", "title": "Rig condition", "targets": targets(
        t("max by (rig) (mimonade2_rig_condition_code)", "{{rig}}")),
        "options": {"showValue": "never", "mergeValues": True, "alignValue": "left", "rowHeight": 0.8,
                    "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                    "tooltip": {"mode": "single"}},
        "fieldConfig": {"defaults": {"mappings": COND_MAPPINGS, "color": {"mode": "thresholds"},
                                     "thresholds": {"mode": "absolute", "steps": [{"color": "text", "value": None}]},
                                     "custom": {"fillOpacity": 80, "lineWidth": 0}}, "overrides": []}}, 24, 8)
    b.row("Hashrate")
    b.add(ts("Hashrate vs target", [t("100 * max by (rig) (mimonade2_rig_hashrate_hs) / "
                                      "max by (rig) (mimonade2_rig_target_hashrate_hs > 0)", "{{rig}}")],
             unit="percent", min_=0, desc="Each rig as % of its expected hashrate, so rigs on different coins "
                                         "share one axis.", thresholds=[{"color": "transparent", "value": None},
                                                                        {"color": STATUS["warn"], "value": 0}],
             threshold_style="off"), 12, 9)
    b.add(ts("Hashrate by coin", [t("sum by (coin) (mimonade2_rig_hashrate_hs)", "{{coin}}")], unit="Hs",
             desc="Absolute hashrate per coin (units differ between algorithms)."), 12, 9)
    b.add(table("Hashrate targets", [
        t("max by (rig, coin) (mimonade2_rig_hashrate_hs)", instant=True, fmt="table"),
        t("max by (rig, coin) (mimonade2_rig_target_hashrate_hs)", instant=True, fmt="table"),
        t("100 * max by (rig, coin) (mimonade2_rig_hashrate_hs) / "
          "max by (rig, coin) (mimonade2_rig_target_hashrate_hs > 0)", instant=True, fmt="table")],
        desc="Expected hashrate per rig: the fixed target_hash from the config, or for 'auto' the median "
             "healthy hashrate over storage.target_learn_days (default 1 day), recomputed hourly. "
             "No target = not enough history yet (or stopped on purpose).",
        organize=[{"id": "merge", "options": {}},
                  {"id": "organize", "options": {
                      "excludeByName": {"Time": True},
                      "indexByName": {"rig": 0, "coin": 1, "Value #A": 2, "Value #B": 3, "Value #C": 4},
                      "renameByName": {"Value #A": "hashrate", "Value #B": "target",
                                       "Value #C": "% of target"}}}],
        overrides=[
            {"matcher": {"id": "byRegexp", "options": "hashrate|target"}, "properties": [{"id": "unit", "value": "Hs"}]},
            {"matcher": {"id": "byName", "options": "% of target"},
             "properties": [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 0},
                            {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                            {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                                {"color": STATUS["bad"], "value": None}, {"color": STATUS["warn"], "value": 70},
                                {"color": STATUS["good"], "value": 95}]}}]}]), 24, 8)
    b.row("Power")
    b.add(ts("Power per rig", [t("max by (rig) (mimonade2_rig_power_watts)", "{{rig}}")], unit="watt",
             stack=True, fill=30, min_=0), 12, 9)
    b.add(bargauge("Load per phase", [t('sum by (phase) (mimonade2_rig_power_watts)', "phase {{phase}}",
                                        instant=True)], unit="watt", min_=0), 6, 9)
    b.add(ts("Mains voltage", [t("max by (rig) (mimonade2_rig_voltage_volts)", "{{rig}}")], unit="volt",
             legend_calcs=("min", "max"), thresholds=[{"color": "transparent", "value": None},
                                                       {"color": STATUS["warn"], "value": 250}],
             threshold_style="line+area"), 6, 9)
    b.row("Efficiency")
    eff = "max by (rig) (mimonade2_rig_efficiency_hs_per_watt > 0)"
    b.add(bargauge("Efficiency per rig (now)", [t(eff, "{{rig}}")], unit="si:H/s/W", min_=0,
                   desc="Hashrate per watt at the plug. Only comparable between rigs on the same algorithm."), 8, 8)
    b.add(ts("Efficiency per rig", [t(eff, "{{rig}}")], unit="si:H/s/W", min_=0,
             desc="Hashrate per watt at the plug over time - shows the effect of OC changes and miner updates."), 16, 8)
    b.row("Hardware & auto-heal")
    b.add(ts("Hottest GPU per rig", [t("max by (rig) (mimonade2_gpu_temp_celsius)", "{{rig}}")],
             unit="celsius", legend_calcs=("lastNotNull", "max"),
             thresholds=[{"color": "transparent", "value": None}, {"color": STATUS["bad"], "value": 80}],
             threshold_style="line"), 12, 8)
    b.add(bargauge("Hard restarts left today", [t('max by (rig) (mimonade2_restart_budget_remaining'
                                                  '{action="power_cycle"})', "{{rig}}", instant=True)],
                   min_=0, thresholds=[{"color": STATUS["bad"], "value": None}, {"color": STATUS["warn"], "value": 1},
                                       {"color": STATUS["good"], "value": 2}]), 6, 8)
    b.add(table("Actions (last 24h)", [t('sum by (rig, action, source, result) '
                                         '(increase(mimonade2_actions_total[24h])) > 0', instant=True, fmt="table")],
                organize=[{"id": "organize", "options": {"excludeByName": {"Time": True},
                                                         "renameByName": {"Value": "count"}}}]), 6, 8)
    return b.json()


def rig_detail() -> dict:
    b = Board("Mining rig detail", "mimonade2-rig", "mimonade2: one rig in depth (pick it at the top).")
    b.var_query("rig", "label_values(mimonade2_rig_up, rig)", "Rig")
    b.annotations.append({"name": "Actions", "datasource": DS, "enable": True, "iconColor": "orange",
                          "expr": 'sum by (action, source, result) (changes(mimonade2_actions_total{rig="$rig"}[5m])) > 0',
                          "titleFormat": "{{action}}", "textFormat": "{{source}} → {{result}}", "step": "60s"})
    r = '{rig="$rig"}'
    b.row("$rig")
    b.add(stat("Condition", [t(f"mimonade2_rig_condition_code{r}", instant=True)], mappings=COND_MAPPINGS,
               thresholds=NEUTRAL, color_mode="background"), 4, 4)
    b.add(stat("Hashrate / target", [t(f"mimonade2_rig_hashrate_hs{r}", "now", instant=True),
                                     t(f"mimonade2_rig_target_hashrate_hs{r}", "target", instant=True)],
               unit="Hs", desc="Target: fixed target_hash, or for 'auto' the median healthy hashrate over "
                               "storage.target_learn_days (default 1 day), recomputed hourly."), 4, 4)
    b.add(stat("% of target", [t(f"100 * mimonade2_rig_hashrate_hs{r} / mimonade2_rig_target_hashrate_hs{r}",
                                 instant=True)], unit="percent", decimals=0,
               thresholds=[{"color": STATUS["bad"], "value": None}, {"color": STATUS["warn"], "value": 70},
                           {"color": STATUS["good"], "value": 95}]), 4, 4)
    b.add(stat("Power", [t(f"mimonade2_rig_power_watts{r}", instant=True)], unit="suffix: W", decimals=0), 4, 4)
    b.add(stat("Efficiency", [t(f"mimonade2_rig_efficiency_hs_per_watt{r}", instant=True)], unit="si:H/s/W", decimals=0,
               desc="Hashrate per watt (shown as H/s per W)."), 4, 4)
    b.add(stat("Uptime 24h", [t(f'mimonade2_rig_uptime_ratio{{rig="$rig",window="24h"}}', instant=True)],
               unit="percentunit", decimals=1,
               thresholds=[{"color": STATUS["bad"], "value": None}, {"color": STATUS["warn"], "value": 0.9},
                           {"color": STATUS["good"], "value": 0.98}]), 4, 4)
    b.add(ts("Hashrate vs target", [t(f"mimonade2_rig_hashrate_hs{r}", "hashrate"),
                                    t(f"mimonade2_rig_target_hashrate_hs{r}", "target")], unit="Hs", min_=0), 12, 8)
    b.add(ts("Hashrate per GPU", [t(f"mimonade2_gpu_hashrate_hs{r}", "gpu{{gpu}}")], unit="Hs", min_=0), 12, 8)
    b.add(ts("GPU temperature", [t(f"mimonade2_gpu_temp_celsius{r}", "gpu{{gpu}}")], unit="celsius",
             legend_calcs=("lastNotNull", "max")), 8, 8)
    b.add(ts("GPU power", [t(f"mimonade2_gpu_power_watts{r}", "gpu{{gpu}}")], unit="watt"), 8, 8)
    b.add(ts("GPU fan", [t(f"mimonade2_gpu_fan_rpm{r}", "gpu{{gpu}}"),
                         t(f"mimonade2_gpu_fan_percent{r}", "gpu{{gpu}} %")], unit="rotrpm"), 8, 8)
    b.add(ts("Plug power", [t(f"mimonade2_rig_power_watts{r}", "power")], unit="watt", min_=0, fill=15), 8, 8)
    b.add(ts("Plug voltage", [t(f"mimonade2_rig_voltage_volts{r}", "voltage")], unit="volt",
             legend_calcs=("min", "max")), 8, 8)
    b.add(ts("Rejected share rate", [t(f"100 * rate(mimonade2_rig_shares_rejected_total{r}[30m]) / "
                                       f"(rate(mimonade2_rig_shares_accepted_total{r}[30m]) + "
                                       f"rate(mimonade2_rig_shares_rejected_total{r}[30m]))", "rejected %")],
             unit="percent", min_=0), 8, 8)
    b.add({"type": "state-timeline", "title": "Condition history", "targets": targets(
        t(f"mimonade2_rig_condition_code{r}", "$rig")),
        "options": {"showValue": "never", "mergeValues": True, "rowHeight": 0.8,
                    "legend": {"showLegend": False}, "tooltip": {"mode": "single"}},
        "fieldConfig": {"defaults": {"mappings": COND_MAPPINGS, "color": {"mode": "thresholds"},
                                     "thresholds": {"mode": "absolute", "steps": [{"color": "text", "value": None}]},
                                     "custom": {"fillOpacity": 80, "lineWidth": 0}}, "overrides": []}}, 24, 4)
    return b.json()


def economics() -> dict:
    b = Board("Mining economics", "mimonade2-economics",
              "mimonade2: revenue, electricity cost and profit. Revenue uses pool payouts (7-day average) split by "
              "hashrate share; for pools without an API, economics.manual_revenue or an estimate from network "
              "hashrate x block reward (WhatToMine). Amounts in EUR (economics.fiat).")
    b.var_query("coin", "label_values(mimonade2_coin_price, coin)", "Coin", multi=True, include_all=True)
    b.variables += [
        {"name": "infinity", "type": "datasource", "query": "yesoreyeram-infinity-datasource",
         "label": "Infinity (payouts)", "current": {}, "hide": 0},
        {"name": "mimonade2_url", "type": "textbox", "label": "mimonade2 URL (as Grafana's server sees it)",
         "query": "http://localhost:9091", "current": {"text": "http://localhost:9091",
                                                       "value": "http://localhost:9091"}, "hide": 0},
        {"name": "payout_tz", "type": "textbox", "label": "Payout day offset to UTC (h)",
         "query": "0", "current": {"text": "0", "value": "0"}, "hide": 0},
    ]
    b.row("Today")
    b.add(stat("Revenue / day", [t("sum(mimonade2_rig_revenue_per_day)", instant=True)], unit="currencyEUR",
               decimals=2), 6, 4)
    b.add(stat("Electricity / day", [t("sum(mimonade2_rig_power_cost_per_day)", instant=True)], unit="currencyEUR",
               decimals=2, desc="At the current draw and economics.tariff_per_kwh."), 6, 4)
    b.add(stat("Profit / day", [t("sum(mimonade2_rig_profit_per_day)", instant=True)], unit="currencyEUR",
               decimals=2, thresholds=[{"color": STATUS["bad"], "value": None}, {"color": STATUS["good"], "value": 0}]),
          6, 4)
    b.add(stat("Fleet uptime 24h", [t('avg(mimonade2_rig_uptime_ratio{window="24h"} '
                                      'and on(rig) mimonade2_rig_desired_on == 1)', instant=True)],
               unit="percentunit", decimals=1), 6, 4)
    b.add(bargauge("Profit per rig / day", [t("sum by (rig) (mimonade2_rig_profit_per_day)", "{{rig}}",
                                              instant=True)], unit="currencyEUR",
                   thresholds=[{"color": STATUS["bad"], "value": None}, {"color": STATUS["good"], "value": 0}]), 12, 8)
    b.add(ts("Revenue per rig / day", [t("sum by (rig) (mimonade2_rig_revenue_per_day)", "{{rig}}")],
             unit="currencyEUR", min_=0), 12, 8)
    b.row("Payouts")
    # Daily payouts come from GET /api/v1/payouts (Infinity datasource), not Prometheus: a counter
    # difference per day only works for days Prometheus saw from start to end, so it can never show the
    # history the pools reported before mimonade2 was deployed, nor today so far.
    for title, field, unit, desc in (
            ("Payouts per day (coins)", "amount", "none",
             "Coins the pools paid out per day, from the payouts mimonade2 records (pearlhash.xyz "
             "'Auto Payment', HeroMiners payments) via GET /api/v1/payouts. Days start at UTC + $payout_tz h."),
            ("Payouts per day (EUR)", "fiat", "currencyEUR",
             "Daily payouts valued at the current coin price.")):
        p = ts(title, [payouts_query("payouts", [("ts", "Time", "timestamp_epoch_s"), ("coin", "coin", "string"),
                                                  (field, "value", "number")], group="day")],
               unit=unit, desc=desc, stack=True, min_=0, draw="bars", fill=80, legend_calcs=("sum", "mean"))
        p["datasource"] = INFINITY
        p["timeFrom"] = "30d"
        p["hideTimeOverride"] = False
        # long (Time, coin, value) rows -> one series per coin, named after the coin
        p["transformations"] = [{"id": "prepareTimeSeries", "options": {"format": "multi"}}]
        p["fieldConfig"]["defaults"]["displayName"] = "${__field.labels.coin}"
        # each point is the start of its day, so the bar covers the day that follows it
        p["fieldConfig"]["defaults"]["custom"].update({"barAlignment": 1, "lineWidth": 1, "spanNulls": False})
        p["fieldConfig"]["defaults"]["decimals"] = 2
        b.add(p, 9, 8)
    paid = stat("Paid out, last 30 days",
                [payouts_query("", [("total_fiat", "EUR", "number")], group="none")],
                unit="currencyEUR", decimals=2, desc="All payouts of the last 30 days at current coin prices.")
    paid["datasource"] = INFINITY
    b.add(paid, 3, 8)
    b.add(stat("Payouts, last 30 days", [t("sum(mimonade2_pool_payouts_total - mimonade2_pool_payouts_total "
                                           "offset 30d or mimonade2_pool_payouts_total)", instant=True)],
               decimals=0, desc="Number of payout transactions."), 3, 8)
    b.end_row()
    b.row("Coins & pools")
    price = ts("Price $coin", [t('mimonade2_coin_price{coin=~"$coin"}', "{{coin}}")], unit="currencyEUR",
               legend_calcs=("lastNotNull", "min", "max"))
    price["repeat"] = "coin"
    price["repeatDirection"] = "h"
    price["maxPerRow"] = 3
    b.add(price, 8, 7)
    b.end_row()
    b.add(table("Pools", [t("mimonade2_pool_balance_coins", instant=True, fmt="table"),
                          t("mimonade2_pool_daily_income_coins", instant=True, fmt="table"),
                          t("mimonade2_pool_paid_coins_total", instant=True, fmt="table")],
                organize=[{"id": "merge", "options": {}},
                          {"id": "organize", "options": {"excludeByName": {"Time": True, "__name__": True,
                                                                           "instance": True, "job": True},
                                                         "renameByName": {"Value #A": "balance",
                                                                          "Value #B": "coins/day (7d avg)",
                                                                          "Value #C": "paid total"}}}]), 12, 7)
    b.add(bargauge("Uptime 7d", [t('max by (rig) (mimonade2_rig_uptime_ratio{window="7d"})', "{{rig}}",
                                   instant=True)], unit="percentunit", min_=0, max_=1,
                   thresholds=[{"color": STATUS["bad"], "value": None}, {"color": STATUS["warn"], "value": 0.9},
                               {"color": STATUS["good"], "value": 0.98}]), 12, 7)
    return b.json()


def main():
    os.makedirs(OUT, exist_ok=True)
    for name, fn in (("mimonade2-fleet", overview), ("mimonade2-rig-detail", rig_detail),
                     ("mimonade2-economics", economics)):
        path = os.path.join(OUT, f"{name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(fn(), f, indent=2)
            f.write("\n")
        print("wrote", os.path.relpath(path))


if __name__ == "__main__":
    main()
