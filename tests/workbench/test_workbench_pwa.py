"""Tests for PWA manifest, minimal static-shell Service Worker, icon, and CSP compliance."""

from __future__ import annotations

import re
from pathlib import Path

from workbench_support import Bench

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
WEB_WB = Path(__file__).resolve().parents[2] / "src" / "growbridge" / "web" / "workbench"


def test_pwa_manifest_route_and_headers(tmp_path):
    bench = Bench(tmp_path)
    resp = bench.lan.get("/wb/pwa/manifest.webmanifest")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/manifest+json")
    assert resp.headers["content-security-policy"] == CSP
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["cache-control"] == "no-store"

    data = resp.json()
    assert data["start_url"] == "/workbench"
    assert data["scope"] == "/workbench"
    assert data["display"] == "standalone"
    assert data["icons"] and all(icon["src"].startswith("/") for icon in data["icons"])


def test_pwa_service_worker_route_headers_and_static_only_policy(tmp_path):
    bench = Bench(tmp_path)
    resp = bench.lan.get("/wb/pwa/sw.js")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/javascript")
    assert resp.headers["service-worker-allowed"] == "/workbench"
    assert resp.headers["content-security-policy"] == CSP

    script = resp.text
    assert "SHELL_CACHE" in script
    assert "isStaticShellPath" in script
    assert "text/event-stream" in script
    assert "application/json" in script
    # Never precaches any API/user/experiment endpoints
    forbidden_paths = (
        "/wb/me",
        "/wb/projects",
        "/wb/inbox",
        "/wb/environment",
        "/status",
        "/history",
    )
    for forbidden in forbidden_paths:
        assert forbidden not in script


def test_pwa_icon_route(tmp_path):
    bench = Bench(tmp_path)
    resp = bench.lan.get("/wb/pwa/icon.svg")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/svg+xml")
    assert "<svg" in resp.text and "</svg>" in resp.text
    assert resp.headers["content-security-policy"] == CSP


def test_workbench_js_modules_have_no_csp_or_html_injection_violations():
    forbidden_html = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b")
    forbidden_eval = re.compile(r"\b(eval\s*\(|new\s+Function\s*\()")
    js_files = sorted(WEB_WB.rglob("*.js"))
    assert js_files
    for path in js_files:
        text = path.read_text(encoding="utf-8")
        assert not forbidden_html.search(text), f"HTML injection primitive in {path.name}"
        assert not forbidden_eval.search(text), f"CSP-unsafe eval/Function in {path.name}"
