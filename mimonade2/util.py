"""Small shared helpers: HTTP JSON client, unit parsing, formatting."""

from __future__ import annotations

import json
import logging
import re
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("mimonade2")

USER_AGENT = "mimonade2"


class HttpError(Exception):
    """Any transport / HTTP / decode failure from http_json()."""


def redact(url: str) -> str:
    """Strip query string and userinfo so tokens/wallets/passwords never reach logs."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
        if p.port:
            host = f"{host}:{p.port}"
        return urllib.parse.urlunsplit((p.scheme, host, p.path, "", ""))
    except ValueError:
        return "<url>"


def http_json(url: str, method: str = "GET", body=None, headers: dict | None = None,
              timeout: float = 5.0):
    """Request a URL and decode the JSON body. Raises HttpError on any failure."""
    h = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read(300).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise HttpError(f"HTTP {e.code} from {redact(url)} {detail}".strip()) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise HttpError(f"{type(e).__name__}: {reason} ({redact(url)})") from None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        raise HttpError(f"invalid JSON from {redact(url)}") from None


def tcp_query(host: str, port: int, payload: bytes, timeout: float = 3.0, limit: int = 65536) -> bytes:
    """Send payload over TCP and read until EOF/limit (cgminer-style APIs)."""
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(payload)
        chunks, total = [], 0
        while total < limit:
            try:
                b = s.recv(8192)
            except socket.timeout:
                break
            if not b:
                break
            chunks.append(b)
            total += len(b)
    return b"".join(chunks)


def ping(host: str, timeout_s: int = 1) -> bool:
    try:
        r = subprocess.run(["ping", "-c", "1", "-W", str(timeout_s), host],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=timeout_s + 2)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


_UNITS = {"": 1.0, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18}


def parse_hashrate(value) -> float | None:
    """'780M' -> 780e6, '1.2 GH/s' -> 1.2e9, 1000 -> 1000.0, 'auto'/None -> None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if s.lower() in ("", "auto", "none"):
        return None
    m = re.fullmatch(r"([0-9]*\.?[0-9]+(?:e[+-]?\d+)?)\s*([kKMGTPE]?)(?:h|H)?(?:/s)?", s)
    if not m:
        raise ValueError(f"cannot parse hashrate {value!r}")
    return float(m.group(1)) * _UNITS[m.group(2).upper()]


def fmt_hash(hs: float | None) -> str:
    if hs is None:
        return "-"
    for unit, f in (("EH/s", 1e18), ("PH/s", 1e15), ("TH/s", 1e12), ("GH/s", 1e9),
                    ("MH/s", 1e6), ("kH/s", 1e3)):
        if abs(hs) >= f:
            return f"{hs / f:.2f} {unit}"
    return f"{hs:.0f} H/s"


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = int(max(0, seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m"
    return f"{s}s"


def now() -> float:
    return time.time()


def num(v, default=None):
    """Best-effort float conversion."""
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default
