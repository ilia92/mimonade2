"""Tasmota (Sonoff POW R2 etc.) power plug: energy readings and relay control."""

from __future__ import annotations

import time
import urllib.parse
from dataclasses import asdict, dataclass, field

from ..util import HttpError, http_json, num


@dataclass
class PlugStats:
    ok: bool
    relay: bool | None = None
    power: float | None = None        # W
    voltage: float | None = None      # V
    current: float | None = None      # A
    energy_total: float | None = None  # kWh
    energy_today: float | None = None
    power_factor: float | None = None
    uptime_s: float | None = None     # plug uptime; small + "Power On" => mains came back
    restart_reason: str = ""
    error: str = ""
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


def _url(ip: str, cmnd: str, user: str = "", password: str = "") -> str:
    q = {"cmnd": cmnd}
    if password:
        q["user"] = user or "admin"
        q["password"] = password
    return f"http://{ip}/cm?{urllib.parse.urlencode(q)}"


def _relay_value(v) -> bool | None:
    if isinstance(v, str):
        return v.upper() == "ON"
    if isinstance(v, (int, float)):
        return bool(v)
    return None


def status(ip: str, timeout: float, user: str = "", password: str = "") -> PlugStats:
    try:
        d = http_json(_url(ip, "Status 0", user, password), timeout=timeout) or {}
    except HttpError as e:
        return PlugStats(ok=False, error=str(e)[:200])
    if "WARNING" in d or "Command" in d and d.get("Command") == "Error":
        return PlugStats(ok=False, error=str(d)[:200])
    sts = d.get("StatusSTS") or {}
    relay = _relay_value(sts.get("POWER", sts.get("POWER1")))
    if relay is None:
        relay = _relay_value((d.get("Status") or {}).get("Power"))
    e = (d.get("StatusSNS") or {}).get("ENERGY") or {}
    return PlugStats(ok=True, relay=relay, power=num(e.get("Power")), voltage=num(e.get("Voltage")),
                     current=num(e.get("Current")), energy_total=num(e.get("Total")),
                     energy_today=num(e.get("Today")), power_factor=num(e.get("Factor")),
                     uptime_s=num(sts.get("UptimeSec")),
                     restart_reason=str((d.get("StatusPRM") or {}).get("RestartReason") or ""))


def set_power(ip: str, on: bool, timeout: float, user: str = "", password: str = "") -> bool:
    """Switch the relay; returns the confirmed relay state (raises HttpError on failure)."""
    d = http_json(_url(ip, "Power On" if on else "Power Off", user, password), timeout=timeout) or {}
    state = _relay_value(d.get("POWER", d.get("POWER1")))
    if state is None:
        raise HttpError(f"unexpected Tasmota reply: {str(d)[:120]}")
    return state


def reset_energy(ip: str, timeout: float, user: str = "", password: str = "") -> None:
    for c in ("EnergyTotal 0", "EnergyToday 0", "EnergyYesterday 0"):
        http_json(_url(ip, c, user, password), timeout=timeout)
