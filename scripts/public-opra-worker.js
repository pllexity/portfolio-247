/**
 * Port v26 — Private Real-Time OPRA Relay & Unattended Opportunity Notifier
 * Deploy free on Cloudflare Workers (100,000 req/day free tier).
 *
 * Required Cloudflare Worker Secret (Settings -> Variables and Secrets):
 *   PUBLIC_SECRET_KEY   Your Public.com Personal API Secret Key
 *
 * Optional Cloudflare Worker Secrets:
 *   RELAY_TOKEN         Passphrase to lock HTTP endpoints to your Port app only
 *   PUBLIC_ACCOUNT_ID   Specific Public accountId (auto-detects BROKERAGE account if omitted)
 *   NTFY_TOPIC          Private ntfy.sh topic (e.g. port-calls-x9k2m7) for instant iPhone/iPad push alerts!
 *                       Install the free "ntfy" iOS/iPadOS app & subscribe to your private topic.
 *   WEBHOOK_URL         Optional Discord/Slack webhook URL for push alerts
 *
 * Optional Cloudflare Cron Trigger (Settings -> Triggers -> Cron Triggers):
 *   Use 5-minute morning schedule: every 5 min, hours 13-16 UTC, Mon-Fri (9:00-11:55 AM ET, DST-safe)
 *                       1) Pings you the instant Public.com activates your brokerage account
 *                       2) Scans SPCX, GOOG, TSLA against their backtested High-Confidence Playbooks
 *                          and pushes an instant alert when 4/4 criteria trigger!
 */

const PUBLIC_API = 'https://api.public.com';
const ALLOWED_ORIGINS = new Set([
  'https://pllexity.github.io',
  'http://localhost:8000',
  'http://localhost:3000',
  'http://127.0.0.1:8000',
]);

// Per-ticker backtested High-Confidence Playbooks (3Y comparables + 2Y daily + 60D 15m, 60% gain buy-back)
const PLAYBOOKS = {
  SPCX: { minDte: 3, maxDte: 9,  minDelta: 0.040, maxDelta: 0.070, minGreenPct: 1.0, winStart: 580, winEnd: 625, btcPct: 0.60, keepCi: '87.5–100%' },
  GOOG: { minDte: 3, maxDte: 9,  minDelta: 0.045, maxDelta: 0.075, minGreenPct: 0.5, winStart: 580, winEnd: 625, btcPct: 0.60, keepCi: '93.0–99.4%' },
  TSLA: { minDte: 3, maxDte: 10, minDelta: 0.040, maxDelta: 0.070, minGreenPct: 1.0, winStart: 580, winEnd: 655, btcPct: 0.60, keepCi: '91.1–98.9%' },
};

// Official 2026-12-30 & 2027 Macro (FOMC, Minutes, CPI, PCE) + Earnings Blackout Dates (ET)
const WORKER_BLACKOUTS = [
  { d: '2026-12-30', s: 'ALL' }, { d: '2027-01-13', s: 'ALL' }, { d: '2027-01-19', s: 'SPCX' },
  { d: '2027-01-27', s: 'ALL' }, { d: '2027-01-28', s: 'ALL' }, { d: '2027-02-02', s: 'GOOG' },
  { d: '2027-02-11', s: 'ALL' }, { d: '2027-02-17', s: 'ALL' }, { d: '2027-02-25', s: 'ALL' },
  { d: '2027-03-10', s: 'ALL' }, { d: '2027-03-17', s: 'ALL' }, { d: '2027-03-31', s: 'ALL' },
  { d: '2027-04-07', s: 'ALL' }, { d: '2027-04-13', s: 'ALL' }, { d: '2027-04-21', s: 'TSLA' },
  { d: '2027-04-27', s: 'GOOG' }, { d: '2027-04-28', s: 'ALL' }, { d: '2027-04-29', s: 'ALL' },
  { d: '2027-05-12', s: 'ALL' }, { d: '2027-05-19', s: 'ALL' }, { d: '2027-05-28', s: 'ALL' },
  { d: '2027-06-09', s: 'ALL' }, { d: '2027-06-10', s: 'ALL' }, { d: '2027-06-25', s: 'ALL' },
  { d: '2027-06-30', s: 'ALL' }, { d: '2027-07-14', s: 'ALL' }, { d: '2027-07-28', s: 'ALL' },
  { d: '2027-07-30', s: 'ALL' }, { d: '2027-08-11', s: 'ALL' }, { d: '2027-08-18', s: 'ALL' },
  { d: '2027-08-27', s: 'ALL' }, { d: '2027-09-14', s: 'ALL' }, { d: '2027-09-15', s: 'ALL' },
  { d: '2027-09-30', s: 'ALL' }, { d: '2027-10-06', s: 'ALL' }, { d: '2027-10-13', s: 'ALL' },
  { d: '2027-10-27', s: 'ALL' }, { d: '2027-10-28', s: 'ALL' }, { d: '2027-11-10', s: 'ALL' },
  { d: '2027-11-17', s: 'ALL' }, { d: '2027-11-24', s: 'ALL' }, { d: '2027-12-08', s: 'ALL' },
  { d: '2027-12-10', s: 'ALL' }, { d: '2027-12-23', s: 'ALL' },
];
function hasWorkerBlackout(sym, startIso, endIso) {
  return WORKER_BLACKOUTS.some(b => (b.s === 'ALL' || b.s === sym) && b.d >= startIso && b.d <= endIso);
}

// Warm-isolate caches
let tokenCache = { secretHash: '', token: '', expiresAt: 0 };
let accountCache = { tokenKey: '', accountId: '', accountType: '', optionsLevel: '', fetchedAt: 0 };
const expCache = new Map();
const sentCronAlerts = new Set(); // dedupe per isolate/day

function corsHeaders(req) {
  const origin = req.headers.get('Origin') || '';
  const allow = ALLOWED_ORIGINS.has(origin) || origin.startsWith('http://localhost:') || origin.startsWith('http://127.0.0.1:')
    ? origin
    : 'https://pllexity.github.io';
  return {
    'Access-Control-Allow-Origin': allow,
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, X-Relay-Token, X-Public-Secret',
    'Access-Control-Max-Age': '86400',
    'Vary': 'Origin',
  };
}

function jsonRes(req, data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', ...corsHeaders(req) },
  });
}

async function getAccessToken(secret, force = false) {
  const keyTag = secret.slice(0, 6) + ':' + secret.length;
  if (!force && tokenCache.token && tokenCache.secretHash === keyTag && Date.now() < tokenCache.expiresAt) {
    return tokenCache.token;
  }
  const res = await fetch(`${PUBLIC_API}/userapiauthservice/personal/access-tokens`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ secret, validityInMinutes: 60 }),
  });
  if (!res.ok) {
    const txt = await res.text().catch(() => '');
    throw new Error(`Public auth HTTP ${res.status}${txt ? ': ' + txt.slice(0, 120) : ''}`);
  }
  const data = await res.json();
  if (!data?.accessToken) throw new Error('Public auth returned no accessToken');
  tokenCache = { secretHash: keyTag, token: data.accessToken, expiresAt: Date.now() + 50 * 60 * 1000 };
  return tokenCache.token;
}

async function publicFetch(secret, path, opts = {}, retryAuth = true) {
  const token = await getAccessToken(secret, false);
  const res = await fetch(`${PUBLIC_API}${path}`, {
    ...opts,
    headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json', ...(opts.headers || {}) },
  });
  if (res.status === 401 && retryAuth) {
    await getAccessToken(secret, true);
    return publicFetch(secret, path, opts, false);
  }
  return res;
}

async function getAccountInfo(secret, envAccountId) {
  if (envAccountId) return { accountId: envAccountId.trim(), accountType: 'CONFIGURED', optionsLevel: 'UNKNOWN' };
  const tk = secret.slice(0, 6);
  if (accountCache.accountId && accountCache.tokenKey === tk && (Date.now() - accountCache.fetchedAt) < 3600000) {
    return accountCache;
  }
  const res = await publicFetch(secret, '/userapigateway/trading/account', { method: 'GET' });
  if (!res.ok) throw new Error(`Public accounts HTTP ${res.status}`);
  const data = await res.json();
  const list = Array.isArray(data?.accounts) ? data.accounts : [];
  if (!list.length) throw new Error('No Public brokerage accounts found on this API key');
  const chosen = list.find(a => a.accountType === 'BROKERAGE') || list[0];
  accountCache = {
    tokenKey: tk,
    accountId: chosen.accountId,
    accountType: chosen.accountType || 'BROKERAGE',
    optionsLevel: chosen.optionsLevel || 'NONE',
    fetchedAt: Date.now(),
  };
  return accountCache;
}

function parseExpIso(iso) {
  const m = String(iso || '').match(/(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return { expInt: 0, expMs: 0 };
  const y = parseInt(m[1], 10), mo = parseInt(m[2], 10), d = parseInt(m[3], 10);
  return { expInt: y * 10000 + mo * 100 + d, expMs: Date.UTC(y, mo - 1, d, 20, 30, 0) };
}

function parseStrikeFromOsi(osi) {
  const m = String(osi || '').match(/[CP](\d{8})$/);
  return m ? parseInt(m[1], 10) / 1000 : 0;
}

async function getExpirations(secret, accountId, symbol) {
  const cached = expCache.get(symbol);
  if (cached && (Date.now() - cached.fetchedAt) < 1800000) return cached.expirations;
  const res = await publicFetch(secret, `/userapigateway/marketdata/${encodeURIComponent(accountId)}/option-expirations`, {
    method: 'POST',
    body: JSON.stringify({ instrument: { symbol, type: 'EQUITY' } }),
  });
  if (!res.ok) throw new Error(`Public expirations HTTP ${res.status}`);
  const data = await res.json();
  const expirations = Array.isArray(data?.expirations) ? data.expirations : [];
  expCache.set(symbol, { fetchedAt: Date.now(), expirations });
  return expirations;
}

async function loadSymbolChain(secret, accountId, symbol, maxDte = 18, maxExps = 3) {
  const allExps = await getExpirations(secret, accountId, symbol);
  const nowMs = Date.now();
  const targetExps = allExps
    .map(iso => ({ iso, ...parseExpIso(iso) }))
    .filter(e => e.expMs > nowMs && Math.ceil((e.expMs - nowMs) / 86400000) <= maxDte)
    .slice(0, maxExps);

  if (!targetExps.length) return { contracts: [], latestQuoteMs: 0 };

  const chainPages = await Promise.all(targetExps.map(async (e) => {
    const res = await publicFetch(secret, `/userapigateway/marketdata/${encodeURIComponent(accountId)}/option-chain`, {
      method: 'POST',
      body: JSON.stringify({ instrument: { symbol, type: 'EQUITY' }, expirationDate: e.iso }),
    });
    if (!res.ok) throw new Error(`Public chain (${symbol} ${e.iso}) HTTP ${res.status}`);
    const data = await res.json();
    return { exp: e, calls: Array.isArray(data?.calls) ? data.calls : [] };
  }));

  const contracts = [];
  const missingGreekOsis = [];
  let latestQuoteMs = 0;

  for (const page of chainPages) {
    const dte = Math.max(1, Math.ceil((page.exp.expMs - nowMs) / 86400000));
    for (const c of page.calls) {
      if (c.outcome && c.outcome !== 'SUCCESS') continue;
      const osi = c.instrument?.symbol || '';
      const od = c.optionDetails || {};
      const gr = od.greeks || c.greeks || null;
      const strike = parseFloat(od.strikePrice) || parseStrikeFromOsi(osi);
      if (!(strike > 0)) continue;

      const bid = parseFloat(c.bid) || 0;
      const ask = parseFloat(c.ask) || bid;
      const last = parseFloat(c.last) || 0;
      const mid = parseFloat(od.midPrice) || (bid > 0 && ask > 0 ? (bid + ask) / 2 : last);
      const qTs = Math.max(Date.parse(c.bidTimestamp || '') || 0, Date.parse(c.askTimestamp || '') || 0, Date.parse(c.lastTimestamp || '') || 0);
      if (qTs > latestQuoteMs) latestQuoteMs = qTs;

      const ivRaw = gr ? parseFloat(gr.impliedVolatility) : NaN;
      const deltaRaw = gr ? Math.abs(parseFloat(gr.delta)) : NaN;
      const thetaRaw = gr ? parseFloat(gr.theta) : NaN;
      const gammaRaw = gr ? parseFloat(gr.gamma) : NaN;
      if ((!gr || !isFinite(deltaRaw)) && osi && bid > 0) missingGreekOsis.push(osi);

      contracts.push({
        osi, strike, exp: page.exp.expInt, expMs: page.exp.expMs, dte,
        bid, ask, opraMid: mid, last,
        bidSize: c.bidSize ?? null, askSize: c.askSize ?? null,
        opraDelta: isFinite(deltaRaw) ? deltaRaw : 0,
        gamma: isFinite(gammaRaw) ? gammaRaw : 0,
        opraTheta: isFinite(thetaRaw) ? thetaRaw : 0,
        iv: isFinite(ivRaw) && ivRaw > 0 ? (ivRaw > 3 ? ivRaw / 100 : ivRaw) : 0.35,
        vol: c.volume != null ? Number(c.volume) : null,
        oi: c.openInterest != null ? Number(c.openInterest) : null,
        quoteTs: qTs || null,
        umode: 'realtime_opra_public',
      });
    }
  }

  if (missingGreekOsis.length > 0) {
    const qs = missingGreekOsis.slice(0, 250).map(s => `osiSymbols=${encodeURIComponent(s)}`).join('&');
    const gRes = await publicFetch(secret, `/userapigateway/option-details/${encodeURIComponent(accountId)}/greeks?${qs}`, { method: 'GET' });
    if (gRes.ok) {
      const gData = await gRes.json();
      const gMap = new Map();
      for (const item of (gData?.greeks || [])) {
        if (item?.symbol && item?.greeks) gMap.set(item.symbol, item.greeks);
      }
      for (const c of contracts) {
        const g = gMap.get(c.osi);
        if (!g) continue;
        const dVal = Math.abs(parseFloat(g.delta));
        const ivVal = parseFloat(g.impliedVolatility);
        const thVal = parseFloat(g.theta);
        const gmVal = parseFloat(g.gamma);
        if (isFinite(dVal)) c.opraDelta = dVal;
        if (isFinite(ivVal) && ivVal > 0) c.iv = ivVal > 3 ? ivVal / 100 : ivVal;
        if (isFinite(thVal)) c.opraTheta = thVal;
        if (isFinite(gmVal)) c.gamma = gmVal;
      }
    }
  }

  return { contracts, latestQuoteMs };
}

async function sendPush(env, title, body, priority = 'high') {
  const tasks = [];
  if (env.NTFY_TOPIC) {
    const topic = env.NTFY_TOPIC.trim().replace(/^https?:\/\/ntfy\.sh\//i, '');
    tasks.push(fetch(`https://ntfy.sh/${encodeURIComponent(topic)}`, {
      method: 'POST',
      headers: { 'Title': title, 'Priority': priority, 'Tags': 'chart_with_upwards_trend,bell' },
      body,
    }).catch(() => {}));
  }
  if (env.WEBHOOK_URL) {
    tasks.push(fetch(env.WEBHOOK_URL.trim(), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: `**${title}**\n${body}`, text: `*${title}*\n${body}` }),
    }).catch(() => {}));
  }
  await Promise.all(tasks);
}

function getNyClock() {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
    weekday: 'short', hour: '2-digit', minute: '2-digit', hour12: false,
  }).formatToParts(new Date());
  const m = Object.fromEntries(parts.map(p => [p.type, p.value]));
  return {
    isoDate: `${m.year}-${m.month}-${m.day}`,
    wd: m.weekday,
    mins: (parseInt(m.hour, 10) % 24) * 60 + parseInt(m.minute, 10),
  };
}

export default {
  async fetch(req, env) {
    if (req.method === 'OPTIONS') return new Response(null, { status: 204, headers: corsHeaders(req) });
    if (req.method !== 'GET') return jsonRes(req, { ok: false, error: 'Method not allowed' }, 405);

    if (env.RELAY_TOKEN) {
      const provided = req.headers.get('X-Relay-Token') || new URL(req.url).searchParams.get('token') || '';
      if (provided !== env.RELAY_TOKEN) return jsonRes(req, { ok: false, error: 'Unauthorized relay token' }, 401);
    }

    const secret = (env.PUBLIC_SECRET_KEY || req.headers.get('X-Public-Secret') || '').trim();
    if (!secret) return jsonRes(req, { ok: false, error: 'Missing PUBLIC_SECRET_KEY in Cloudflare Worker Secrets' }, 500);

    const url = new URL(req.url);
    const t0 = Date.now();

    try {
      const acct = await getAccountInfo(secret, env.PUBLIC_ACCOUNT_ID);

      if (url.pathname === '/' || url.pathname === '/health') {
        return jsonRes(req, {
          ok: true,
          provider: 'Public.com',
          accountType: acct.accountType,
          optionsLevel: acct.optionsLevel,
          pushConfigured: !!(env.NTFY_TOPIC || env.WEBHOOK_URL),
          latencyMs: Date.now() - t0,
          ts: Date.now(),
        });
      }

      if (url.pathname === '/chain') {
        const symbol = (url.searchParams.get('symbol') || '').toUpperCase().replace(/[^A-Z0-9.-]/g, '');
        if (!symbol) return jsonRes(req, { ok: false, error: 'Missing symbol' }, 400);
        const maxDte = Math.max(1, Math.min(45, parseInt(url.searchParams.get('maxDte') || '18', 10) || 18));
        const maxExps = Math.max(1, Math.min(6, parseInt(url.searchParams.get('maxExps') || '3', 10) || 3));
        const { contracts, latestQuoteMs } = await loadSymbolChain(secret, acct.accountId, symbol, maxDte, maxExps);
        return jsonRes(req, {
          ok: true, symbol, source: 'LIVE OPRA · Public.com', isRealTime: true,
          fetchedAt: Date.now(), quoteTs: latestQuoteMs || Date.now(), latencyMs: Date.now() - t0, contracts,
        });
      }

      return jsonRes(req, { ok: false, error: 'Unknown route. Use /health or /chain?symbol=SPCX' }, 404);
    } catch (err) {
      return jsonRes(req, { ok: false, error: err?.message || 'Relay error' }, 502);
    }
  },

  // Unattended Cloudflare Cron Trigger (runs every 5 min Mon-Fri morning even with devices closed!)
  async scheduled(event, env, ctx) {
    const secret = (env.PUBLIC_SECRET_KEY || '').trim();
    if (!secret || (!env.NTFY_TOPIC && !env.WEBHOOK_URL)) return;
    const ny = getNyClock();
    if (ny.wd === 'Sat' || ny.wd === 'Sun') return;

    try {
      const acct = await getAccountInfo(secret, env.PUBLIC_ACCOUNT_ID);
      // 1) Alert once when Public brokerage account activates
      const actKey = `active:${ny.isoDate}`;
      if (!sentCronAlerts.has(actKey) && ny.mins >= 540 && ny.mins <= 550) {
        sentCronAlerts.add(actKey);
        await sendPush(env, 'Public.com Live OPRA Ready', `Account ${acct.accountType} (${acct.optionsLevel}) is active for today's 9:30 AM ET open.`, 'default');
      }

      // 2) Scan each ticker inside its backtested High-Confidence Morning Window
      const syms = Object.keys(PLAYBOOKS);
      const qRes = await publicFetch(secret, `/userapigateway/marketdata/${encodeURIComponent(acct.accountId)}/quotes`, {
        method: 'POST',
        body: JSON.stringify({ instruments: syms.map(s => ({ symbol: s, type: 'EQUITY' })) }),
      });
      if (!qRes.ok) return;
      const qData = await qRes.json();
      const quotes = Array.isArray(qData?.quotes) ? qData.quotes : [];

      for (const q of quotes) {
        const sym = q.instrument?.symbol;
        const pb = PLAYBOOKS[sym];
        if (!pb) continue;
        if (hasWorkerBlackout(sym, ny.isoDate, ny.isoDate)) continue;
        if (ny.mins < pb.winStart || ny.mins > pb.winEnd) continue;
        const alertKey = `sell:${sym}:${ny.isoDate}`;
        if (sentCronAlerts.has(alertKey)) continue;

        const spot = parseFloat(q.last) || parseFloat(q.bid) || 0;
        const prev = parseFloat(q.previousClose) || 0;
        const chgPct = (spot > 0 && prev > 0) ? ((spot - prev) / prev) * 100 : 0;
        if (chgPct < pb.minGreenPct) continue;

        const { contracts } = await loadSymbolChain(secret, acct.accountId, sym, pb.maxDte + 2, 3);
        const cands = contracts
          .filter(c => {
            const expIso = `${Math.floor(c.exp/10000)}-${String(Math.floor((c.exp%10000)/100)).padStart(2,'0')}-${String(c.exp%100).padStart(2,'0')}`;
            return c.dte >= pb.minDte && c.dte <= pb.maxDte && c.opraDelta >= pb.minDelta && c.opraDelta <= pb.maxDelta && c.bid >= 0.10 && !hasWorkerBlackout(sym, ny.isoDate, expIso);
          })
          .sort((a, b) => (b.opraMid / Math.max(0.01, b.opraDelta)) - (a.opraMid / Math.max(0.01, a.opraDelta)));
        const best = cands[0];
        if (!best) continue;

        const otmPct = ((best.strike - spot) / spot * 100).toFixed(1);
        const btcPx = Math.max(0.02, best.opraMid * (1 - pb.btcPct)).toFixed(2);
        sentCronAlerts.add(alertKey);
        await sendPush(
          env,
          `SAFE CALL READY: ${sym} +${chgPct.toFixed(1)}%`,
          `Sell ${sym} ${best.exp} $${best.strike} Call (${best.dte}d, +${otmPct}% room) @ $${best.bid.toFixed(2)}–$${best.ask.toFixed(2)} · Buy back at $${btcPx} (60% profit) · Clear of CPI/Fed/Earnings`,
          'urgent'
        );
      }
    } catch (_) {
      // Account still pending or transient network error — silently retry next cron tick
    }
  },
};
