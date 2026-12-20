#!/usr/bin/env python3
"""
Fetches public official daily closing prices / mutual-fund NAVs (zero personal share counts)
and writes anchor.json for daily BPTRX re-anchoring, exact GOOG/xyz:GOOGL basis calibration,
and fresh 1Y historical charts.
"""
import datetime
import json
import pathlib
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "anchor.json"
TICKERS = ["BPTRX", "SPCX", "GOOG", "GOOGL", "LLY", "TSLA"]


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def post_json(url, payload, timeout=15):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_yf_1y(sym):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d"
    res = fetch_json(url)["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    by_date = {}
    for t, c in zip(ts, closes):
        if c is not None:
            d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")
            by_date[d] = round(float(c), 2)
    meta = res.get("meta") or {}
    dates = sorted(by_date.keys())
    last_date = dates[-1] if dates else None
    last_close = by_date[last_date] if last_date else round(float(meta.get("regularMarketPrice", 0)), 2)
    prev_close = by_date[dates[-2]] if len(dates) >= 2 else last_close
    return {
        "lastDate": last_date,
        "close": last_close,
        "prevClose": prev_close,
        "regularMarketTime": meta.get("regularMarketTime"),
        "byDate": by_date,
    }


def calibrate_goog_xyz_basis(goog_close, googl_close, goog_mkt_time):
    """
    Calibrate GOOG / xyz:GOOGL directly using matching 4:00 PM ET close + 8:00 PM ET post-market
    timestamps so both the Class C/A spread AND xyz:GOOGL's perpetual funding basis cancel out.
    """
    spot_ratio = round(goog_close / googl_close, 6) if googl_close else 0.986
    ratios = []
    try:
        # Fetch recent 5m GOOG (including post-market) & 15m xyz:GOOGL candles
        g_int = fetch_json(
            "https://query1.finance.yahoo.com/v8/finance/chart/GOOG?range=5d&interval=5m&includePrePost=true"
        )["chart"]["result"][0]
        g_pts = [
            (int(t), float(c))
            for t, c in zip(g_int.get("timestamp") or [], g_int["indicators"]["quote"][0].get("close") or [])
            if c is not None
        ]

        now_ms = int(time.time() * 1000)
        hl_c15 = post_json(
            "https://api.hyperliquid.xyz/info",
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": "xyz:GOOGL",
                    "interval": "15m",
                    "startTime": now_ms - 96 * 3600 * 1000,
                    "endTime": now_ms,
                },
            },
        )
        # Map candle END timestamp (t + 15m) -> close price
        hl_pts = [(int(c["t"] // 1000) + 900, float(c["c"])) for c in hl_c15]

        def nearest_hl(target_ts):
            best = None
            best_dt = 10**9
            for t, px in hl_pts:
                dt = abs(t - target_ts)
                if dt < best_dt:
                    best_dt = dt
                    best = px
            return best if best_dt <= 1200 else None

        # 1) Regular 4:00 PM ET close match
        if goog_mkt_time:
            hl_at_close = nearest_hl(int(goog_mkt_time))
            if hl_at_close and hl_at_close > 0:
                ratios.append(goog_close / hl_at_close)

        # 2) Latest post-market / intraday match (within last 5m print)
        if g_pts:
            last_gt, last_gp = g_pts[-1]
            hl_at_last = nearest_hl(last_gt)
            if hl_at_last and hl_at_last > 0:
                ratios.append(last_gp / hl_at_last)
    except Exception:
        pass

    if ratios:
        xyz_ratio = round(sum(ratios) / len(ratios), 6)
        # Sanity bound within +-1.2% of spot ratio
        if abs(xyz_ratio - spot_ratio) <= 0.012:
            return xyz_ratio, spot_ratio
    return spot_ratio, spot_ratio


def fetch_coinbase_1y(product="PEARL-USD"):
    url = f"https://api.exchange.coinbase.com/products/{product}/candles?granularity=86400"
    arr = fetch_json(url)
    by_date = {}
    for row in arr:
        d = datetime.datetime.fromtimestamp(int(row[0]), datetime.timezone.utc).strftime("%Y-%m-%d")
        by_date[d] = round(float(row[4]), 4)
    dates = sorted(by_date.keys())
    return {
        "lastDate": dates[-1] if dates else None,
        "close": by_date[dates[-1]] if dates else None,
        "byDate": by_date,
    }


def main():
    fetched = {}
    for sym in TICKERS:
        fetched[sym] = fetch_yf_1y(sym)

    try:
        pearl = fetch_coinbase_1y("PEARL-USD")
    except Exception:
        pearl = {"lastDate": None, "close": None, "byDate": {}}

    bptrx_date = fetched["BPTRX"]["lastDate"]
    bptrx_nav = fetched["BPTRX"]["close"]
    bptrx_prev = fetched["BPTRX"]["prevClose"]

    def close_on_or_before(sym, target_date):
        bd = fetched[sym]["byDate"]
        if target_date in bd:
            return bd[target_date]
        prior = [d for d in sorted(bd.keys()) if d <= target_date]
        return bd[prior[-1]] if prior else fetched[sym]["close"]

    spcx_anchor = close_on_or_before("SPCX", bptrx_date)
    tsla_anchor = close_on_or_before("TSLA", bptrx_date)
    goog_close = fetched["GOOG"]["close"]
    googl_close = fetched["GOOGL"]["close"]
    goog_basis, goog_spot_ratio = calibrate_goog_xyz_basis(
        goog_close, googl_close, fetched["GOOG"].get("regularMarketTime")
    )

    all_dates = sorted(fetched["GOOG"]["byDate"].keys())
    if len(all_dates) > 160:
        dates1y = all_dates[:-65][::2] + all_dates[-65:]
    else:
        dates1y = all_dates

    def align_series(by_date, fallback):
        keys = sorted(by_date.keys())
        first_v = by_date[keys[0]] if keys else fallback
        out = []
        last_v = first_v
        for d in dates1y:
            if d in by_date:
                last_v = by_date[d]
            out.append(last_v)
        return out

    bp_dates = sorted(fetched["BPTRX"]["byDate"].keys())[-10:]
    bptrx_recent = [[d, fetched["BPTRX"]["byDate"][d]] for d in bp_dates]

    anchor = {
        "updatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bptrxDate": bptrx_date,
        "bptrxNav": bptrx_nav,
        "bptrxPrevNav": bptrx_prev,
        "bptrxRecent": bptrx_recent,
        "bptrxAnchorCloses": {
            "SPCX": spcx_anchor,
            "TSLA": tsla_anchor,
        },
        "closes": {
            "BPTRX": bptrx_nav,
            "SPCX": fetched["SPCX"]["close"],
            "GOOG": goog_close,
            "GOOGL": googl_close,
            "LLY": fetched["LLY"]["close"],
            "TSLA": fetched["TSLA"]["close"],
            "PEARL": pearl["close"],
        },
        "googBasis": goog_basis,
        "googSpotRatio": goog_spot_ratio,
        "googBasisDate": fetched["GOOG"]["lastDate"],
        "dates1y": dates1y,
        "s1y": {
            "SPCX": align_series(fetched["SPCX"]["byDate"], fetched["SPCX"]["close"]),
            "GOOG": align_series(fetched["GOOG"]["byDate"], goog_close),
            "LLY": align_series(fetched["LLY"]["byDate"], fetched["LLY"]["close"]),
            "BPTRX": align_series(fetched["BPTRX"]["byDate"], bptrx_nav),
            "TSLA": align_series(fetched["TSLA"]["byDate"], fetched["TSLA"]["close"]),
            "PEARL": align_series(pearl["byDate"], pearl["close"] or 1.62) if pearl["byDate"] else None,
        },
    }

    OUT.write_text(json.dumps(anchor, separators=(",", ":")), encoding="utf-8")
    print(
        f"Wrote {OUT} ({OUT.stat().st_size:,} bytes): "
        f"BPTRX={bptrx_nav} ({bptrx_date}), googBasis={goog_basis} (spot={goog_spot_ratio})"
    )


if __name__ == "__main__":
    main()
