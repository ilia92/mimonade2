"""Revenue / cost / profit per rig from pool APIs, coin prices and plug power."""

from __future__ import annotations

import threading
import time

from .collectors.pools import fetch_pool, fetch_prices


class Economics:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.pools: dict[tuple[str, str], dict] = {}
        self.prices: dict[str, float] = {}
        self.rigs: dict[str, dict] = {}
        self.ts = 0.0

    @property
    def cfg(self) -> dict:
        return self.app.cfg.economics

    def refresh(self):
        if not self.cfg.get("enabled", True):
            return
        states = self.app.poller.snapshot()
        groups: dict[tuple[str, str], list] = {}
        for st in states.values():
            if st.pool and st.wallet:
                groups.setdefault((st.pool, st.wallet), []).append(st)
        pools = {}
        for (pool, wallet), _members in groups.items():
            res = fetch_pool(pool, wallet)
            if res:
                pools[(pool, wallet)] = res
        coins = {st.coin for st in states.values() if st.coin}
        prices = fetch_prices(coins, self.cfg.get("fiat", "eur"), self.cfg.get("price_ids") or {}) or self.prices
        tariff = float(self.cfg.get("tariff_per_kwh") or 0)
        manual = {k.upper(): float(v) for k, v in (self.cfg.get("manual_revenue") or {}).items()}
        now = time.time()
        rigs = {}
        for st in states.values():
            d = {"coin": st.coin, "revenue_coin": None, "revenue_fiat": None, "cost_fiat": None,
                 "profit_fiat": None, "pool_hashrate": None, "efficiency": None}
            power = st.plug.power if st.plug and st.plug.ok else None
            if power is not None:
                d["cost_fiat"] = power * 24 / 1000 * tariff
                if st.hashrate and power > 0:
                    d["efficiency"] = st.hashrate / power
            key = (st.pool, st.wallet)
            pr = pools.get(key)
            if pr and pr.get("daily_income") is not None and st.hashrate:
                group_hash = sum(m.hashrate or 0 for m in groups[key]) or st.hashrate
                d["revenue_coin"] = pr["daily_income"] * (st.hashrate / group_hash)
                if st.coin in prices:
                    d["revenue_fiat"] = d["revenue_coin"] * prices[st.coin]
            elif st.coin in manual and st.hashrate:
                d["revenue_fiat"] = manual[st.coin] * st.hashrate
            if pr and st.miner and st.miner.worker:
                d["pool_hashrate"] = (pr.get("workers", {}).get(st.miner.worker) or {}).get("hashrate")
            if d["revenue_fiat"] is not None:
                d["profit_fiat"] = d["revenue_fiat"] - (d["cost_fiat"] or 0)
            d["uptime_24h"] = self.app.store.uptime(st.name, now - 86400)
            d["uptime_7d"] = self.app.store.uptime(st.name, now - 7 * 86400)
            rigs[st.name] = d
        with self.lock:
            self.pools, self.prices, self.rigs, self.ts = pools, prices, rigs, now

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "ts": self.ts, "fiat": self.cfg.get("fiat", "eur"), "prices": dict(self.prices),
                "pools": [{"pool": k[0].split(":")[0], "coin": v.get("coin"), "balance": v.get("balance"),
                           "paid": v.get("paid"), "daily_income": v.get("daily_income"),
                           "hashrate": v.get("hashrate")} for k, v in self.pools.items()],
                "rigs": {k: dict(v) for k, v in self.rigs.items()},
            }
