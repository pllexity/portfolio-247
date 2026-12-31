const CACHE_NAME = 'portfolio-v38';
const SHELL_ASSETS = [
  './',
  './index.html',
  './manifest.json',
  './apple-touch-icon.png',
  './icon-512.png',
];

function extractPortVersion(html) {
  const m = typeof html === 'string' && html.match(/name="port-version"\s+content="([^"]+)"/i);
  return m ? m[1] : '';
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => Promise.all(
        SHELL_ASSETS.map(async (asset) => {
          // Force bypass of Safari/CDN max-age HTTP cache so a new SW never caches stale HTML
          const res = await fetch(new Request(asset, { cache: 'reload' }));
          if (res && res.ok) await cache.put(asset, res);
        })
      ))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
      .then(async () => {
        const list = await self.clients.matchAll({ type: 'window' });
        list.forEach((c) => c.postMessage({ type: 'PORT_SW_ACTIVATED', version: CACHE_NAME }));
      })
  );
});

// Manual "Refresh App" or tapping the update toast bypasses CDN edge cache and purges stale caches
self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'PORT_FORCE_REFRESH') {
    event.waitUntil((async () => {
      let version = CACHE_NAME;
      try {
        const keys = await caches.keys();
        await Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)));
        const fresh = await fetch(`./index.html?t=${Date.now()}`, { cache: 'no-store' });
        if (fresh && fresh.status === 200) {
          const txt = await fresh.clone().text();
          version = extractPortVersion(txt) || CACHE_NAME;
          const cache = await caches.open(CACHE_NAME);
          await cache.put('./', fresh.clone());
          await cache.put('./index.html', fresh.clone());
        }
      } catch (e) {}
      if (event.source) event.source.postMessage({ type: 'PORT_REFRESH_READY', version });
    })());
  }
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // Always bypass cache for live daily anchor.json
  if (url.pathname.endsWith('/anchor.json')) return;

  const isHtml = req.mode === 'navigate' || url.pathname.endsWith('/') || url.pathname.endsWith('.html');

  // Instant Cache-First + Background Stale-While-Revalidate (zero black screen on iPhone!)
  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cacheKey = isHtml ? './' : req;
      const cached = await cache.match(cacheKey, { ignoreSearch: true }) || await cache.match(req, { ignoreSearch: true });

      const revalidate = fetch(req, { cache: 'no-cache' })
        .then(async (res) => {
          // Never poison cache with non-200 error responses
          if (res && res.status === 200 && res.type === 'basic') {
            if (isHtml && cached) {
              const [oldTxt, newTxt] = await Promise.all([
                cached.clone().text().catch(() => ''),
                res.clone().text().catch(() => ''),
              ]);
              const oldVer = extractPortVersion(oldTxt);
              const newVer = extractPortVersion(newTxt);
              await cache.put('./', res.clone());
              await cache.put('./index.html', res.clone());
              // Only notify when the actual embedded port-version changed (never on flaky CDN ETag/length diffs)
              if (newVer && newVer !== oldVer) {
                const list = await self.clients.matchAll({ type: 'window' });
                list.forEach((c) => c.postMessage({ type: 'PORT_UPDATE_READY', version: newVer }));
              }
            } else {
              await cache.put(cacheKey, res.clone());
              if (isHtml) await cache.put('./index.html', res.clone());
            }
          }
          return res;
        })
        .catch(() => cached);

      if (cached) {
        event.waitUntil(revalidate);
        return cached;
      }
      return revalidate;
    })
  );
});
