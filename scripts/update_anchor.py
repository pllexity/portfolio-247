#!/usr/bin/env python3
"""
Fetches public official daily closing prices / mutual-fund NAVs (zero personal share counts)
and writes anchor.json for daily BPTRX re-anchoring, GOOG/GOOGL basis updates, and fresh 1Y charts.
"""
import datetime
import json
import pathlib
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "anchor.json"
TICKERS = ["BPTRX", "SPCX", "GOOG", "GOOGL", "LLY", "TSLA"]


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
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
        "byDate": by_date,
    }


def fetch_coinbase_1y(product="PEARL-USD"):
    # Coinbase Exchange allows max 300 daily candles per call
    url = f"https://api.exchange.coinbase.com/products/{product}/candles?granularity=86400"
    arr = fetch_json(url)
    by_date = {}
    for row in arr:
        # [time, low, high, open, close, volume]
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

    # Anchor date is the latest official BPTRX NAV date
    bptrx_date = fetched["BPTRX"]["lastDate"]
    bptrx_nav = fetched["BPTRX"]["close"]
    bptrx_prev = fetched["BPTRX"]["prevClose"]

    # Match SPCX & TSLA official closes on BPTRX's exact NAV date (so rolling delta starts from the exact same close!)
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
    goog_basis = round(goog_close / googl_close, 6) if googl_close else 0.985

    # Build compact aligned 1Y trading-day calendar (every trading day in last 1Y, sampled cleanly to ~160 points)
    all_dates = sorted(fetched["GOOG"]["byDate"].keys())
    if len(all_dates) > 160:
        # Keep every other day for older months + every single day for last 65 trading days (3M)
        older = all_dates[:-65][::2]
        recent = all_dates[-65:]
        dates1y = older + recent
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

    # Last 10 trading-day NAVs for BPTRX so 7D chart stays anchored accurately too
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
    print(f"Wrote {OUT} ({OUT.stat().st_size:,} bytes): BPTRX={bptrx_nav} ({bptrx_date}), SPCX={spcx_anchor}, TSLA={tsla_anchor}, googBasis={goog_basis}")


if __name__ == "__main__":
    main()
