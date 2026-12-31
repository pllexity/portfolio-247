#!/usr/bin/env python3
"""
Hardened, evergreen daily anchor & calibration job (zero personal share counts).
- Uses America/New_York (EST/EDT DST-safe) calendar dates for all US market & mutual fund bars
- Combines Yahoo Finance 1Y history with real-time CNBC MFQS / NASDAQ Last Sale quotes so BPTRX
  re-anchors immediately at ~6:05 PM ET even when Yahoo's mutual fund daily bar lags by hours
- Includes 3-attempt exponential-backoff HTTP retries and preserves prior anchor data on partial outages
- Calibrates GOOG / xyz:GOOGL live + 1m aligned basis and 24h-ago prevBasis
"""
import datetime
import json
import math
import pathlib
import statistics
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "anchor.json"
TICKERS = ["BPTRX", "SPCX", "GOOG", "GOOGL", "LLY", "TSLA"]
NY_TZ = ZoneInfo("America/New_York")


def request_with_retry(req, timeout=15, attempts=3):
    last_err = None
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i + 1 < attempts:
                time.sleep(1.0 * (2.2 ** i))
    raise last_err


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return request_with_retry(req, timeout=timeout)


def post_json(url, payload, timeout=15):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    return request_with_retry(req, timeout=timeout)


# Split-adjusted SpaceX funding rounds & tender offers (post 10:1 Feb 2022 + 5:1 May 4, 2026 splits)
# Sources: SpaceX Form S-1 (May 2026), SEC Form D filings, Bloomberg/CNBC/Reuters, Nasdaq IPO (Jun 12, 2026)
SPACEX_FUNDING_ROUNDS = [
    ("2019-05-31", 4.28, "$33.3B", "Equity Round"),
    ("2020-02-20", 4.40, "$36B", "Series M"),
    ("2020-08-18", 5.40, "$46B", "Series N"),
    ("2021-02-16", 8.40, "$74B", "Equity Round"),
    ("2021-10-08", 11.20, "$100B", "Secondary Sale"),
    ("2022-05-15", 14.00, "$127B", "Equity Round"),
    ("2023-01-03", 15.40, "$137B", "Equity Round"),
    ("2023-07-13", 16.20, "$150B", "Tender Offer"),
    ("2023-12-13", 19.40, "$180B", "Tender Offer"),
    ("2024-06-27", 22.40, "$210B", "Tender Offer"),
    ("2024-12-11", 37.00, "$350B", "Tender + Buyback"),
    ("2025-07-08", 42.40, "$400B", "Share Sale"),
    ("2025-12-13", 84.20, "$800B", "Tender Offer"),
    ("2026-02-02", 105.32, "$1.25T", "xAI Merger"),
    ("2026-06-11", 135.00, "$1.77T", "IPO Pricing"),
]

ALL_TIME_START = "2020-01-01"
IPO_ANCHOR_DATE = "2026-06-08"
SPACEX_PRE_IPO_NASDAQ_BETA = 2.5
SPACEX_PRE_IPO_STEP_MULT = 1.66
# Smooth pre-IPO portfolio ramp so total equity begins near ~$25k on Jan 1, 2020 and reaches 1.0x by IPO
PORT_PRE_IPO_START_SCALE = 0.249
# Private SpaceX funding/tender rounds between ALL_TIME_START and IPO (excludes xAI stock merger & IPO)
SPACEX_RAISE_DATES = [
    d for d, _, _, lbl in SPACEX_FUNDING_ROUNDS
    if ALL_TIME_START <= d <= "2025-12-31" and lbl not in ("xAI Merger", "IPO Pricing")
]


def _iso_to_ord(iso):
    y, m, d = map(int, iso.split("-"))
    return datetime.date(y, m, d).toordinal()


def _interp_log_curve(pts, ord_t):
    """Linearly interpolate sorted (ordinal, ln(price)) points."""
    if not pts:
        return None
    if ord_t <= pts[0][0]:
        return pts[0][1]
    if ord_t >= pts[-1][0]:
        return pts[-1][1]
    lo, hi = 0, len(pts) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if pts[mid][0] <= ord_t:
            lo = mid
        else:
            hi = mid
    t0, l0 = pts[lo]
    t1, l1 = pts[hi]
    if t1 == t0:
        return l0
    return l0 + (l1 - l0) * ((ord_t - t0) / (t1 - t0))


def interpolate_spacex_price(iso_date, ixic_val=None, ixic_pts=None, beta=SPACEX_PRE_IPO_NASDAQ_BETA):
    """
    Simulate pre-IPO SpaceX split-adjusted price between official funding rounds using a
    detrended Nasdaq Composite (^IXIC) log-bridge scaled by `beta` (2.5x Nasdaq volatility).
    Hits every funding round price exactly on round dates and transitions cleanly into IPO.
    """
    t = _iso_to_ord(iso_date)
    pts = [(_iso_to_ord(d), px) for d, px, _, _ in SPACEX_FUNDING_ROUNDS]
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for i in range(len(pts) - 1):
        t0, p0 = pts[i]
        t1, p1 = pts[i + 1]
        if t0 <= t <= t1:
            frac = (t - t0) / max(1, t1 - t0)
            p_base = p0 + (p1 - p0) * frac
            if beta and ixic_pts:
                l_cur = math.log(ixic_val) if (ixic_val and ixic_val > 0) else _interp_log_curve(ixic_pts, t)
                l0 = _interp_log_curve(ixic_pts, t0)
                l1 = _interp_log_curve(ixic_pts, t1)
                if l_cur is not None and l0 is not None and l1 is not None:
                    dev = l_cur - (l0 + (l1 - l0) * frac)
                    mult = math.exp(max(-1.4, min(1.4, beta * dev)))
                    return round(max(0.5, p_base * mult), 2)
            return round(p_base, 2)
    return pts[-1][1]


def fetch_ixic_series(rng, interval):
    """Fetch Nasdaq Composite (^IXIC) bars for pre-IPO SpaceX 2.5x volatility bridge."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5EIXIC?range={rng}&interval={interval}"
    res = fetch_json(url)["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    pts = []
    by_bar = {}
    for t, c in zip(ts, closes):
        if c is not None and float(c) > 0:
            d = datetime.datetime.fromtimestamp(int(t), NY_TZ).strftime("%Y-%m-%d")
            val = float(c)
            if interval == "1wk":
                y, m, day = map(int, d.split("-"))
                fri = (datetime.date(y, m, day) + datetime.timedelta(days=4)).isoformat()
                pts.append((_iso_to_ord(fri), math.log(val)))
                if d == "2019-12-30":
                    by_bar[ALL_TIME_START] = val
                elif d >= ALL_TIME_START:
                    by_bar[d] = val
            else:
                pts.append((_iso_to_ord(d), math.log(val)))
                by_bar[d] = val
    pts.sort(key=lambda x: x[0])
    return pts, by_bar


def fetch_yf_all_weekly(sym):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=10y&interval=1wk"
    res = fetch_json(url)["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    by_date = {}
    for t, c in zip(ts, closes):
        if c is not None and float(c) > 0:
            d = datetime.datetime.fromtimestamp(int(t), NY_TZ).strftime("%Y-%m-%d")
            # Week of 2019-12-30 spans Dec 30 - Jan 3 -> exact opening week of Jan 1, 2020
            if d == "2019-12-30":
                by_date[ALL_TIME_START] = round(float(c), 2)
            elif d >= ALL_TIME_START:
                by_date[d] = round(float(c), 2)
    return by_date


def fetch_yf_1y(sym):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d"
    res = fetch_json(url)["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    by_date = {}
    for t, c in zip(ts, closes):
        if c is not None and float(c) > 0:
            # Bucket in America/New_York so US market bars never roll across midnight UTC
            d = datetime.datetime.fromtimestamp(int(t), NY_TZ).strftime("%Y-%m-%d")
            by_date[d] = round(float(c), 2)
    meta = res.get("meta") or {}
    rmp = meta.get("regularMarketPrice")
    rmt = meta.get("regularMarketTime")
    if rmp and rmt and float(rmp) > 0:
        rm_date = datetime.datetime.fromtimestamp(int(rmt), NY_TZ).strftime("%Y-%m-%d")
        if rm_date not in by_date:
            by_date[rm_date] = round(float(rmp), 2)
    dates = sorted(by_date.keys())
    last_date = dates[-1] if dates else None
    last_close = by_date[last_date] if last_date else round(float(rmp or 0), 2)
    prev_close = by_date[dates[-2]] if len(dates) >= 2 else last_close
    return {
        "lastDate": last_date,
        "close": last_close,
        "prevClose": prev_close,
        "regularMarketPrice": float(rmp or last_close),
        "regularMarketTime": rmt,
        "byDate": by_date,
    }


def parse_cnbc_ts_and_date(s):
    if not s:
        return 0, None
    s = str(s).strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            dt = datetime.datetime.strptime(s, "%Y-%m-%d").replace(hour=18, minute=0, tzinfo=NY_TZ)
            return int(dt.timestamp()), s
        except Exception:
            return 0, None
    if len(s) >= 5 and (s[-5] in "+-") and s[-4:].isdigit():
        s = s[:-2] + ":" + s[-2:]
    try:
        dt = datetime.datetime.fromisoformat(s)
        ny_date = dt.astimezone(NY_TZ).strftime("%Y-%m-%d")
        return int(dt.timestamp()), ny_date
    except Exception:
        return 0, None


def parse_cnbc_quote(q):
    if not q:
        return None, 0, None, (None, None)
    reg_px = float(str(q.get("last") or "0").replace(",", "") or 0)
    prev_px = float(str(q.get("previous_day_closing") or "0").replace(",", "") or 0)
    status = str(q.get("curmktstatus") or "")
    ext = q.get("ExtendedMktQuote") or {}
    ext_px = float(str(ext.get("last") or "0").replace(",", "") or 0)
    ext_type = str(ext.get("type") or "")

    reg_ts, reg_date = parse_cnbc_ts_and_date(q.get("last_time"))
    ext_ts, ext_date = parse_cnbc_ts_and_date(ext.get("last_time"))
    # During CNBC's evening POST_MKT rollover, last_time can briefly show prior session date while
    # last != previous_day_closing and POST_MKT ExtendedMktQuote carries today's session date.
    if ext_type == "POST_MKT" and ext_date and (not reg_date or ext_date > reg_date) and reg_px > 0 and prev_px > 0 and abs(reg_px - prev_px) > 1e-6:
        reg_date = ext_date
    active_px, active_ts = (reg_px, reg_ts) if reg_px > 0 else (None, 0)
    if status != "REG_MKT" and ext_px > 0 and ext_ts > reg_ts:
        active_px, active_ts = ext_px, ext_ts
    return active_px, active_ts, (reg_px if reg_px > 0 else None), (reg_date, prev_px if prev_px > 0 else None)


def fetch_cnbc_batch(symbols):
    joined = "%7C".join(symbols)
    url = (
        "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
        f"?symbols={joined}&requestMethod=itv&noform=1&partnerId=2&fund=0&exthrs=1&output=json&events=0"
    )
    d = fetch_json(url)
    return {q["symbol"]: q for q in d.get("FormattedQuoteResult", {}).get("FormattedQuote", []) if q.get("symbol")}


def calibrate_goog_xyz_basis(goog_close, googl_close, cnbc_quotes=None):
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

    try:
        quotes = cnbc_quotes or fetch_cnbc_batch(["GOOG", "GOOGL"])
        mids = post_json("https://api.hyperliquid.xyz/info", {"type": "allMids", "dex": "xyz"})
        xyz_mid = float(mids.get("xyz:GOOGL") or 0)
        g_px, g_ts, _, _ = parse_cnbc_quote(quotes.get("GOOG"))
        gl_px, gl_ts, _, _ = parse_cnbc_quote(quotes.get("GOOGL"))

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
                if (now_s - common_xyz[-1]) <= 600:
                    live_xyz_basis = round(statistics.median(recent_xyz), 6)
                    if common_xyz[-1] in gl_map:
                        perp_ratio = round(gl_map[common_xyz[-1]] / hl_map[common_xyz[-1]], 6)
                else:
                    live_xyz_basis = spot_ratio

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
    prior = {}
    if OUT.exists():
        try:
            prior = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            prior = {}

    fetched = {}
    for sym in TICKERS:
        fetched[sym] = fetch_yf_1y(sym)

    # Merge fresh CNBC MFQS / NASDAQ regular-session closes if Yahoo Finance's daily bar lags
    cnbc_quotes = {}
    try:
        cnbc_quotes = fetch_cnbc_batch(TICKERS)
        for sym in TICKERS:
            q = cnbc_quotes.get(sym)
            _, _, reg_px, (reg_date, prev_px) = parse_cnbc_quote(q)
            if reg_px and reg_date:
                bd = fetched[sym]["byDate"]
                if reg_date > (fetched[sym]["lastDate"] or ""):
                    bd[reg_date] = round(reg_px, 2)
                    dates = sorted(bd.keys())
                    fetched[sym]["lastDate"] = dates[-1]
                    fetched[sym]["close"] = bd[dates[-1]]
                    fetched[sym]["prevClose"] = prev_px or (bd[dates[-2]] if len(dates) >= 2 else bd[dates[-1]])
    except Exception:
        pass

    try:
        pearl = fetch_coinbase_1y("PEARL-USD")
    except Exception:
        prev_pearl_close = prior.get("closes", {}).get("PEARL")
        pearl = {"lastDate": None, "close": prev_pearl_close, "byDate": {}}

    bptrx_date = fetched["BPTRX"]["lastDate"]
    bptrx_nav = fetched["BPTRX"]["close"]
    bptrx_prev = fetched["BPTRX"]["prevClose"]

    def close_on_or_before(sym, target_date):
        bd = fetched[sym]["byDate"]
        if target_date in bd:
            return bd[target_date]
        prior_dates = [d for d in sorted(bd.keys()) if d <= target_date]
        return bd[prior_dates[-1]] if prior_dates else fetched[sym]["close"]

    spcx_anchor = close_on_or_before("SPCX", bptrx_date)
    tsla_anchor = close_on_or_before("TSLA", bptrx_date)
    goog_close = fetched["GOOG"]["close"]
    googl_close = fetched["GOOGL"]["close"]
    goog_basis, goog_spot_ratio, goog_perp_ratio, goog_prev_basis, goog_basis_ts = calibrate_goog_xyz_basis(
        goog_close, googl_close, cnbc_quotes=cnbc_quotes
    )

    all_dates = sorted(fetched["GOOG"]["byDate"].keys())
    if len(all_dates) > 160:
        dates1y = all_dates[:-65][::2] + all_dates[-65:]
    else:
        dates1y = all_dates

    def align_series(by_date, fallback, date_list=None):
        dl = date_list if date_list is not None else dates1y
        keys = sorted(by_date.keys())
        first_v = by_date[keys[0]] if keys else fallback
        out = []
        last_v = first_v
        idx = 0
        for d in dl:
            while idx < len(keys) and keys[idx] <= d:
                last_v = by_date[keys[idx]]
                idx += 1
            out.append(last_v)
        return out

    try:
        ixic_wk_pts, ixic_wk_bar = fetch_ixic_series("10y", "1wk")
    except Exception:
        ixic_wk_pts, ixic_wk_bar = [], {}

    try:
        ixic_1y_pts, ixic_1y_bar = fetch_ixic_series("1y", "1d")
        if ixic_wk_pts and ixic_1y_pts:
            first_1y_ord = ixic_1y_pts[0][0]
            ixic_1y_pts = [p for p in ixic_wk_pts if p[0] < first_1y_ord] + ixic_1y_pts
    except Exception:
        ixic_1y_pts, ixic_1y_bar = ixic_wk_pts, ixic_wk_bar

    def align_spcx_series(by_date, date_list, is_weekly=False, ixic_bar=None, ixic_pts=None):
        keys = sorted(by_date.keys())
        first_pub = keys[0] if keys else "2026-06-12"
        out = []
        last_v = by_date[first_pub] if keys else fetched["SPCX"]["close"]
        idx = 0
        for d in date_list:
            if d < first_pub:
                # For Yahoo weekly bars (stamped Monday for Friday's close), evaluate at week-end Friday
                eval_d = d
                if is_weekly:
                    if d == ALL_TIME_START:
                        eval_d = "2020-01-03"
                    else:
                        y, m, day = map(int, d.split("-"))
                        eval_d = (datetime.date(y, m, day) + datetime.timedelta(days=4)).isoformat()
                        if eval_d > "2026-06-11":
                            eval_d = "2026-06-11"
                ixic_v = (ixic_bar or {}).get(d)
                out.append(interpolate_spacex_price(eval_d, ixic_val=ixic_v, ixic_pts=ixic_pts))
            else:
                while idx < len(keys) and keys[idx] <= d:
                    last_v = by_date[keys[idx]]
                    idx += 1
                out.append(last_v)
        return out

    # Build unified evergreen weekly history from March 15, 2020 -> Today (powers both 5Y and ALL tabs!)
    yf_all = {}
    for sym in ["GOOG", "LLY", "BPTRX", "TSLA", "SPCX"]:
        try:
            yf_all[sym] = fetch_yf_all_weekly(sym)
            # Ensure latest official close is reflected on the final bar
            if fetched[sym]["lastDate"] and fetched[sym]["close"]:
                yf_all[sym][fetched[sym]["lastDate"]] = fetched[sym]["close"]
        except Exception:
            yf_all[sym] = {}

    dates_all = sorted(yf_all["GOOG"].keys()) if yf_all.get("GOOG") else (prior.get("datesAll") or [])
    if dates_all and fetched["GOOG"]["lastDate"] and fetched["GOOG"]["lastDate"] > dates_all[-1]:
        dates_all.append(fetched["GOOG"]["lastDate"])

    s_all = prior.get("sAll") or {}
    if dates_all:
        s_all = {
            "SPCX": align_spcx_series(
                yf_all.get("SPCX") or fetched["SPCX"]["byDate"],
                dates_all,
                is_weekly=True,
                ixic_bar=ixic_wk_bar,
                ixic_pts=ixic_wk_pts,
            ),
            "GOOG": align_series(yf_all.get("GOOG") or fetched["GOOG"]["byDate"], goog_close, dates_all),
            "LLY": align_series(yf_all.get("LLY") or fetched["LLY"]["byDate"], fetched["LLY"]["close"], dates_all),
            "BPTRX": align_series(yf_all.get("BPTRX") or fetched["BPTRX"]["byDate"], bptrx_nav, dates_all),
            "TSLA": align_series(yf_all.get("TSLA") or fetched["TSLA"]["byDate"], fetched["TSLA"]["close"], dates_all),
            "PEARL": (
                align_series(pearl["byDate"], pearl["close"] or 1.51, dates_all)
                if pearl["byDate"]
                else (prior.get("sAll", {}).get("PEARL") or [pearl["close"] or 1.51] * len(dates_all))
            ),
        }

    raise_ords = [_iso_to_ord(r) for r in SPACEX_RAISE_DATES]
    t_all_start = _iso_to_ord(ALL_TIME_START)
    t_ipo_anchor = _iso_to_ord(IPO_ANCHOR_DATE)

    def _eval_date_str(d, is_weekly):
        if not is_weekly:
            return d
        if d == ALL_TIME_START:
            return "2020-01-03"
        y, m, day = map(int, d.split("-"))
        return (datetime.date(y, m, day) + datetime.timedelta(days=4)).isoformat()

    def build_spcx_scale_series(date_list, is_weekly=False):
        """Smooth continuous +66%/round pre-IPO SpaceX sizing curve (zero cliff jumps, 1.0x from Dec 2025 -> IPO/today)."""
        out = []
        n_rounds = len(raise_ords)
        for d in date_list:
            t = _iso_to_ord(_eval_date_str(d, is_weekly))
            if t >= raise_ords[-1]:
                out.append(1)
            elif t <= raise_ords[0]:
                pre_frac = min(1.0, max(0.0, (raise_ords[0] - t) / 180.0))
                rem = (n_rounds - 1) + pre_frac
                out.append(round(SPACEX_PRE_IPO_STEP_MULT ** (-rem), 5))
            else:
                rem = 0.0
                for i in range(n_rounds - 1):
                    if raise_ords[i] <= t <= raise_ords[i + 1]:
                        u = (t - raise_ords[i]) / max(1, raise_ords[i + 1] - raise_ords[i])
                        rem = (n_rounds - 1 - i) - u
                        break
                out.append(1 if rem <= 1e-6 else round(SPACEX_PRE_IPO_STEP_MULT ** (-rem), 5))
        return out

    def build_port_scale_series(date_list, is_weekly=False):
        """Smooth pre-IPO contribution ramp for non-SpaceX holdings (starts ~25% on Jan 1, 2020 -> 1.0x at IPO)."""
        out = []
        span = max(1, t_ipo_anchor - t_all_start)
        for d in date_list:
            t = _iso_to_ord(_eval_date_str(d, is_weekly))
            if t >= t_ipo_anchor:
                out.append(1)
            else:
                u = max(0.0, min(1.0, (t - t_all_start) / span))
                sc = PORT_PRE_IPO_START_SCALE * ((1.0 / PORT_PRE_IPO_START_SCALE) ** u)
                out.append(round(sc, 4))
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
            "SPCX": align_spcx_series(
                fetched["SPCX"]["byDate"],
                dates1y,
                is_weekly=False,
                ixic_bar=ixic_1y_bar,
                ixic_pts=ixic_1y_pts,
            ),
            "GOOG": align_series(fetched["GOOG"]["byDate"], goog_close),
            "LLY": align_series(fetched["LLY"]["byDate"], fetched["LLY"]["close"]),
            "BPTRX": align_series(fetched["BPTRX"]["byDate"], bptrx_nav),
            "TSLA": align_series(fetched["TSLA"]["byDate"], fetched["TSLA"]["close"]),
            "PEARL": (
                align_series(pearl["byDate"], pearl["close"] or 1.62)
                if pearl["byDate"]
                else prior.get("s1y", {}).get("PEARL")
            ),
        },
        "spcxScale1y": build_spcx_scale_series(dates1y, is_weekly=False),
        "portScale1y": build_port_scale_series(dates1y, is_weekly=False),
        "datesAll": dates_all,
        "sAll": s_all,
        "spcxScaleAll": build_spcx_scale_series(dates_all, is_weekly=True),
        "portScaleAll": build_port_scale_series(dates_all, is_weekly=True),
    }

    OUT.write_text(json.dumps(anchor, separators=(",", ":")), encoding="utf-8")
    print(
        f"Wrote {OUT} ({OUT.stat().st_size:,} bytes): "
        f"BPTRX={bptrx_nav} ({bptrx_date}), SPCX_anc={spcx_anchor}, TSLA_anc={tsla_anchor}, "
        f"googBasis={goog_basis} (spot={goog_spot_ratio}, perp={goog_perp_ratio}, prev24h={goog_prev_basis}), "
        f"datesAll={len(dates_all)} ({dates_all[0] if dates_all else ''}->{dates_all[-1] if dates_all else ''})"
    )


if __name__ == "__main__":
    main()
