// PWA manifest link, minimal static-shell Service Worker registration, and honest offline banner.
// Never caches API, experiment, or operator data; when offline, tells the operator plainly.
import { h } from "./ui/dom.js";

export const MANIFEST_URL = "/wb/pwa/manifest.webmanifest";
export const SW_URL = "/wb/pwa/sw.js";
export const SW_SCOPE = "/workbench";
const THEME_COLOR = "#23684d";

function ensureHeadLink(rel, href) {
  if (typeof document === "undefined" || !document.head) return;
  const existing = document.head.querySelector(`link[rel="${rel}"]`);
  if (existing) return;
  const link = document.createElement("link");
  link.setAttribute("rel", rel);
  link.setAttribute("href", href);
  document.head.appendChild(link);
}

function ensureThemeMeta(color) {
  if (typeof document === "undefined" || !document.head) return;
  const existing = document.head.querySelector('meta[name="theme-color"]');
  if (existing) return;
  const meta = document.createElement("meta");
  meta.setAttribute("name", "theme-color");
  meta.setAttribute("content", color);
  document.head.appendChild(meta);
}

export function initPwa(getT) {
  ensureHeadLink("manifest", MANIFEST_URL);
  ensureThemeMeta(THEME_COLOR);

  if (typeof navigator !== "undefined" && navigator.serviceWorker && typeof navigator.serviceWorker.register === "function") {
    navigator.serviceWorker.register(SW_URL, { scope: SW_SCOPE }).catch(() => {
      // Service Worker registration is optional (e.g. plain HTTP LAN origin or disabled storage).
    });
  }

  if (typeof window === "undefined" || typeof document === "undefined" || !document.body) {
    return { syncText() {} };
  }

  const textNode = h("p", { class: "wb-offline-text" });
  const banner = h(
    "div",
    { class: "wb-offline-banner", attrs: { role: "status", "aria-live": "polite", hidden: true } },
    textNode,
  );
  document.body.prepend(banner);

  const syncText = () => {
    const t = typeof getT === "function" ? getT() : (key) => key;
    textNode.textContent = t("pwa.offlineBanner");
  };
  const syncOnline = () => {
    syncText();
    banner.hidden = typeof navigator === "undefined" ? true : navigator.onLine !== false;
  };

  syncOnline();
  window.addEventListener("online", syncOnline);
  window.addEventListener("offline", syncOnline);
  return { syncText, syncOnline, banner };
}
