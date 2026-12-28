"""PWA static shell endpoints under ``/wb/pwa/``.

Serves the Web App Manifest, minimal static-shell-only Service Worker, and app icon.
These routes return fixed static shell assets with zero user, experiment, or device data.
The Service Worker strictly caches only static shell files and never caches API responses or
sensitive user/experiment data.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Response

SW_PATH = Path(__file__).resolve().parent.parent / "web" / "workbench" / "sw.js"

MANIFEST: dict[str, object] = {
    "name": "DiAGRI Workbench",
    "short_name": "DiAGRI",
    "description": "DiAGRI multi-bot autonomous plant research workbench",
    "start_url": "/workbench",
    "scope": "/workbench",
    "display": "standalone",
    "background_color": "#f4f6ef",
    "theme_color": "#23684d",
    "icons": [
        {
            "src": "/wb/pwa/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#23684d"/>'
    '<path d="M16 48C16 27 31 14 48 14c0 17-13 34-32 34z" '
    'fill="none" stroke="#f4f6ef" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M16 48l19-19" fill="none" stroke="#f4f6ef" stroke-width="4" stroke-linecap="round"/>'
    "</svg>"
)


def add_pwa_routes(router: APIRouter) -> None:
    """Mount fixed public PWA shell endpoints on ``router``."""
    manifest_body = json.dumps(MANIFEST, ensure_ascii=False, indent=2)

    @router.get("/pwa/manifest.webmanifest")
    async def manifest():
        return Response(
            content=manifest_body,
            media_type="application/manifest+json; charset=utf-8",
        )

    @router.get("/pwa/sw.js")
    async def service_worker():
        script = SW_PATH.read_text(encoding="utf-8")
        return Response(
            content=script,
            media_type="application/javascript; charset=utf-8",
            headers={"Service-Worker-Allowed": "/workbench"},
        )

    @router.get("/pwa/icon.svg")
    async def app_icon():
        return Response(
            content=ICON_SVG,
            media_type="image/svg+xml; charset=utf-8",
        )
