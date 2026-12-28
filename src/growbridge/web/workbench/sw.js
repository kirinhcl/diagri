// Minimal static-shell-only Service Worker for the DiAGRI Workbench PWA.
// Security invariant: strictly caches ONLY static UI shell files (/workbench, /assets/*,
// manifest, icon). NEVER caches any API, experiment, SSE, auth, or user data response,
// and NEVER queues write requests offline.

const SHELL_CACHE = "diagri-wb-shell-v1";
const PRECACHE_URLS = [
  "/workbench",
  "/assets/tokens.css",
  "/assets/workbench/workbench.css",
  "/assets/workbench/pages.css",
  "/assets/workbench/main.js",
  "/wb/pwa/manifest.webmanifest",
  "/wb/pwa/icon.svg",
];

const STATIC_EXT = /\.(?:css|js|svg|png|ico|woff2?)$/i;
const PUBLIC_PWA_SHELL = new Set(["/wb/pwa/manifest.webmanifest", "/wb/pwa/icon.svg"]);

function isStaticShellPath(pathname) {
  if (pathname === "/workbench") return true;
  if (PUBLIC_PWA_SHELL.has(pathname)) return true;
  if (pathname.startsWith("/assets/") && STATIC_EXT.test(pathname)) return true;
  return false;
}

function isCacheableShellResponse(response) {
  if (!response || !response.ok || response.type !== "basic") return false;
  const ct = String(response.headers.get("content-type") || "").toLowerCase();
  if (ct.includes("text/event-stream") || ct.includes("application/json")) return false;
  return true;
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) => cache.addAll(PRECACHE_URLS))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  const accept = String(request.headers.get("accept") || "").toLowerCase();
  if (accept.includes("text/event-stream")) return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (!isStaticShellPath(url.pathname)) return;

  // Network-first for the static shell so updates apply immediately; fallback to cached shell offline.
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (isCacheableShellResponse(response)) {
          const copy = response.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put(request, copy)).catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(request)),
  );
});
