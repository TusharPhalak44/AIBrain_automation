/**
 * TP Portal PWA Service Worker (Phase 5).
 * STRICT POLICY:
 * - Caches ONLY static shell assets (HTML, JS, CSS, SVG, webmanifest).
 * - NEVER caches /api/*, /ws/*, or any non-GET request (always network-only for live trading data).
 */

const CACHE_NAME = "tp-portal-static-v1";
const STATIC_ASSETS = ["/", "/index.html", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(STATIC_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") {
    return;
  }

  const url = new URL(req.url);

  // NEVER cache live trading APIs, WebSockets, or cross-origin traffic
  if (
    url.origin !== self.location.origin ||
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/ws/") ||
    url.pathname === "/api" ||
    url.pathname === "/ws"
  ) {
    return;
  }

  // Static assets: cache-first with background refresh; navigation: network-first fallback to cached shell
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req).catch(() => caches.match("/index.html"))
    );
    return;
  }

  const isStaticAsset =
    url.pathname.startsWith("/assets/") ||
    STATIC_ASSETS.includes(url.pathname) ||
    /\.(js|css|svg|png|woff2?)$/i.test(url.pathname);

  if (!isStaticAsset) {
    return;
  }

  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) {
        return cached;
      }
      return fetch(req).then((resp) => {
        if (resp && resp.status === 200 && resp.type === "basic") {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
        }
        return resp;
      });
    })
  );
});
