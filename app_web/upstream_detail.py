"""The readable reason a failed loopback call to the hub came back with."""

from __future__ import annotations

import httpx


def upstream_detail(r: httpx.Response) -> str:
    """Readable message from a failed loopback answer.

    ``/v1/messages`` answers errors in the Anthropic envelope; the audio and
    image endpoints use FastAPI's ``{"detail": ...}``; anything else falls back
    to the raw text.
    """
    detail = r.text or f"HTTP {r.status_code}"
    try:
        body = r.json()
    except ValueError:
        return detail[:500]
    if isinstance(body, dict):
        err = body.get("error")
        detail = (
            (err.get("message") if isinstance(err, dict) else None)
            or body.get("detail")
            or detail
        )
    return str(detail)[:500]
