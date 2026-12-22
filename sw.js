const CACHE_NAME = 'portfolio-v18';
const SHELL_ASSETS = [
  './',
  './index.html',
  './manifest.json',
  './apple-touch-icon.png',
  './icon-512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
      .then(async () => {
        // Notify any open Port windows that a new app version is active
        const list = await self.clients.matchAll({ type: 'window' });
        list.forEach((c) => c.postMessage({ type: 'PORT_SW_ACTIVATED', version: CACHE_NAME }));
      })
  );
});

// Allow manual "Check & Apply Update" from Live 3s tab to refresh cached HTML immediately
self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'PORT_FORCE_REFRESH') {
    event.waitUntil((async () => {
      try {
        const fresh = await fetch('./index.html', { cache: 'no-store' });
        if (fresh && fresh.ok) {
          const cache = await caches.open(CACHE_NAME);
          await cache.put('./', fresh.clone());
          await cache.put('./index.html', fresh.clone());
        }
      } catch (e) {}
      if (event.source) event.source.postMessage({ type: 'PORT_REFRESH_READY' });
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
          if (res && res.ok && res.type === 'basic') {
            if (isHtml && cached) {
              const oldTag = cached.headers.get('etag') || cached.headers.get('last-modified') || '';
              const newTag = res.headers.get('etag') || res.headers.get('last-modified') || '';
              await cache.put('./', res.clone());
              await cache.put('./index.html', res.clone());
              if (oldTag && newTag && oldTag !== newTag) {
                const list = await self.clients.matchAll({ type: 'window' });
                list.forEach((c) => c.postMessage({ type: 'PORT_UPDATE_READY' }));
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
