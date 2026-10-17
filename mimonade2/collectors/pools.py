"""Pool statistics and coin prices.

Pool/wallet/coin are discovered from what each miner reports locally (and from
the Hive flight sheet as a fallback). Earnings come from the pool's public
per-wallet API where one exists; otherwise from `economics.manual_revenue`.
"""

from __future__ import annotations

import time
import urllib.parse

from ..util import HttpError, http_json, log, num

# miner algorithm -> coin symbol (extend via economics.algo_coins)
ALGO_COINS = {
    "pearlhash": "PRL", "quantus": "QTC", "autolykos2": "ERG", "zelhash": "FLUX", "nexapow": "NEXA",
    "sha512_256d_radiant": "RXD", "kawpow": "RVN", "etchash": "ETC", "karlsenhash": "KLS",
    "kheavyhash": "KAS", "fishhash": "IRON", "dynexsolve": "DNX", "xelishashv2": "XEL",
}
# coin symbol -> CoinGecko id (extend via economics.price_ids)
PRICE_IDS = {
    "PRL": "pearl-2", "QTC": "quantus", "QUAN": "quantus", "ERG": "ergo", "FLUX": "zelcash",
    "NEXA": "nexacoin", "CLORE": "clore-ai", "RXD": "radiant", "KAS": "kaspa",
    "ETC": "ethereum-classic", "RVN": "ravencoin", "CLO": "callisto", "XEL": "xelis",
}


# coin symbol -> WhatToMine coin name, for the network-based estimate (extend via economics.network_ids).
# Explicit because WhatToMine tags collide: its "QTC" is Qubitcoin, while miners report Quantus as QTC/QUAN.
NETWORK_IDS = {
    "QUAN": "Quantus", "QTC": "Quantus", "PRL": "Pearl", "KAS": "Kaspa", "ERG": "Ergo", "FLUX": "Flux",
    "NEXA": "Nexa", "RXD": "Radiant", "RVN": "Ravencoin", "ETC": "EthereumClassic", "KLS": "Karlsen",
    "IRON": "IronFish", "XEL": "Xelis", "CLORE": "Clore",
}


class PoolResult(dict):
    """{'pool','coin','wallet_key','hashrate','balance','paid','daily_income','workers':{...},'ts'}"""


def _herominers(host: str, wallet: str, timeout: float) -> PoolResult | None:
    # de.pearl.herominers.com -> pearl
    parts = host.split(".")
    try:
        coin_slug = parts[parts.index("herominers") - 1]
    except (ValueError, IndexError):
        return None
    base = f"https://{coin_slug}.herominers.com/api"
    cfg = (http_json(f"{base}/stats", timeout=timeout) or {}).get("config") or {}
    units = num(cfg.get("coinUnits"), 1.0) or 1.0
    d = http_json(f"{base}/stats_address?{urllib.parse.urlencode({'address': wallet, 'longpoll': 'false'})}",
                  timeout=timeout) or {}
    st = d.get("stats") or {}
    week = time.time() - 7 * 86400
    pays = [(num(ts, 0), num(amt, 0)) for ts, amt in ((d.get("charts") or {}).get("payments") or [])]
    recent = [a for ts, a in pays if ts >= week]
    first_seen = num(st.get("firstSeen"), time.time())
    days = max(1.0, min(7.0, (time.time() - first_seen) / 86400))
    daily = (sum(recent) / units) / days if recent else None
    workers = {w.get("name"): {"hashrate": num(w.get("hashrate")), "last_share": num(w.get("lastShare"))}
               for w in d.get("workers") or []}
    return PoolResult(pool="herominers", coin=str(cfg.get("symbol", "")).upper(),
                      hashrate=num(st.get("hashrate")), balance=num(st.get("balance"), 0) / units,
                      paid=num(st.get("paid"), 0) / units, daily_income=daily, workers=workers,
                      ts=time.time())


ADAPTERS = {"herominers.com": _herominers}


def pool_supported(pool_url: str) -> bool:
    host = _host(pool_url)
    return any(host.endswith(k) for k in ADAPTERS)


def _host(pool_url: str) -> str:
    u = pool_url if "://" in pool_url else f"stratum://{pool_url}"
    return (urllib.parse.urlsplit(u).hostname or "").lower()


def fetch_pool(pool_url: str, wallet: str, timeout: float = 10.0) -> PoolResult | None:
    host = _host(pool_url)
    for suffix, fn in ADAPTERS.items():
        if host.endswith(suffix):
            try:
                return fn(host, wallet, timeout)
            except HttpError as e:
                log.info("pool %s: %s", suffix, e)
                return None
    return None


def fetch_prices(coins: set[str], fiat: str, extra_ids: dict, timeout: float = 10.0) -> dict[str, float]:
    ids = {**PRICE_IDS, **{k.upper(): v for k, v in (extra_ids or {}).items()}}
    wanted = {c: ids[c] for c in coins if c in ids}
    if not wanted:
        return {}
    q = urllib.parse.urlencode({"ids": ",".join(sorted(set(wanted.values()))), "vs_currencies": fiat})
    try:
        d = http_json(f"https://api.coingecko.com/api/v3/simple/price?{q}", timeout=timeout) or {}
    except HttpError as e:
        log.info("price fetch failed: %s", e)
        return {}
    out = {}
    for coin, gid in wanted.items():
        p = num((d.get(gid) or {}).get(fiat))
        if p is not None:
            out[coin] = p
    return out


def fetch_network(coins: set[str], extra_ids: dict, timeout: float = 15.0) -> dict[str, dict]:
    """Network stats from WhatToMine: coin -> {'nethash' (H/s, 24h-smoothed), 'block_reward', 'block_time'}."""
    ids = {**NETWORK_IDS, **{k.upper(): v for k, v in (extra_ids or {}).items()}}
    if not coins:
        return {}
    try:
        d = (http_json("https://whattomine.com/coins.json", timeout=timeout) or {}).get("coins") or {}
    except HttpError as e:
        log.info("network stats fetch failed: %s", e)
        return {}
    by_tag: dict[str, list] = {}
    for c in d.values():
        by_tag.setdefault(str(c.get("tag", "")).upper(), []).append(c)
    out = {}
    for coin in coins:
        if coin in ids:
            c = d.get(ids[coin])
        else:   # unmapped coin: use the tag only if it is unambiguous
            tagged = by_tag.get(coin) or []
            c = tagged[0] if len(tagged) == 1 else None
        if not c or c.get("lagging"):
            continue
        nethash, reward, bt = num(c.get("nethash")), num(c.get("block_reward24") or c.get("block_reward")), \
            num(c.get("block_time"))
        diff, diff24 = num(c.get("difficulty")), num(c.get("difficulty24"))
        if diff and diff24 and nethash:
            nethash *= diff24 / diff    # smooth out single-block difficulty swings
        if nethash and reward and bt:
            out[coin] = {"nethash": nethash, "block_reward": reward, "block_time": bt, "source": "whattomine"}
    return out


def network_daily_coins(hashrate: float, net: dict, fee: float = 0.0) -> float:
    """Expected coins/day for `hashrate` H/s: share of network hashrate x block reward x blocks/day, minus fee."""
    return hashrate / net["nethash"] * net["block_reward"] * 86400 / net["block_time"] * (1 - fee)


def coin_for(algo: str, extra: dict) -> str:
    m = {**ALGO_COINS, **{k.lower(): v.upper() for k, v in (extra or {}).items()}}
    return m.get((algo or "").lower(), "")
