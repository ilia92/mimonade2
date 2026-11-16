"""Local miner API adapters. All hashrates are normalised to H/s.

Reading the miner directly on the LAN means monitoring keeps working during a
HiveOS cloud outage.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field

from ..util import HttpError, http_json, num, tcp_query


@dataclass
class GpuStat:
    idx: int
    name: str = ""
    temp: float | None = None
    fan: float | None = None       # percent or rpm, see fan_unit
    fan_unit: str = "pct"
    power: float | None = None
    hashrate: float | None = None


@dataclass
class MinerStats:
    ok: bool
    miner: str = ""
    version: str = ""
    algo: str = ""
    hashrate: float = 0.0          # H/s, primary algorithm
    pool: str = ""
    wallet: str = ""
    worker: str = ""
    accepted: int | None = None
    rejected: int | None = None
    uptime_s: float | None = None
    gpus: list = field(default_factory=list)
    error: str = ""
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("wallet", None)   # wallets are not exposed over the API
        return d


DEFAULT_PORTS = {"srbminer": 21550, "lolminer": 44444, "rigel": 5000, "bzminer": 4014, "trm": 4028,
                 "wildrig": 60060}
# Alternative default ports tried when none is configured: the WildRig HiveOS custom-miner
# build (wildrig-multi-hiveos, used for versions HiveOS has not packaged yet) listens on 60061.
EXTRA_PORTS = {"wildrig": (60061,)}
PROBE_ORDER = ("srbminer", "wildrig", "lolminer", "rigel", "bzminer", "trm")


def _split_wallet(user: str) -> tuple[str, str]:
    if not user:
        return "", ""
    wallet, _, worker = user.partition(".")
    return wallet, worker


def fetch_srbminer(ip: str, port: int, timeout: float) -> MinerStats:
    d = http_json(f"http://{ip}:{port}/", timeout=timeout)
    algos = d.get("algorithms") or []
    a = algos[0] if algos else {}
    hr = a.get("hashrate") or {}
    total = num(hr.get("1min"), None)
    if total is None:
        total = num((hr.get("gpu") or {}).get("total"), 0.0) + num((hr.get("cpu") or {}).get("total"), 0.0)
    per_gpu = (hr.get("gpu") or {})
    gpus = []
    for g in d.get("gpu_devices") or []:
        key = g.get("device") or f"gpu{g.get('id')}"
        gpus.append(GpuStat(idx=int(g.get("id", len(gpus))), name=g.get("model", ""),
                            temp=num(g.get("temperature")), fan=num(g.get("fan_speed_rpm")),
                            fan_unit="rpm", power=num(g.get("asic_power")),
                            hashrate=num(per_gpu.get(key))))
    pool = a.get("pool") or {}
    wallet, worker = _split_wallet(pool.get("wallet", ""))
    shares = a.get("shares") or {}
    return MinerStats(ok=True, miner="srbminer", version=str(d.get("miner_version", "")),
                      algo=str(a.get("name", "")), hashrate=float(total or 0.0),
                      pool=str(pool.get("pool", "")), wallet=wallet, worker=worker,
                      accepted=shares.get("accepted"), rejected=shares.get("rejected"),
                      uptime_s=num(d.get("mining_time")), gpus=gpus)


def fetch_lolminer(ip: str, port: int, timeout: float) -> MinerStats:
    d = http_json(f"http://{ip}:{port}/summary", timeout=timeout)
    algos = d.get("Algorithms") or []
    a = algos[0] if algos else {}
    factor = num(a.get("Performance_Factor"))
    if factor is None:
        unit = str(a.get("Performance_Unit", "Mh/s")).lower()
        factor = {"h/s": 1, "kh/s": 1e3, "mh/s": 1e6, "gh/s": 1e9, "th/s": 1e12, "g/s": 1,
                  "sol/s": 1}.get(unit, 1e6)
    perf = a.get("Worker_Performance") or []
    gpus = []
    for i, w in enumerate(d.get("Workers") or []):
        gpus.append(GpuStat(idx=int(w.get("Index", i)), name=w.get("Name", ""),
                            temp=num(w.get("Core_Temp")), fan=num(w.get("Fan_Speed")),
                            power=num(w.get("Power")),
                            hashrate=num(perf[i]) * factor if i < len(perf) and num(perf[i]) is not None else None))
    wallet, worker = _split_wallet(str(a.get("User", "")))
    return MinerStats(ok=True, miner="lolminer", version=str(d.get("Software", "")),
                      algo=str(a.get("Algorithm", "")),
                      hashrate=num(a.get("Total_Performance"), 0.0) * factor,
                      pool=str(a.get("Pool", "")), wallet=wallet, worker=worker,
                      accepted=a.get("Total_Accepted"), rejected=a.get("Total_Rejected"),
                      uptime_s=num((d.get("Session") or {}).get("Uptime")), gpus=gpus)


def fetch_rigel(ip: str, port: int, timeout: float) -> MinerStats:
    d = http_json(f"http://{ip}:{port}/", timeout=timeout)
    hr = d.get("hashrate") or {}
    algo, total = "", 0.0
    if isinstance(hr, dict) and hr:
        algo, total = next(iter(hr.items()))
    gpus = []
    for i, g in enumerate(d.get("devices") or []):
        ghr = g.get("hashrate") or {}
        gpus.append(GpuStat(idx=i, name=g.get("name", ""), temp=num((g.get("monitoring_info") or {}).get("core_temperature")),
                            fan=num((g.get("monitoring_info") or {}).get("fan_speed")),
                            power=num((g.get("monitoring_info") or {}).get("power_usage")),
                            hashrate=num(next(iter(ghr.values()), None)) if isinstance(ghr, dict) else None))
    pool = ((d.get("pools") or {}).get(algo) or [{}])[0] if isinstance(d.get("pools"), dict) else {}
    wallet, worker = _split_wallet(str(pool.get("username", "")))
    sol = (d.get("solution_stat") or {}).get(algo) or {}
    return MinerStats(ok=True, miner="rigel", version=str(d.get("version", "")), algo=str(algo),
                      hashrate=num(total, 0.0), pool=str(pool.get("connection_details", {}).get("hostname", "")
                                                          if isinstance(pool.get("connection_details"), dict) else ""),
                      wallet=wallet, worker=worker, accepted=sol.get("accepted"), rejected=sol.get("rejected"),
                      uptime_s=num(d.get("uptime")), gpus=gpus)


def fetch_bzminer(ip: str, port: int, timeout: float) -> MinerStats:
    d = http_json(f"http://{ip}:{port}/status", timeout=timeout)
    total, gpus, algo = 0.0, [], ""
    for i, g in enumerate(d.get("devices") or []):
        hrs = g.get("hashrate") or [0]
        h = num(hrs[0], 0.0)
        total += h
        gpus.append(GpuStat(idx=i, name=g.get("name", ""), temp=num(g.get("core_temp")),
                            fan=num(g.get("fan")), power=num(g.get("power")), hashrate=h))
    pools = d.get("pools") or [{}]
    p = pools[0] if pools else {}
    algo = str(p.get("algorithm", ""))
    wallet, worker = _split_wallet(str(p.get("wallet", "")))
    return MinerStats(ok=True, miner="bzminer", version=str(d.get("bzminer_version", "")), algo=algo,
                      hashrate=total, pool=str(p.get("url", "")), wallet=wallet, worker=worker,
                      accepted=p.get("valid_solutions"), rejected=p.get("rejected_solutions"),
                      uptime_s=num(d.get("uptime_s")), gpus=gpus)


def _wr_rate(vals) -> float | None:
    """WildRig rates are [10s, 60s, 15m] in H/s; prefer the longest non-zero window."""
    if not isinstance(vals, list):
        return num(vals)
    for v in reversed(vals[:3]):
        if num(v):
            return num(v)
    return 0.0 if vals else None


def fetch_wildrig(ip: str, port: int, timeout: float) -> MinerStats:
    """WildRig-Multi (xmrig-style JSON API, default port 60060 in HiveOS)."""
    d = http_json(f"http://{ip}:{port}/", timeout=timeout)
    hr = d.get("hashrate") or {}
    hw = d.get("hwmon") or {}
    res = d.get("results") or {}
    conn = d.get("connection") or {}

    def at(key, i):
        lst = hw.get(key) or []
        return num(lst[i]) if i < len(lst) else None

    gpus = []
    for i, t in enumerate(hr.get("threads") or []):
        gpus.append(GpuStat(idx=i, temp=at("temp", i), fan=at("fan", i), power=at("power", i),
                            hashrate=_wr_rate(t)))
    acc = res.get("shares_good")
    if acc is None and isinstance(res.get("shares_accepted"), list):
        acc = sum(int(num(x, 0)) for x in res["shares_accepted"])
    rej = res.get("shares_rejected")
    if isinstance(rej, list):
        rej = sum(int(num(x, 0)) for x in rej)
    return MinerStats(ok=True, miner="wildrig", version=str(d.get("version", "")),
                      algo=str(d.get("algo", "")), hashrate=float(_wr_rate(hr.get("total")) or 0.0),
                      pool=str(conn.get("pool", "")), worker=str(d.get("worker_id", "")),
                      accepted=acc, rejected=rej, uptime_s=num(d.get("uptime")), gpus=gpus)


_TRM_RE = re.compile(r"(K|M|G)?HS (?:30s|5s|av)=([0-9.]+)")


def fetch_trm(ip: str, port: int, timeout: float) -> MinerStats:
    """TeamRedMiner / sgminer-compatible API (JSON 'summary' command, text fallback)."""
    raw = tcp_query(ip, port, json.dumps({"command": "summary+devs"}).encode(), timeout=timeout)
    text = raw.decode("utf-8", "replace").strip("\x00 \n")
    try:
        d = json.loads(text)
        summ = (d.get("summary") or [{}])[0].get("SUMMARY", [{}])[0]
        hs = None
        for key, f in (("KHS 30s", 1e3), ("MHS 30s", 1e6), ("KHS av", 1e3), ("MHS av", 1e6)):
            if key in summ:
                hs = num(summ[key], 0.0) * f
                break
        gpus = []
        for g in ((d.get("devs") or [{}])[0].get("DEVS") or []):
            gh = num(g.get("KHS 30s"))
            gpus.append(GpuStat(idx=int(g.get("GPU", len(gpus))), temp=num(g.get("Temperature")),
                                fan=num(g.get("Fan Percent")), power=num(g.get("GPU Power")),
                                hashrate=gh * 1e3 if gh is not None else None))
        return MinerStats(ok=True, miner="trm", hashrate=hs or 0.0, accepted=summ.get("Accepted"),
                          rejected=summ.get("Rejected"), uptime_s=num(summ.get("Elapsed")), gpus=gpus)
    except ValueError:
        m = _TRM_RE.search(text)
        if not m:
            raise HttpError("unrecognised TRM response") from None
        f = {"K": 1e3, "M": 1e6, "G": 1e9, None: 1}[m.group(1)]
        return MinerStats(ok=True, miner="trm", hashrate=float(m.group(2)) * f)


ADAPTERS = {
    "srbminer": fetch_srbminer,
    "lolminer": fetch_lolminer,
    "rigel": fetch_rigel,
    "bzminer": fetch_bzminer,
    "trm": fetch_trm,
    "wildrig": fetch_wildrig,
}
ALIASES = {"lol": "lolminer", "teamredminer": "trm", "srb": "srbminer", "srbminer-multi": "srbminer",
           "wildrig-multi": "wildrig", "wildrigmulti": "wildrig"}


def normalize_miner(name: str) -> str:
    n = (name or "auto").lower()
    return ALIASES.get(n, n)


def fetch(miner: str, ip: str, port: int | None, timeout: float) -> MinerStats:
    miner = normalize_miner(miner)
    fn = ADAPTERS.get(miner)
    if fn is None:
        return MinerStats(ok=False, miner=miner, error=f"unsupported miner {miner}")
    ports = [port] if port else [DEFAULT_PORTS[miner], *EXTRA_PORTS.get(miner, ())]
    err = ""
    for p in ports:
        try:
            return fn(ip, p, timeout)
        except (HttpError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
            err = str(e)[:200]
    return MinerStats(ok=False, miner=miner, error=err)


def detect(ip: str, timeout: float, port: int | None = None) -> MinerStats:
    """Try each known API; returns the first one that answers."""
    last = MinerStats(ok=False, error="no miner API answered")
    for m in PROBE_ORDER:
        s = fetch(m, ip, port, timeout)
        if s.ok:
            return s
        last = s
    return MinerStats(ok=False, error=f"no miner API answered ({last.error})")
