"""Persistent state in a single local file via Python's built-in sqlite3 module.

No server and nothing to install: the "database" is one file (default
/var/lib/mimonade2/state.db). `export_json()` dumps everything as plain JSON.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, rig TEXT, level TEXT, kind TEXT, message TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, rig TEXT, action TEXT, source TEXT, level TEXT,
    mode TEXT, ok INTEGER, detail TEXT, incident TEXT);
CREATE INDEX IF NOT EXISTS actions_rig_ts ON actions(rig, ts);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL, action TEXT, rigs TEXT, at TEXT, days TEXT, once INTEGER,
    enabled INTEGER DEFAULT 1, last_run REAL, next_run REAL, note TEXT);
CREATE TABLE IF NOT EXISTS samples (
    ts REAL NOT NULL, rig TEXT NOT NULL, hashrate REAL, power REAL, cond TEXT, relay INTEGER);
CREATE INDEX IF NOT EXISTS samples_rig_ts ON samples(rig, ts);
CREATE TABLE IF NOT EXISTS payouts (
    pool TEXT NOT NULL, coin TEXT, wallet TEXT NOT NULL, ts REAL NOT NULL, amount REAL NOT NULL,
    PRIMARY KEY (pool, wallet, ts, amount));
CREATE INDEX IF NOT EXISTS payouts_ts ON payouts(ts);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    def _exec(self, sql: str, args=()):
        with self._lock:
            return self._db.execute(sql, args)

    def _all(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # ---- events / actions -------------------------------------------------
    def add_event(self, rig: str | None, level: str, kind: str, message: str, data=None) -> int:
        cur = self._exec("INSERT INTO events(ts,rig,level,kind,message,data) VALUES(?,?,?,?,?,?)",
                         (time.time(), rig, level, kind, message, json.dumps(data) if data else None))
        return cur.lastrowid

    def events(self, limit: int = 100, rig: str | None = None, since: float = 0) -> list[dict]:
        if rig:
            return self._all("SELECT * FROM events WHERE rig=? AND ts>=? ORDER BY id DESC LIMIT ?",
                             (rig, since, limit))
        return self._all("SELECT * FROM events WHERE ts>=? ORDER BY id DESC LIMIT ?", (since, limit))

    def add_action(self, rig: str, action: str, source: str, level: str, mode: str,
                   ok: bool | None, detail: str, incident: str | None = None) -> int:
        cur = self._exec(
            "INSERT INTO actions(ts,rig,action,source,level,mode,ok,detail,incident) VALUES(?,?,?,?,?,?,?,?,?)",
            (time.time(), rig, action, source, level, mode,
             None if ok is None else int(ok), detail, incident))
        return cur.lastrowid

    def finish_action(self, action_id: int, ok: bool, detail: str):
        self._exec("UPDATE actions SET ok=?, detail=? WHERE id=?", (int(ok), detail, action_id))

    def actions(self, limit: int = 100, rig: str | None = None, since: float = 0) -> list[dict]:
        if rig:
            return self._all("SELECT * FROM actions WHERE rig=? AND ts>=? ORDER BY id DESC LIMIT ?",
                             (rig, since, limit))
        return self._all("SELECT * FROM actions WHERE ts>=? ORDER BY id DESC LIMIT ?", (since, limit))

    def count_actions(self, rig: str, action: str, since: float, sources=("autoheal", "ai"),
                      modes=("on", "dry_run")) -> int:
        q = ("SELECT COUNT(*) AS n FROM actions WHERE rig=? AND action=? AND ts>=? AND source IN (%s) "
             "AND mode IN (%s)") % (",".join("?" * len(sources)), ",".join("?" * len(modes)))
        return self._all(q, (rig, action, since, *sources, *modes))[0]["n"]

    def last_action(self, rig: str) -> dict | None:
        r = self._all("SELECT * FROM actions WHERE rig=? AND mode != 'refused' ORDER BY id DESC LIMIT 1",
                      (rig,))
        return r[0] if r else None

    def action_totals(self) -> list[dict]:
        return self._all("SELECT rig, action, source, mode, ok, COUNT(*) AS n FROM actions "
                         "GROUP BY rig, action, source, mode, ok")

    # ---- key/value --------------------------------------------------------
    def get(self, key: str, default=None):
        r = self._all("SELECT value FROM kv WHERE key=?", (key,))
        if not r:
            return default
        try:
            return json.loads(r[0]["value"])
        except ValueError:
            return default

    def set(self, key: str, value):
        self._exec("INSERT INTO kv(key,value,updated) VALUES(?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                   (key, json.dumps(value), time.time()))

    def delete(self, key: str):
        self._exec("DELETE FROM kv WHERE key=?", (key,))

    def keys(self, prefix: str) -> list[str]:
        return [r["key"] for r in self._all("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",))]

    # ---- schedules --------------------------------------------------------
    def add_schedule(self, action: str, rigs: list[str], at: str, days: str, once: bool,
                     next_run: float | None, note: str = "") -> int:
        cur = self._exec(
            "INSERT INTO schedules(created,action,rigs,at,days,once,enabled,next_run,note) "
            "VALUES(?,?,?,?,?,?,1,?,?)",
            (time.time(), action, json.dumps(rigs), at, days, int(once), next_run, note))
        return cur.lastrowid

    def schedules(self, enabled_only: bool = False) -> list[dict]:
        rows = self._all("SELECT * FROM schedules %s ORDER BY id" %
                         ("WHERE enabled=1" if enabled_only else ""))
        for r in rows:
            r["rigs"] = json.loads(r["rigs"])
            r["once"] = bool(r["once"])
            r["enabled"] = bool(r["enabled"])
        return rows

    def update_schedule(self, sid: int, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE schedules SET {cols} WHERE id=?", (*fields.values(), sid))

    def delete_schedule(self, sid: int) -> bool:
        return self._exec("DELETE FROM schedules WHERE id=?", (sid,)).rowcount > 0

    # ---- samples (uptime, baselines) ---------------------------------------
    def add_sample(self, rig: str, hashrate, power, cond: str, relay):
        self._exec("INSERT INTO samples(ts,rig,hashrate,power,cond,relay) VALUES(?,?,?,?,?,?)",
                   (time.time(), rig, hashrate, power, cond,
                    None if relay is None else int(bool(relay))))

    def samples(self, rig: str, since: float, limit: int = 2000) -> list[dict]:
        return self._all("SELECT ts,hashrate,power,cond,relay FROM samples WHERE rig=? AND ts>=? "
                         "ORDER BY ts LIMIT ?", (rig, since, limit))

    def uptime(self, rig: str, since: float) -> float | None:
        """Fraction of samples where the rig was OK/DEGRADED, excluding intended-off time."""
        r = self._all("SELECT SUM(cond IN ('ok','degraded')) AS up, "
                      "SUM(cond NOT IN ('off_intended','unknown','booting')) AS n "
                      "FROM samples WHERE rig=? AND ts>=?", (rig, since))[0]
        if not r["n"]:
            return None
        return (r["up"] or 0) / r["n"]

    def hash_median(self, rig: str, since: float) -> float | None:
        rows = self._all("SELECT hashrate FROM samples WHERE rig=? AND ts>=? AND cond='ok' "
                         "AND hashrate > 0 ORDER BY hashrate", (rig, since))
        if len(rows) < 6:
            return None
        return rows[len(rows) // 2]["hashrate"]

    def power_baseline(self, rig: str, since: float) -> float | None:
        """Median power while mining OK - the 'normal' draw for this rig."""
        rows = self._all("SELECT power FROM samples WHERE rig=? AND ts>=? AND cond='ok' "
                         "AND power IS NOT NULL ORDER BY power", (rig, since))
        if len(rows) < 6:
            return None
        return rows[len(rows) // 2]["power"]

    # ---- pool payouts (kept forever: pools only report recent history) ------
    def add_payouts(self, pool: str, coin: str, wallet: str, payments) -> int:
        """Insert (ts, amount) payouts; ones already stored are ignored. Returns how many were new."""
        n = 0
        with self._lock:
            for ts, amount in payments:
                n += self._db.execute("INSERT OR IGNORE INTO payouts(pool,coin,wallet,ts,amount) VALUES(?,?,?,?,?)",
                                      (pool, coin, wallet, float(ts), float(amount))).rowcount
        return n

    def payouts(self, since: float = 0, until: float | None = None) -> list[dict]:
        return self._all("SELECT pool, coin, ts, amount FROM payouts WHERE ts>=? AND ts<? ORDER BY ts",
                         (since, until if until is not None else 1e18))

    def payout_totals(self) -> list[dict]:
        return self._all("SELECT pool, coin, SUM(amount) AS amount, COUNT(*) AS n FROM payouts GROUP BY pool, coin")

    # ---- housekeeping -----------------------------------------------------
    def prune(self, retention_days: int):
        cut = time.time() - retention_days * 86400
        for t in ("events", "actions", "samples"):
            self._exec(f"DELETE FROM {t} WHERE ts < ?", (cut,))

    def export_json(self) -> dict:
        return {
            "kv": {r["key"]: json.loads(r["value"]) for r in self._all("SELECT key,value FROM kv")},
            "schedules": self.schedules(),
            "events": self.events(limit=1000),
            "actions": self.actions(limit=1000),
            "payouts": self.payouts(),
        }
