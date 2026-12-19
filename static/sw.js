// static/sw.js
// ============================================================
//  OX Smart POS Service Worker
//
//  Caching strategy:
//    /api/*          → pass-through (never cached here; Dexie handles offline)
//    HTML pages      → NETWORK-FIRST (template edits appear on plain reload)
//    /static/js|css  → NETWORK-FIRST (dev edits appear immediately)
//    icons/fonts/img → cache-first with background refresh
//
//  UPDATE FLOW (works with base.html + update.html):
//    1. You deploy a changed sw.js (bump CACHE_NAME below).
//    2. The browser installs the new worker, but it WAITS
//       (no skipWaiting on install any more).
//    3. base.html sees the waiting worker → lights the sidebar dot,
//       and shows the banner a minute later.
//    4. User opens /update and taps "Update to latest version".
//    5. update.html posts {type:'SKIP_WAITING'} → the worker below
//       calls skipWaiting(), activates, deletes old caches, claims
//       the page → update.html reloads into the new version.
//
//  First-ever install is unaffected: with no previous worker there
//  is nothing to wait for, so it activates immediately.
//
//  ⚠️ Bump CACHE_NAME here AND the ?v= number in SW_URL in base.html
//     whenever you want users to be offered an update.
// ============================================================

const CACHE_NAME = 'oxsmart-v10.2.0';

const PRECACHE_ASSETS = [
  '/static/css/style.css',
  '/static/css/tailwind.min.css',
  '/static/css/all.min.css',
  '/static/js/env.js',
  '/static/js/db.js',
  '/static/js/sync.js',
  '/static/js/offline.js',
  '/static/js/data/remote.js',
  '/static/js/data/local.js',
  '/static/js/data/provider.js',
  '/static/manifest.json',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
];

// Paths that should ALWAYS hit the network first
const NETWORK_FIRST_PREFIXES = ['/static/js/', '/static/css/'];

// Paths the SW should never intercept (backend handles its own offline)
const NEVER_CACHE_PREFIXES = ['/api/'];


// ===== INSTALL =====
// NOTE: no self.skipWaiting() here. The new worker waits until the
// user approves it on the /update page (see the message handler).
self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => {
      console.log('[SW] pre-caching static assets');
      // Don't fail install if one asset 404s
      return Promise.allSettled(
        PRECACHE_ASSETS.map(url =>
          cache.add(url).catch(err =>
            console.warn('[SW] precache miss:', url, err && err.message)
          )
        )
      );
    })
  );
});


// ===== ACTIVATE =====
// Deletes every cache that isn't the current CACHE_NAME, then takes
// control of all open pages.
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(names =>
      Promise.all(
        names.filter(n => n !== CACHE_NAME).map(n => {
          console.log('[SW] deleting old cache:', n);
          return caches.delete(n);
        })
      )
    ).then(() => self.clients.claim())
  );
});


// ===== FETCH =====
self.addEventListener('fetch', event => {
  // SW_BYPASS_VIEWS_V1 — never intercept shell view HTML
  try { const _u = new URL(event.request.url); if (_u.pathname.indexOf('/views/') !== -1) { return; } } catch(e) {}
  const req = event.request;
  const url = new URL(req.url);

  // Only handle same-origin GETs
  if (req.method !== 'GET') return;
  if (url.origin !== location.origin) return;

  // Never intercept the service worker script itself
  if (url.pathname === '/sw.js') return;

  // ----- /api/ : pass through. On failure return a real JSON Response -----
  if (NEVER_CACHE_PREFIXES.some(p => url.pathname.startsWith(p))) {
    event.respondWith(
      fetch(req).catch(() =>
        new Response(
          JSON.stringify({ error: 'offline', message: 'Network unavailable' }),
          { status: 503, headers: { 'Content-Type': 'application/json' } }
        )
      )
    );
    return;
  }

  // ----- /static/js/ and /static/css/ : network-first -----
  if (NETWORK_FIRST_PREFIXES.some(p => url.pathname.startsWith(p))) {
    event.respondWith(
      fetch(req)
        .then(res => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(req, clone)).catch(() => {});
          }
          return res;
        })
        .catch(() =>
          caches.match(req).then(cached =>
            cached || new Response('/* offline */', {
              status: 503,
              headers: { 'Content-Type': 'text/plain' }
            })
          )
        )
    );
    return;
  }

  // ----- HTML pages : network-first (so template edits appear immediately) -----
  const accept = req.headers.get('accept') || '';
  if (accept.includes('text/html')) {
    event.respondWith(
      fetch(req)
        .then(res => {
          if (res && res.ok && res.type === 'basic') {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(req, clone)).catch(() => {});
          }
          return res;
        })
        .catch(() =>
          caches.match(req).then(cached =>
            cached || new Response(
              `<!DOCTYPE html>
               <html><head><meta charset="utf-8"><title>Offline</title></head>
               <body style="font-family:sans-serif;padding:2rem;text-align:center;">
                 <h1>You are offline</h1>
                 <p>Please reconnect to use the app.</p>
               </body></html>`,
              { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
            )
          )
        )
    );
    return;
  }

  // ----- Everything else (icons, fonts, images) : cache-first -----
  event.respondWith(
    caches.match(req).then(cached => {
      if (cached) {
        event.waitUntil(
          fetch(req)
            .then(res => {
              if (res && res.ok && res.type === 'basic') {
                return caches.open(CACHE_NAME).then(c => c.put(req, res.clone()));
              }
            })
            .catch(() => {})
        );
        return cached;
      }

      return fetch(req)
        .then(res => {
          if (res && res.ok && res.type === 'basic') {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(req, clone)).catch(() => {});
          }
          return res;
        })
        .catch(() => new Response('Offline', { status: 503 }));
    })
  );
});


// ===== MESSAGE HANDLER =====
//  SKIP_WAITING     → sent by /update when the user approves the update
//  CACHE_ALL_PAGES  → sent by base.html (older code may send CACHE_PAGES)
self.addEventListener('message', event => {
  const type = event.data && event.data.type;

  if (type === 'SKIP_WAITING') {
    self.skipWaiting();
    return;
  }

  if (type !== 'CACHE_PAGES' && type !== 'CACHE_ALL_PAGES') return;

  const urls = event.data.urls || [];
  if (!urls.length) return;

  event.waitUntil(
    caches.open(CACHE_NAME).then(async cache => {
      for (const url of urls) {
        try {
          const res = await fetch(url, { credentials: 'include' });
          if (res && res.ok) {
            await cache.put(url, res);
            console.log('[SW] cached page:', url);
          } else {
            console.warn('[SW] failed to cache page:', url, res && res.status);
          }
        } catch (err) {
          console.warn('[SW] error caching page:', url, err && err.message);
        }
      }
      console.log('[SW] page pre-caching complete');
    })
  );
});