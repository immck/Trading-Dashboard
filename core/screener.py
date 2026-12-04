"""Binance listing and liquidity/OI screening data."""
from __future__ import annotations

import concurrent.futures
import threading
import time

from . import config as C, feed

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "data": None}


def _safe_float(value):
    try:
        n = float(value)
        return n if n == n and abs(n) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _oi_change(pair: str):
    try:
        rows = feed.get_json(f"{C.BINANCE_FUT}/futures/data/openInterestHist?symbol={pair}&period=15m&limit=97", retries=0, timeout=7)
        if len(rows) < 9:
            return None
        now = _safe_float(rows[-1].get("sumOpenInterestValue"))
        previous = _safe_float(rows[-9].get("sumOpenInterestValue"))
        if now is None or not previous:
            return None
        return (now / previous - 1) * 100
    except Exception:  # noqa: BLE001
        return None


def _accumulation_metrics(pair: str, oi_change_pct=None):
    """Score observable pre-breakout conditions from closed 4h futures candles."""
    try:
        candles = feed.get_json(f"{C.BINANCE_FUT}/fapi/v1/klines?symbol={pair}&interval=4h&limit=50", retries=0, timeout=9)
        bars = [x for x in candles[:-1] if _safe_float(x[4]) and _safe_float(x[7]) is not None]
        if len(bars) < 25:
            return {"accumulation_score": None, "range_pct": None, "taker_buy_pct": None,
                    "volume_ratio": None, "phase": "数据不足"}
        recent = bars[-20:]
        closes = [_safe_float(x[4]) for x in recent]
        highs = [_safe_float(x[2]) for x in recent]
        lows = [_safe_float(x[3]) for x in recent]
        quote_volumes = [_safe_float(x[7]) or 0 for x in recent]
        taker_buy_quotes = [_safe_float(x[10]) or 0 for x in recent]
        mid = sum(closes) / len(closes)
        range_pct = (max(highs) - min(lows)) / mid * 100 if mid else None
        total_quote = sum(quote_volumes)
        taker_buy_pct = sum(taker_buy_quotes) / total_quote * 100 if total_quote else None
        previous_vol = sum(quote_volumes[:15]) / 15
        recent_vol = sum(quote_volumes[-5:]) / 5
        volume_ratio = recent_vol / previous_vol if previous_vol else None
        prior_high = max(_safe_float(x[2]) for x in bars[-21:-1])
        last_close = _safe_float(bars[-1][4])
        phase = "突破确认" if last_close > prior_high and volume_ratio is not None and volume_ratio >= 1.5 else "蓄势观察"

        # Exclude already extended moves from the pre-launch watchlist.
        return_20 = (closes[-1] / closes[0] - 1) * 100 if closes[0] else 0
        score = 0
        if range_pct is not None:
            score += 25 if range_pct <= 12 else 15 if range_pct <= 20 else 0
        if -8 <= return_20 <= 12:
            score += 15
        if taker_buy_pct is not None:
            score += 25 if taker_buy_pct >= 53 else 15 if taker_buy_pct >= 51 else 0
        if volume_ratio is not None:
            score += 20 if 1.2 <= volume_ratio <= 2.5 else 10 if 1.05 <= volume_ratio < 1.2 else 0
        if oi_change_pct is not None:
            score += 15 if oi_change_pct >= 3 else 8 if oi_change_pct >= 1 else 0
        if return_20 > 15:
            score = min(score, 30)
        if phase == "突破确认":
            score = min(score, 40)
        return {"accumulation_score": score, "range_pct": round(range_pct, 2) if range_pct is not None else None,
                "taker_buy_pct": round(taker_buy_pct, 2) if taker_buy_pct is not None else None,
                "volume_ratio": round(volume_ratio, 2) if volume_ratio is not None else None,
                "phase": phase}
    except Exception:  # noqa: BLE001
        return {"accumulation_score": None, "range_pct": None, "taker_buy_pct": None,
                "volume_ratio": None, "phase": "采集失败"}


def _fetch():
    spot_info = feed.get_json(f"{C.BINANCE_SPOT}/api/v3/exchangeInfo?permissions=SPOT", retries=1, timeout=20)
    fut_info = feed.get_json(f"{C.BINANCE_FUT}/fapi/v1/exchangeInfo", retries=1, timeout=20)
    spot_pairs = {s["symbol"]: s.get("baseAsset") for s in spot_info.get("symbols", [])
                  if s.get("status") == "TRADING" and s.get("quoteAsset") in ("USDT", "USDC")}
    fut_pairs = {s["symbol"]: s.get("baseAsset") for s in fut_info.get("symbols", [])
                 if s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"
                 and s.get("contractType") == "PERPETUAL"}
    spot_tickers = feed.get_json(f"{C.BINANCE_SPOT}/api/v3/ticker/24hr", retries=1, timeout=25)
    fut_tickers = feed.get_json(f"{C.BINANCE_FUT}/fapi/v1/ticker/24hr", retries=1, timeout=25)
    try:
        funding_tickers = feed.get_json(f"{C.BINANCE_FUT}/fapi/v1/premiumIndex", retries=1, timeout=20)
    except Exception:  # noqa: BLE001
        funding_tickers = []
    spot_map = {x.get("symbol"): x for x in spot_tickers if x.get("symbol") in spot_pairs}
    fut_map = {x.get("symbol"): x for x in fut_tickers if x.get("symbol") in fut_pairs}
    funding_map = {x.get("symbol"): x for x in funding_tickers if x.get("symbol") in fut_pairs}

    alpha_bases = set()
    alpha_status = "ok"
    try:
        alpha = feed.get_json("https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list", retries=0, timeout=12)
        payload = alpha.get("data") or []
        if isinstance(payload, dict):
            payload = payload.get("list") or payload.get("tokens") or []
        for token in payload:
            sym = str(token.get("symbol") or token.get("tokenSymbol") or "").upper()
            if sym:
                alpha_bases.add(sym)
    except Exception as exc:  # noqa: BLE001
        alpha_status = str(exc)[:180]

    caps, cap_status = {}, "ok"
    try:
        for page in range(1, 5):
            rows = feed.get_json(f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250&page={page}&sparkline=false", retries=0, timeout=18)
            for coin in rows:
                symbol = str(coin.get("symbol") or "").upper()
                market_cap = _safe_float(coin.get("market_cap"))
                if symbol and market_cap:
                    caps.setdefault(symbol, market_cap)
    except Exception as exc:  # noqa: BLE001
        cap_status = str(exc)[:180]

    rows_by_base = {}
    for pair in set(spot_pairs) | set(fut_pairs):
        base = spot_pairs.get(pair) or fut_pairs.get(pair)
        if not base or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        row = rows_by_base.setdefault(base, {"symbol": base, "market_cap": caps.get(base), "spot": False,
                                               "futures": False, "alpha": base in alpha_bases,
                                               "spot_volume": 0.0, "futures_volume": 0.0,
                                               "oi_change_pct": None, "oi_anomaly": False,
                                               "price": None, "change_24h_pct": None, "funding_rate": None})
        if pair in spot_map:
            row["spot"] = True
            row["spot_volume"] = max(row["spot_volume"], _safe_float(spot_map[pair].get("quoteVolume")) or 0)
            if row["price"] is None:
                row["price"] = _safe_float(spot_map[pair].get("lastPrice"))
                row["change_24h_pct"] = _safe_float(spot_map[pair].get("priceChangePercent"))
        if pair in fut_map:
            row["futures"] = True
            row["futures_pair"] = pair
            row["futures_volume"] = max(row["futures_volume"], _safe_float(fut_map[pair].get("quoteVolume")) or 0)
            row["price"] = _safe_float(fut_map[pair].get("lastPrice"))
            row["change_24h_pct"] = _safe_float(fut_map[pair].get("priceChangePercent"))
            row["funding_rate"] = _safe_float((funding_map.get(pair) or {}).get("lastFundingRate"))

    for base in alpha_bases:
        rows_by_base.setdefault(base, {"symbol": base, "market_cap": caps.get(base), "spot": False,
                                       "futures": False, "alpha": True, "spot_volume": 0.0,
                                       "futures_volume": 0.0, "oi_change_pct": None, "oi_anomaly": False,
                                       "price": None, "change_24h_pct": None, "funding_rate": None})

    futures = sorted((r for r in rows_by_base.values() if r["futures"]), key=lambda r: -r["futures_volume"])
    # Bound the public-data fanout; the busiest 120 contracts are the useful screening universe.
    oi_sample = futures[:120]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        changes = list(pool.map(_oi_change, [r.get("futures_pair", r["symbol"] + "USDT") for r in oi_sample]))
    for row, change in zip(oi_sample, changes):
        row["oi_change_pct"] = change
        row["oi_anomaly"] = change is not None and abs(change) >= 10

    # Kline history is costly; calculate accumulation proxies for the top 80 contracts.
    sample = futures[:80]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        metrics = list(pool.map(lambda r: _accumulation_metrics(r.get("futures_pair", r["symbol"] + "USDT"), r.get("oi_change_pct")), sample))
    for row, result in zip(sample, metrics):
        row.update(result)
    for row in rows_by_base.values():
        row.setdefault("accumulation_score", None)
        row.setdefault("range_pct", None)
        row.setdefault("taker_buy_pct", None)
        row.setdefault("volume_ratio", None)
        row.setdefault("phase", "未采集")

    for row in rows_by_base.values():
        row["total_volume"] = row["spot_volume"] + row["futures_volume"]
    rows = sorted(rows_by_base.values(), key=lambda r: -r["total_volume"])
    return {"rows": rows, "updated_at": int(time.time()), "source": {
        "listings": "Binance exchangeInfo", "market_cap": "CoinGecko public markets",
        "market_cap_status": cap_status, "alpha_status": alpha_status,
        "oi_sample": "Binance Futures 15m OI, 2h change; top 120 futures by volume",
        "accumulation_method": "Closed 4h bars: 20-bar range compression, taker-buy quote share, recent volume ratio and 2h OI change; heuristic only",
        "accumulation_sample": "Top 80 futures by 24h quote volume",
    }}


def scan(force: bool = False):
    now = time.time()
    with _lock:
        hit = _cache["data"]
        if hit and not force and now - _cache["at"] < 300:
            return hit
    data = _fetch()
    with _lock:
        _cache.update(at=now, data=data)
    return data
