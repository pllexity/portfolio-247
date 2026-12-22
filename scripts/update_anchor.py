#!/usr/bin/env python3
"""
Fetches public official daily closing prices / mutual-fund NAVs (zero personal share counts)
and writes anchor.json for daily BPTRX re-anchoring, timestamp-synchronized 1m + live NASDAQ
GOOG/xyz:GOOGL basis calibration, and fresh 1Y historical charts.
"""
import datetime
import json
import pathlib
import statistics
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
        "regularMarketPrice": float(meta.get("regularMarketPrice") or last_close),
        "regularMarketTime": meta.get("regularMarketTime"),
        "byDate": by_date,
    }


def parse_cnbc_quote(q):
    if not q:
        return None, 0
    reg_px = float(str(q.get("last") or "0").replace(",", "") or 0)
    status = str(q.get("curmktstatus") or "")
    ext = q.get("ExtendedMktQuote") or {}
    ext_px = float(str(ext.get("last") or "0").replace(",", "") or 0)

    def parse_ts(s):
        if not s:
            return 0
        s = str(s).strip()
        if len(s) >= 5 and (s[-5] in "+-") and s[-4:].isdigit():
            s = s[:-2] + ":" + s[-2:]
        try:
            return int(datetime.datetime.fromisoformat(s).timestamp())
        except Exception:
            return 0

    reg_ts = parse_ts(q.get("last_time"))
    ext_ts = parse_ts(ext.get("last_time"))
    if status != "REG_MKT" and ext_px > 0 and ext_ts > reg_ts:
        return ext_px, ext_ts
    return (reg_px, reg_ts) if reg_px > 0 else (None, 0)


def calibrate_goog_xyz_basis(goog_close, googl_close):
    """
    Reconcile GOOG / xyz:GOOGL with zero timestamp skew using:
    1) Simultaneous live NASDAQ Last Sale (CNBC GOOG & GOOGL) vs live Hyperliquid xyz:GOOGL midPx
    2) Exact minute-aligned 1m GOOG, GOOGL, and xyz:GOOGL bars for median confirmation
    3) 24h-ago synchronized 15m GOOG / xyz:GOOGL basis (googPrevBasis) for 24H chart interpolation
    """
    now_s = int(time.time())
    now_ms = now_s * 1000
    spot_ratio = round(goog_close / googl_close, 6) if googl_close else 0.9862
    perp_ratio = 1.0
    live_xyz_basis = None
    prev_24h_basis = None

    # 1) Simultaneous live quote match (CNBC real-time NASDAQ LS + Hyperliquid xyz allMids)
    try:
        cnbc = fetch_json(
            "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
            "?symbols=GOOG%7CGOOGL&requestMethod=itv&noform=1&partnerId=2&fund=0&exthrs=1&output=json&events=0"
        )
        quotes = {q["symbol"]: q for q in cnbc.get("FormattedQuoteResult", {}).get("FormattedQuote", [])}
        mids = post_json("https://api.hyperliquid.xyz/info", {"type": "allMids", "dex": "xyz"})
        xyz_mid = float(mids.get("xyz:GOOGL") or 0)
        g_px, g_ts = parse_cnbc_quote(quotes.get("GOOG"))
        gl_px, gl_ts = parse_cnbc_quote(quotes.get("GOOGL"))

        if g_px and gl_px and 0.92 < (g_px / gl_px) < 1.08 and abs(g_ts - gl_ts) <= 300:
            spot_ratio = round(g_px / gl_px, 6)
        if g_px and xyz_mid > 0 and (now_s - g_ts) <= 120:
            cand = g_px / xyz_mid
            if 0.92 < cand < 1.08:
                live_xyz_basis = round(cand, 6)
                if gl_px:
                    perp_ratio = round(gl_px / xyz_mid, 6)
    except Exception:
        pass

    # 2) Exact timestamp-aligned 1m bars (last 6 hours) + 15m bars (for 24h-ago prevBasis)
    try:
        g_1m = fetch_json(
            "https://query1.finance.yahoo.com/v8/finance/chart/GOOG?range=1d&interval=1m&includePrePost=true"
        )["chart"]["result"][0]
        gl_1m = fetch_json(
            "https://query1.finance.yahoo.com/v8/finance/chart/GOOGL?range=1d&interval=1m&includePrePost=true"
        )["chart"]["result"][0]
        hl_1m = post_json(
            "https://api.hyperliquid.xyz/info",
            {
                "type": "candleSnapshot",
                "req": {"coin": "xyz:GOOGL", "interval": "1m", "startTime": now_ms - 8 * 3600 * 1000, "endTime": now_ms},
            },
        )
        g_map = {
            int(t): float(c)
            for t, c in zip(g_1m.get("timestamp") or [], g_1m["indicators"]["quote"][0].get("close") or [])
            if c is not None
        }
        gl_map = {
            int(t): float(c)
            for t, c in zip(gl_1m.get("timestamp") or [], gl_1m["indicators"]["quote"][0].get("close") or [])
            if c is not None
        }
        hl_map = {int(c["t"] // 1000): float(c["c"]) for c in hl_1m if float(c["c"]) > 0}

        common_spot = sorted(set(g_map) & set(gl_map))
        if common_spot:
            recent_spot = [g_map[t] / gl_map[t] for t in common_spot[-15:] if 0.92 < (g_map[t] / gl_map[t]) < 1.08]
            if recent_spot and live_xyz_basis is None:
                spot_ratio = round(statistics.median(recent_spot), 6)

        common_xyz = sorted(set(g_map) & set(hl_map))
        if common_xyz and live_xyz_basis is None:
            recent_xyz = [g_map[t] / hl_map[t] for t in common_xyz[-10:] if 0.92 < (g_map[t] / hl_map[t]) < 1.08]
            if recent_xyz:
                # If last bar was within 10 minutes, use median of recent aligned 1m bars;
                # otherwise (overnight/weekend) decay perp premium cleanly to spot_ratio.
                if (now_s - common_xyz[-1]) <= 600:
                    live_xyz_basis = round(statistics.median(recent_xyz), 6)
                    if common_xyz[-1] in gl_map:
                        perp_ratio = round(gl_map[common_xyz[-1]] / hl_map[common_xyz[-1]], 6)
                else:
                    live_xyz_basis = spot_ratio

        # 24h-ago basis from 15m aligned bars
        g_15 = fetch_json(
            "https://query1.finance.yahoo.com/v8/finance/chart/GOOG?range=5d&interval=15m&includePrePost=true"
        )["chart"]["result"][0]
        hl_15 = post_json(
            "https://api.hyperliquid.xyz/info",
            {
                "type": "candleSnapshot",
                "req": {"coin": "xyz:GOOGL", "interval": "15m", "startTime": now_ms - 72 * 3600 * 1000, "endTime": now_ms},
            },
        )
        g15_map = {
            int(t): float(c)
            for t, c in zip(g_15.get("timestamp") or [], g_15["indicators"]["quote"][0].get("close") or [])
            if c is not None
        }
        hl15_map = {int(c["t"] // 1000): float(c["c"]) for c in hl_15 if float(c["c"]) > 0}
        target_24h = now_s - 86400
        cand_24h = sorted((abs(t - target_24h), g15_map[t] / hl15_map[t]) for t in (set(g15_map) & set(hl15_map)))
        if cand_24h and 0.92 < cand_24h[0][1] < 1.08:
            prev_24h_basis = round(cand_24h[0][1], 6)
    except Exception:
        pass

    final_basis = live_xyz_basis if (live_xyz_basis and abs(live_xyz_basis - spot_ratio) <= 0.015) else spot_ratio
    return final_basis, spot_ratio, perp_ratio, (prev_24h_basis or final_basis), now_ms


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
    goog_basis, goog_spot_ratio, goog_perp_ratio, goog_prev_basis, goog_basis_ts = calibrate_goog_xyz_basis(
        goog_close, googl_close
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
        "googPrevBasis": goog_prev_basis,
        "googSpotRatio": goog_spot_ratio,
        "googPerpRatio": goog_perp_ratio,
        "googBasisTs": goog_basis_ts,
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
        f"BPTRX={bptrx_nav} ({bptrx_date}), googBasis={goog_basis} "
        f"(spot={goog_spot_ratio}, perp={goog_perp_ratio}, prev24h={goog_prev_basis})"
    )


if __name__ == "__main__":
    main()
