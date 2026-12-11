"""The archived source of an evidence card, offered for download (a person verifies a card the
literature role proposed by reading what it read).

The bytes came from the open web and may be hostile HTML or PDF. They are never rendered by the
browser: the answer is an octet stream attachment, sandboxed, uncached, and not sniffed. The file
name is built from the sha256 and a fixed extension, never from the card or its URL.
"""

import json

from fastapi import Response

from growbridge.archive.store import Archive
from growbridge.literature.store import SourceMissing, SourceStore
from growbridge.ports import Denied

NAME_CHARS = 12
EXTENSIONS = {
    "application/pdf": "pdf",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "txt",
}
HEADERS = {
    "Content-Type": "application/octet-stream",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "Cache-Control": "no-store",
}


def extension_of(archive: Archive, sha256: str) -> str:
    """What the archived bytes are, from the snapshot that recorded them; ``bin`` when unknown."""
    rows = archive.db.query(
        "SELECT body FROM artifacts WHERE json_extract(body, '$.sha256') = ?"
        " AND json_extract(body, '$.kind') = 'source_snapshot' ORDER BY seq",
        (sha256,),
    )
    for row in rows:
        parameters = json.loads(row["body"]).get("parameters") or {}
        if parameters.get("source_kind") == "openalex":
            return "json"
        found = EXTENSIONS.get(str(parameters.get("content_type", "")))
        if found:
            return found
    return "bin"


def source_response(archive: Archive, sources: SourceStore, card_id: str) -> Response:
    """The card's archived source bytes as a download; ``Denied`` when there is none to give."""
    card = next(iter(archive.evidence([card_id])), None)
    if card is None or not card.source_sha256:
        raise Denied(
            "state",
            f"unknown evidence card {card_id}",
            reason="record_not_found",
            params={"record_kind": "evidence_card", "record_id": card_id},
        )
    sha = card.source_sha256
    try:
        data = sources.get(sha)
    except (SourceMissing, ValueError, OSError):
        raise Denied(
            "unavailable",
            f"the archived source {sha} is missing",
            reason="source_file_missing",
            params={"sha256": sha},
        ) from None
    name = f"{sha[:NAME_CHARS]}.{extension_of(archive, sha)}"
    headers = {**HEADERS, "Content-Disposition": f'attachment; filename="{name}"'}
    return Response(content=data, headers=headers)
