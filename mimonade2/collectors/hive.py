"""HiveOS cloud API (optional secondary source + command channel).

Nothing in mimonade2 depends on Hive being reachable: when it is down we lose
only the Hive hashrate fallback and the Hive command channel.
"""

from __future__ import annotations

import threading
import time

from ..util import HttpError, http_json, log


class HiveClient:
    def __init__(self, api_url: str, token: str, timeout: float = 10.0):
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.up: bool | None = None
        self.last_ok: float | None = None
        self.last_error = ""
        self._workers: dict[int, dict[str, dict]] = {}   # farm -> worker name -> worker json
        self._fs: dict[int, list] = {}
        self._wallets: dict[int, dict[int, str]] = {}   # farm -> wallet id -> address
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _req(self, path: str, method: str = "GET", body=None):
        return http_json(f"{self.api_url}{path}", method=method, body=body,
                         headers={"Authorization": f"Bearer {self.token}"}, timeout=self.timeout)

    def refresh(self, farm_ids) -> bool:
        ok = True
        for farm in sorted(set(f for f in farm_ids if f)):
            try:
                data = self._req(f"/farms/{farm}/workers") or {}
                workers = {w.get("name"): w for w in data.get("data") or []}
                fs = (self._req(f"/farms/{farm}/fs") or {}).get("data") or []
                with self._lock:
                    self._workers[farm] = workers
                    self._fs[farm] = fs
                try:   # optional: lets economics find the wallet when the miner API does not report it
                    wl = (self._req(f"/farms/{farm}/wallets") or {}).get("data") or []
                    with self._lock:
                        self._wallets[farm] = {w.get("id"): str(w.get("wal") or "") for w in wl}
                except HttpError as e:
                    log.info("hive wallets farm=%s: %s", farm, e)
            except HttpError as e:
                ok = False
                self.last_error = str(e)[:200]
                log.warning("hive refresh farm=%s failed: %s", farm, e)
        self.up = ok
        if ok:
            self.last_ok = time.time()
        return ok

    def worker(self, farm_id: int | None, name: str) -> dict | None:
        with self._lock:
            return (self._workers.get(farm_id) or {}).get(name)

    def worker_summary(self, farm_id: int | None, name: str) -> dict | None:
        """Condensed info: online flag, hashrate (H/s), coin, algo, miner, flight sheet."""
        w = self.worker(farm_id, name)
        if not w:
            return None
        hrs = (w.get("miners_summary") or {}).get("hashrates") or []
        h = hrs[0] if hrs else {}
        fs = w.get("flight_sheet") or {}
        coin = h.get("coin") or ""
        wallet = ""
        if fs.get("id"):
            with self._lock:
                for sheet in self._fs.get(farm_id) or []:
                    if sheet.get("id") == fs.get("id") and sheet.get("items"):
                        item = sheet["items"][0]
                        coin = coin or item.get("coin", "")
                        wallet = (self._wallets.get(farm_id) or {}).get(item.get("wal_id"), "")
        return {
            "online": bool((w.get("stats") or {}).get("online")),
            "hashrate": float(h.get("hash") or 0) * 1000.0,   # Hive reports kH/s
            "coin": coin,
            "algo": h.get("algo", ""),
            "miner": h.get("miner", ""),
            "flight_sheet": fs.get("name", ""),
            "wallet": wallet,
            "ts": time.time(),
        }

    def command(self, farm_id: int, worker_id: int, command: str, data: dict | None = None):
        return self._req(f"/farms/{farm_id}/workers/{worker_id}/command", method="POST",
                         body={"command": command, "data": data or {}})

    def reboot(self, farm_id: int, worker_id: int):
        return self.command(farm_id, worker_id, "reboot")

    def shutdown(self, farm_id: int, worker_id: int):
        return self.command(farm_id, worker_id, "shutdown")

    def miner_restart(self, farm_id: int, worker_id: int):
        return self.command(farm_id, worker_id, "exec", {"cmd": "miner restart"})
