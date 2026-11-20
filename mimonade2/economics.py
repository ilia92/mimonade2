"""Revenue / cost / profit per rig from pool APIs (or a network-based estimate), coin prices and plug power."""

from __future__ import annotations

import threading
import time

from .collectors.pools import fetch_network, fetch_pool, fetch_prices, network_daily_coins


class Economics:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.pools: dict[tuple[str, str], dict] = {}
        self.prices: dict[str, float] = {}
        self.network: dict[str, dict] = {}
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
                if res.get("payments"):
                    self.app.store.add_payouts(res["pool"], res.get("coin") or "", wallet, res["payments"])
        coins = {st.coin for st in states.values() if st.coin}
        prices = fetch_prices(coins, self.cfg.get("fiat", "eur"), self.cfg.get("price_ids") or {}) or self.prices
        # network-based estimate for coins whose pool has no API (or no payout history yet)
        need_net = {st.coin for st in states.values() if st.coin and st.hashrate
                    and (pools.get((st.pool, st.wallet)) or {}).get("daily_income") is None}
        network = (fetch_network(need_net, self.cfg.get("network_ids") or {}) or self.network) \
            if need_net and self.cfg.get("network_estimate", True) else {}
        net_fee = float(self.cfg.get("network_fee", 0.01) or 0)
        tariff = float(self.cfg.get("tariff_per_kwh") or 0)
        manual = {k.upper(): float(v) for k, v in (self.cfg.get("manual_revenue") or {}).items()}
        now = time.time()
        rigs = {}
        for st in states.values():
            d = {"coin": st.coin, "revenue_source": None, "revenue_coin": None, "revenue_fiat": None, "cost_fiat": None,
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
                d["revenue_source"] = "pool"
            elif st.coin in manual and st.hashrate:
                d["revenue_fiat"] = manual[st.coin] * st.hashrate
                d["revenue_source"] = "manual"
            elif st.coin in network and st.hashrate:
                d["revenue_coin"] = network_daily_coins(st.hashrate, network[st.coin], net_fee)
                d["revenue_source"] = "network"
            if d["revenue_coin"] is not None and st.coin in prices:
                d["revenue_fiat"] = d["revenue_coin"] * prices[st.coin]
            if pr and st.miner and st.miner.worker:
                d["pool_hashrate"] = (pr.get("workers", {}).get(st.miner.worker) or {}).get("hashrate")
            if d["revenue_fiat"] is not None:
                d["profit_fiat"] = d["revenue_fiat"] - (d["cost_fiat"] or 0)
            d["uptime_24h"] = self.app.store.uptime(st.name, now - 86400)
            d["uptime_7d"] = self.app.store.uptime(st.name, now - 7 * 86400)
            rigs[st.name] = d
        with self.lock:
            self.pools, self.prices, self.rigs, self.ts = pools, prices, rigs, now
            self.network = network or self.network

    def payouts(self, days: float = 30, group: str = "day", tz_offset_h: float = 0.0) -> dict:
        """Stored pool payouts of the last `days` days. group='day' sums them per calendar day
        (UTC shifted by tz_offset_h), group='none' lists each payout. Fiat uses the current coin price."""
        now = time.time()
        rows = self.app.store.payouts(now - days * 86400)
        with self.lock:
            prices = dict(self.prices)
        fiat = self.cfg.get("fiat", "eur")

        def value(coin, amount):
            p = prices.get(coin)
            return amount * p if p is not None else None

        if group == "none":
            items = [{"ts": r["ts"], "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["ts"])),
                      "pool": r["pool"], "coin": r["coin"], "amount": r["amount"],
                      "fiat": value(r["coin"], r["amount"])} for r in rows]
        else:
            off = tz_offset_h * 3600
            days_: dict[tuple, dict] = {}
            for r in rows:
                day0 = (r["ts"] + off) // 86400 * 86400 - off          # local midnight, as a unix ts
                k = (day0, r["pool"], r["coin"])
                d = days_.setdefault(k, {"ts": day0, "date": time.strftime("%Y-%m-%d", time.gmtime(day0 + off)),
                                         "pool": r["pool"], "coin": r["coin"], "amount": 0.0, "count": 0})
                d["amount"] += r["amount"]
                d["count"] += 1
            items = sorted(days_.values(), key=lambda d: (d["ts"], d["pool"], d["coin"]))
            for d in items:
                d["fiat"] = value(d["coin"], d["amount"])
        totals: dict[str, float] = {}
        for r in rows:
            totals[r["coin"]] = totals.get(r["coin"], 0.0) + r["amount"]
        return {"fiat": fiat, "days": days, "group": group, "tz_offset_h": tz_offset_h, "prices": prices,
                "totals": totals, "total_fiat": sum(value(c, a) or 0 for c, a in totals.items()), "payouts": items}

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "ts": self.ts, "fiat": self.cfg.get("fiat", "eur"), "prices": dict(self.prices),
                "pools": [{"pool": k[0].split(":")[0], "coin": v.get("coin"), "balance": v.get("balance"),
                           "paid": v.get("paid"), "daily_income": v.get("daily_income"),
                           "hashrate": v.get("hashrate")} for k, v in self.pools.items()],
                "network": {k: dict(v) for k, v in self.network.items()},
                "rigs": {k: dict(v) for k, v in self.rigs.items()},
            }
