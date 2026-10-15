"""Persistent schedules (replaces `at` + `hdate`).

Time specs: "HH:MM", "sunrise", "sunset", "sunrise+30", "sunset-15" (minutes).
Days: "daily" or comma list of mon,tue,wed,thu,fri,sat,sun.
once=True runs a single time (like the old `at` jobs) and then disables itself.
"""

from __future__ import annotations

import datetime as dt
import math
import re
import time

from .util import log

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SPEC_RE = re.compile(r"^(?:(?P<hm>\d{1,2}:\d{2})|(?P<sun>sunrise|sunset)(?P<off>[+-]\d{1,4})?)$")
SCHEDULE_ACTIONS = ("start", "stop", "power_cycle", "soft_reboot", "miner_restart", "power_on", "power_off")


def sun_times(date: dt.date, lat: float, lon: float) -> tuple[dt.datetime | None, dt.datetime | None]:
    """NOAA sunrise/sunset (UTC-aware datetimes). None in polar day/night."""
    n = date.timetuple().tm_yday
    gamma = 2 * math.pi / 365 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    lat_r = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(lat_r) * math.cos(decl))
              - math.tan(lat_r) * math.tan(decl))
    if cos_ha < -1 or cos_ha > 1:
        return None, None
    ha = math.degrees(math.acos(cos_ha))
    base = dt.datetime(date.year, date.month, date.day, tzinfo=dt.timezone.utc)
    rise = base + dt.timedelta(minutes=720 - 4 * (lon + ha) - eqtime)
    sset = base + dt.timedelta(minutes=720 - 4 * (lon - ha) - eqtime)
    return rise, sset


def validate_spec(at: str) -> str:
    at = (at or "").strip().lower().replace(" ", "")
    m = SPEC_RE.match(at)
    if not m:
        raise ValueError("time must be HH:MM, sunrise[+-min] or sunset[+-min]")
    if m.group("hm"):
        h, mi = map(int, m.group("hm").split(":"))
        if h > 23 or mi > 59:
            raise ValueError("invalid HH:MM")
    return at


def parse_days(days: str | list | None) -> list[int]:
    if not days or days == "daily":
        return list(range(7))
    if isinstance(days, str):
        days = [d.strip() for d in days.split(",")]
    out = []
    for d in days:
        d = str(d).lower()[:3]
        if d not in DAYS:
            raise ValueError(f"unknown day {d!r}")
        out.append(DAYS.index(d))
    return sorted(set(out))


def occurrence(at: str, date: dt.date, lat: float, lon: float) -> dt.datetime | None:
    """Local-time aware datetime when `at` happens on `date`."""
    m = SPEC_RE.match(at)
    local_tz = dt.datetime.now().astimezone().tzinfo
    if m.group("hm"):
        h, mi = map(int, m.group("hm").split(":"))
        return dt.datetime(date.year, date.month, date.day, h, mi).astimezone()
    rise, sset = sun_times(date, lat, lon)
    t = rise if m.group("sun") == "sunrise" else sset
    if t is None:
        return None
    return (t + dt.timedelta(minutes=int(m.group("off") or 0))).astimezone(local_tz)


def next_run(at: str, days, lat: float, lon: float, after: float | None = None) -> float | None:
    after_dt = dt.datetime.fromtimestamp(after or time.time()).astimezone()
    allowed = parse_days(days)
    for i in range(0, 9):
        d = after_dt.date() + dt.timedelta(days=i)
        if d.weekday() not in allowed:
            continue
        occ = occurrence(at, d, lat, lon)
        if occ and occ > after_dt:
            return occ.timestamp()
    return None


class Scheduler:
    def __init__(self, app):
        self.app = app

    def _loc(self):
        loc = self.app.cfg.location
        return float(loc.get("latitude") or 0), float(loc.get("longitude") or 0)

    def create(self, action: str, rigs: list[str], at: str, days="daily", once: bool = True,
               note: str = "") -> dict:
        from .actions import VERBS
        action = VERBS.get(action, action)
        if action not in SCHEDULE_ACTIONS:
            raise ValueError(f"action must be one of {SCHEDULE_ACTIONS}")
        at = validate_spec(at)
        if at.startswith("sun") and self._loc() == (0.0, 0.0):
            raise ValueError("set location.latitude/longitude to use sunrise/sunset")
        parse_days(days)
        rigs = self.app.expand_rigs(rigs)
        nr = next_run(at, days, *self._loc())
        sid = self.app.store.add_schedule(action, rigs, at, days if isinstance(days, str) else ",".join(days),
                                          once, nr, note)
        return self.get(sid)

    def get(self, sid: int) -> dict | None:
        for s in self.app.store.schedules():
            if s["id"] == sid:
                return s
        return None

    def list(self) -> list[dict]:
        return self.app.store.schedules()

    def remove(self, sid) -> int:
        if str(sid) == "all":
            n = 0
            for s in self.app.store.schedules():
                n += self.app.store.delete_schedule(s["id"])
            return n
        return int(self.app.store.delete_schedule(int(sid)))

    def tick(self):
        now = time.time()
        lat, lon = self._loc()
        for s in self.app.store.schedules(enabled_only=True):
            nr = s["next_run"]
            if nr is None:
                nr = next_run(s["at"], s["days"], lat, lon)
                self.app.store.update_schedule(s["id"], next_run=nr)
                continue
            if nr > now:
                continue
            late = now - nr
            if late < 3600:   # skip runs missed by more than an hour (e.g. service was down)
                log.info("schedule %s: %s %s", s["id"], s["action"], s["rigs"])
                for rig in s["rigs"]:
                    self.app.actions.run(rig, s["action"], source="schedule", level="schedule")
                self.app.store.add_event(None, "info", "schedule",
                                         f"schedule #{s['id']} {s['action']} {','.join(s['rigs'])}")
            fields = {"last_run": now}
            if s["once"]:
                fields["enabled"] = 0
                fields["next_run"] = None
            else:
                fields["next_run"] = next_run(s["at"], s["days"], lat, lon, after=now + 60)
            self.app.store.update_schedule(s["id"], **fields)
