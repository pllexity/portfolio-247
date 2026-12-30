/**
 * Port v23 — Private Real-Time OPRA Relay for Public.com Brokerage API
 * Deploy free on Cloudflare Workers (100,000 req/day free tier).
 *
 * Required Cloudflare Worker Secret (Settings -> Variables and Secrets):
 *   PUBLIC_SECRET_KEY   Your Public.com Personal API Secret Key
 *
 * Optional Cloudflare Worker Secrets:
 *   RELAY_TOKEN         Any passphrase you pick so ONLY your Port app can call this Worker
 *   PUBLIC_ACCOUNT_ID   Specific Public accountId (auto-detects your primary BROKERAGE account if omitted)
 *
 * Endpoints:
 *   GET /health                        Verify Public auth, accountId, optionsLevel & latency
 *   GET /chain?symbol=SPCX&maxDte=18   Live real-time OPRA call chain + Greeks (normalized for Port)
 */

const PUBLIC_API = 'https://api.public.com';
const ALLOWED_ORIGINS = new Set([
  'https://pllexity.github.io',
  'http://localhost:8000',
  'http://localhost:3000',
  'http://127.0.0.1:8000',
]);

// Warm-isolate caches (dramatically speeds up 4s opening-bell polling)
let tokenCache = { secretHash: '', token: '', expiresAt: 0 };
let accountCache = { tokenKey: '', accountId: '', accountType: '', optionsLevel: '', fetchedAt: 0 };
const expCache = new Map(); // sym -> { fetchedAt, expirations: [] }

function corsHeaders(req) {
  const origin = req.headers.get('Origin') || '';
  const allow = ALLOWED_ORIGINS.has(origin) || origin.startsWith('http://localhost:') || origin.startsWith('http://127.0.0.1:')
    ? origin
    : 'https://pllexity.github.io';
  return {
    'Access-Control-Allow-Origin': allow,
    'Access-Control-Allow-Methods': 'GET, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, X-Relay-Token, X-Public-Secret',
    'Access-Control-Max-Age': '86400',
    'Vary': 'Origin',
  };
}

function jsonRes(req, data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...corsHeaders(req),
    },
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
  tokenCache = {
    secretHash: keyTag,
    token: data.accessToken,
    expiresAt: Date.now() + 50 * 60 * 1000, // refresh 10m early
  };
  return tokenCache.token;
}

async function publicFetch(secret, path, opts = {}, retryAuth = true) {
  const token = await getAccessToken(secret, false);
  const res = await fetch(`${PUBLIC_API}${path}`, {
    ...opts,
    headers: {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
      ...(opts.headers || {}),
    },
  });
  if (res.status === 401 && retryAuth) {
    await getAccessToken(secret, true);
    return publicFetch(secret, path, opts, false);
  }
  return res;
}

async function getAccountInfo(secret, envAccountId) {
  if (envAccountId) {
    return { accountId: envAccountId.trim(), accountType: 'CONFIGURED', optionsLevel: 'UNKNOWN' };
  }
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
  if (cached && (Date.now() - cached.fetchedAt) < 1800000) {
    return cached.expirations;
  }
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

export default {
  async fetch(req, env) {
    if (req.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders(req) });
    }
    if (req.method !== 'GET') {
      return jsonRes(req, { ok: false, error: 'Method not allowed' }, 405);
    }

    // Optional relay passphrase lock so only your Port app can use this worker
    if (env.RELAY_TOKEN) {
      const provided = req.headers.get('X-Relay-Token') || new URL(req.url).searchParams.get('token') || '';
      if (provided !== env.RELAY_TOKEN) {
        return jsonRes(req, { ok: false, error: 'Unauthorized relay token' }, 401);
      }
    }

    const secret = (env.PUBLIC_SECRET_KEY || req.headers.get('X-Public-Secret') || '').trim();
    if (!secret) {
      return jsonRes(req, { ok: false, error: 'Missing PUBLIC_SECRET_KEY in Cloudflare Worker Secrets' }, 500);
    }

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
          latencyMs: Date.now() - t0,
          ts: Date.now(),
        });
      }

      if (url.pathname === '/chain') {
        const symbol = (url.searchParams.get('symbol') || '').toUpperCase().replace(/[^A-Z0-9.-]/g, '');
        if (!symbol) return jsonRes(req, { ok: false, error: 'Missing symbol' }, 400);
        const maxDte = Math.max(1, Math.min(45, parseInt(url.searchParams.get('maxDte') || '18', 10) || 18));
        const maxExps = Math.max(1, Math.min(6, parseInt(url.searchParams.get('maxExps') || '4', 10) || 4));

        const allExps = await getExpirations(secret, acct.accountId, symbol);
        const nowMs = Date.now();
        const targetExps = allExps
          .map(iso => ({ iso, ...parseExpIso(iso) }))
          .filter(e => e.expMs > nowMs && Math.ceil((e.expMs - nowMs) / 86400000) <= maxDte)
          .slice(0, maxExps);

        if (!targetExps.length) {
          return jsonRes(req, {
            ok: true, symbol, source: 'LIVE OPRA · Public.com', isRealTime: true,
            fetchedAt: Date.now(), contracts: [],
          });
        }

        const chainPages = await Promise.all(targetExps.map(async (e) => {
          const res = await publicFetch(secret, `/userapigateway/marketdata/${encodeURIComponent(acct.accountId)}/option-chain`, {
            method: 'POST',
            body: JSON.stringify({
              instrument: { symbol, type: 'EQUITY' },
              expirationDate: e.iso,
            }),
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

            const qTs = Math.max(
              Date.parse(c.bidTimestamp || '') || 0,
              Date.parse(c.askTimestamp || '') || 0,
              Date.parse(c.lastTimestamp || '') || 0
            );
            if (qTs > latestQuoteMs) latestQuoteMs = qTs;

            const ivRaw = gr ? parseFloat(gr.impliedVolatility) : NaN;
            const deltaRaw = gr ? Math.abs(parseFloat(gr.delta)) : NaN;
            const thetaRaw = gr ? parseFloat(gr.theta) : NaN;
            const gammaRaw = gr ? parseFloat(gr.gamma) : NaN;

            if ((!gr || !isFinite(deltaRaw)) && osi && bid > 0) {
              missingGreekOsis.push(osi);
            }

            contracts.push({
              osi,
              strike,
              exp: page.exp.expInt,
              expMs: page.exp.expMs,
              dte,
              bid,
              ask,
              opraMid: mid,
              last,
              bidSize: c.bidSize ?? null,
              askSize: c.askSize ?? null,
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

        // Automatic Greeks batch backfill if any active contract omitted inline optionDetails.greeks
        if (missingGreekOsis.length > 0) {
          const batch = missingGreekOsis.slice(0, 250);
          const qs = batch.map(s => `osiSymbols=${encodeURIComponent(s)}`).join('&');
          const gRes = await publicFetch(secret, `/userapigateway/option-details/${encodeURIComponent(acct.accountId)}/greeks?${qs}`, { method: 'GET' });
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

        return jsonRes(req, {
          ok: true,
          symbol,
          source: 'LIVE OPRA · Public.com',
          isRealTime: true,
          fetchedAt: Date.now(),
          quoteTs: latestQuoteMs || Date.now(),
          latencyMs: Date.now() - t0,
          contracts,
        });
      }

      return jsonRes(req, { ok: false, error: 'Unknown route. Use /health or /chain?symbol=SPCX' }, 404);
    } catch (err) {
      return jsonRes(req, { ok: false, error: err?.message || 'Relay error' }, 502);
    }
  },
};
