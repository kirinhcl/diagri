// Minimal static-shell-only Service Worker for the DiAGRI Workbench PWA.
// Security invariant: strictly caches ONLY static UI shell files (/workbench, /assets/*,
// manifest, icon). NEVER caches any API, experiment, SSE, auth, or user data response,
// and NEVER queues write requests offline.

const SHELL_CACHE = "diagri-wb-shell-v5";
const PRECACHE_URLS = [
  "/workbench",
  "/assets/tokens.css",
  "/assets/workbench/apple-tokens.css",
  "/assets/workbench/workbench.css",
  "/assets/workbench/pages.css",
  "/assets/workbench/main.js",
  "/assets/workbench/api.js",
  "/assets/workbench/chart-math.js",
  "/assets/workbench/drafts.js",
  "/assets/workbench/intents.js",
  "/assets/workbench/i18n.js",
  "/assets/workbench/i18n/en.js",
  "/assets/workbench/i18n/zh.js",
  "/assets/workbench/i18n/admin.en.js",
  "/assets/workbench/i18n/admin.zh.js",
  "/assets/workbench/i18n/autonomy.en.js",
  "/assets/workbench/i18n/autonomy.zh.js",
  "/assets/workbench/i18n/codes.en.js",
  "/assets/workbench/i18n/codes.zh.js",
  "/assets/workbench/i18n/denials.en.js",
  "/assets/workbench/i18n/denials.zh.js",
  "/assets/workbench/i18n/design.en.js",
  "/assets/workbench/i18n/design.zh.js",
  "/assets/workbench/i18n/devices.en.js",
  "/assets/workbench/i18n/devices.zh.js",
  "/assets/workbench/i18n/evidence.en.js",
  "/assets/workbench/i18n/evidence.zh.js",
  "/assets/workbench/i18n/forms.en.js",
  "/assets/workbench/i18n/forms.zh.js",
  "/assets/workbench/i18n/guide.en.js",
  "/assets/workbench/i18n/guide.zh.js",
  "/assets/workbench/i18n/messages.en.js",
  "/assets/workbench/i18n/messages.zh.js",
  "/assets/workbench/i18n/stages.en.js",
  "/assets/workbench/i18n/stages.zh.js",
  "/assets/workbench/i18n/vocab.en.js",
  "/assets/workbench/i18n/vocab.zh.js",
  "/assets/workbench/i18n/workspace.en.js",
  "/assets/workbench/i18n/workspace.zh.js",
  "/assets/workbench/denials.js",
  "/assets/workbench/format.js",
  "/assets/workbench/messages.js",
  "/assets/workbench/pwa.js",
  "/assets/workbench/receipts.js",
  "/assets/workbench/router.js",
  "/assets/workbench/sse.js",
  "/assets/workbench/validation.js",
  "/assets/workbench/ui/chamber-picker.js",
  "/assets/workbench/ui/dialog.js",
  "/assets/workbench/ui/dom.js",
  "/assets/workbench/ui/forms.js",
  "/assets/workbench/ui/layout.js",
  "/assets/workbench/ui/names.js",
  "/assets/workbench/ui/problem.js",
  "/assets/workbench/ui/rich-text.js",
  "/assets/workbench/ui/section.js",
  "/assets/workbench/ui/segmented.js",
  "/assets/workbench/ui/status.js",
  "/assets/workbench/ui/theme.js",
  "/assets/workbench/pages/alert-text.js",
  "/assets/workbench/pages/compute-stuck.js",
  "/assets/workbench/pages/conversation.js",
  "/assets/workbench/pages/inbox.js",
  "/assets/workbench/pages/login.js",
  "/assets/workbench/pages/projects.js",
  "/assets/workbench/pages/safety-text.js",
  "/assets/workbench/pages/stage-diff.js",
  "/assets/workbench/pages/stage-history.js",
  "/assets/workbench/pages/workspace-governance.js",
  "/assets/workbench/pages/workspace.js",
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
