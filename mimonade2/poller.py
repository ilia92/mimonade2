"""Background polling of every rig (miner API, Tasmota plug, ping, Hive cache).

Scrapes of /metrics never trigger live calls - they read the latest snapshot.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .collectors import miners, tasmota
from .collectors.miners import MinerStats
from .collectors.pools import coin_for
from .collectors.tasmota import PlugStats
from .config import Rig
from .util import log, ping


@dataclass
class RigState:
    name: str
    ts: float = 0.0
    miner: MinerStats | None = None
    plug: PlugStats | None = None
    hive: dict | None = None
    reachable: bool | None = None
    hashrate: float | None = None
    hash_source: str = ""          # local | hive | ""
    target: float | None = None
    coin: str = ""
    algo: str = ""
    pool: str = ""
    wallet: str = ""
    condition: str = "unknown"
    condition_since: float = field(default_factory=time.time)
    detail: str = ""
    streak: int = 0

    def to_dict(self) -> dict:
        return {
            "name": self.name, "ts": self.ts, "condition": self.condition,
            "condition_since": self.condition_since, "detail": self.detail,
            "hashrate": self.hashrate, "hash_source": self.hash_source, "target": self.target,
            "coin": self.coin, "algo": self.algo, "pool": self.pool, "reachable": self.reachable,
            "miner": self.miner.to_dict() if self.miner else None,
            "plug": self.plug.to_dict() if self.plug else None,
            "hive": self.hive,
        }


class Poller:
    def __init__(self, app):
        self.app = app
        self.states: dict[str, RigState] = {}
        self.lock = threading.RLock()
        self._detected: dict[str, str] = {}
        self._fails: dict[str, int] = {}
        self._targets: dict[str, tuple[float, float | None]] = {}  # rig -> (computed_at, value)
        self._pool = ThreadPoolExecutor(max_workers=max(2, int(app.cfg.poll["workers"])),
                                        thread_name_prefix="poll")
        self.last_cycle_s = 0.0
        self.last_cycle_ts = 0.0
        self._last_hive = 0.0

    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, RigState]:
        with self.lock:
            return dict(self.states)

    def _target(self, rig: Rig) -> float | None:
        if rig.target_hash is not None:
            return rig.target_hash
        at, val = self._targets.get(rig.name, (0.0, None))
        if time.time() - at > 3600:
            days = float(self.app.cfg.storage.get("target_learn_days", 1))
            val = self.app.store.hash_median(rig.name, time.time() - days * 86400)
            self._targets[rig.name] = (time.time(), val)
        return val

    def _poll_miner(self, rig: Rig, timeout: float) -> MinerStats | None:
        kind = miners.normalize_miner(rig.miner)
        if kind in ("none", "hive") or not rig.ip:
            return None
        if kind != "auto":
            return miners.fetch(kind, rig.ip, rig.miner_port, timeout)
        known = self._detected.get(rig.name)
        if known:
            s = miners.fetch(known, rig.ip, rig.miner_port, timeout)
            if s.ok:
                self._fails[rig.name] = 0
                return s
            self._fails[rig.name] = self._fails.get(rig.name, 0) + 1
            if self._fails[rig.name] < 10:   # re-detect only after repeated failures (miner switched?)
                return s
        s = miners.detect(rig.ip, timeout, rig.miner_port)
        if s.ok:
            self._detected[rig.name] = s.miner
            self._fails[rig.name] = 0
        return s

    def poll_rig(self, rig: Rig) -> RigState:
        cfg = self.app.cfg
        timeout = float(cfg.poll["timeout_s"])
        prev = self.states.get(rig.name)
        st = RigState(name=rig.name, ts=time.time())
        if prev:
            st.condition, st.condition_since, st.streak = prev.condition, prev.condition_since, prev.streak
        st.miner = self._poll_miner(rig, timeout)
        if rig.has_plug:
            st.plug = tasmota.status(rig.tasmota_ip, timeout, rig.tasmota_user, rig.tasmota_password)
        if st.miner is not None and not st.miner.ok and cfg.poll.get("ping") and rig.ip:
            st.reachable = ping(rig.ip)
        elif st.miner is not None and st.miner.ok:
            st.reachable = True
        hive = self.app.hive
        if hive and rig.has_hive:
            st.hive = hive.worker_summary(rig.hive_farm_id, rig.name)
        # hashrate: local first, Hive only as fallback and only if fresh
        if st.miner is not None and st.miner.ok:
            st.hashrate, st.hash_source = st.miner.hashrate, "local"
            st.algo, st.pool, st.wallet = st.miner.algo, st.miner.pool, st.miner.wallet
        elif (st.hive and hive and hive.up and cfg.hive.get("use_for_hashrate") != "never"
              and time.time() - st.hive.get("ts", 0) < 3 * float(cfg.hive["interval_s"])):
            st.hashrate, st.hash_source = st.hive["hashrate"], "hive"
            st.algo = st.hive.get("algo", "")
            if st.reachable is None:
                st.reachable = st.hive.get("online")
        if st.pool and not st.wallet and st.hive:   # e.g. WildRig: its API has no wallet -> flight sheet's
            st.wallet = st.hive.get("wallet", "")
        if not st.pool and prev:     # keep last known pool/wallet for economics
            st.pool, st.wallet = prev.pool, prev.wallet
        st.coin = (rig.coin or (st.hive or {}).get("coin", "")
                   or coin_for(st.algo, cfg.economics.get("algo_coins")) or (prev.coin if prev else "")).upper()
        st.target = self._target(rig)
        return st

    def refresh_hive(self, force: bool = False):
        hive = self.app.hive
        if not hive or not hive.enabled:
            return
        if not force and time.time() - self._last_hive < float(self.app.cfg.hive["interval_s"]):
            return
        self._last_hive = time.time()
        was = hive.up
        hive.refresh([r.hive_farm_id for r in self.app.cfg.rigs if r.has_hive])
        if was is not None and was != hive.up:
            self.app.notify_info(f"HiveOS API is {'reachable again' if hive.up else 'unreachable'} "
                                 f"(monitoring continues locally).", kind="hive")

    def cycle(self):
        t0 = time.time()
        self.refresh_hive()
        rigs = self.app.active_rigs()   # parked (hidden) rigs are not polled
        results = list(self._pool.map(self._safe_poll, rigs))
        with self.lock:
            names = {r.name for r in rigs}
            for st in results:
                if st:
                    self.states[st.name] = st
            for gone in set(self.states) - names:
                del self.states[gone]
        self.last_cycle_s = time.time() - t0
        self.last_cycle_ts = time.time()

    def _safe_poll(self, rig: Rig) -> RigState | None:
        try:
            return self.poll_rig(rig)
        except Exception:  # noqa: BLE001 - one bad rig must not stop the loop
            log.exception("poll %s failed", rig.name)
            return None
