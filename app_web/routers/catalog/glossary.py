"""Glossary tab API — view/edit the transcription dictionary + mine suggestions.

Backs the inline dictionary editor that opens from a whisper row on the
Models tab. The dictionary itself
(``config/transcription_glossary.json``) is owned by
``src.audio.transcription_glossary``; this router is a thin CRUD + mining shell
over it:

  * ``GET  /api/glossary``       → the editable ``{replacements, boost_terms}``
    plus ``boost_budget`` (token estimate and the terms launch would drop).
  * ``PUT  /api/glossary``       → validate + persist, invalidating the
    replacement-rule cache so edits apply without a hub restart.
  * ``POST /api/glossary/mine``  → run the transcript miner (reads
    voice-transcriber's session API) and return reviewable suggestions —
    never writes.
  * ``GET  /api/aliases``        → the shared alias file, read-only: the one
    place downstream consumers (journal skill, voice transcriber) read the
    proper-noun / mishear knowledge from. There is deliberately no write
    route; the file is hand-edited.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, HTTPException

from src.audio import transcription_glossary as tg
from src.safe_files.safe_redact import redact

logger = logging.getLogger(__name__)
router = APIRouter()


def _boost_budget() -> Dict[str, Any]:
    """Token-budget view of the *saved* boost vocabulary, as launch would use it."""
    plan = tg.build_boost_plan()
    return {
        "budget": plan.budget,
        "total_tokens": plan.total_tokens,
        "used_tokens": plan.used_tokens,
        "dropped": plan.dropped,
    }


@router.get("/api/glossary")
async def get_glossary() -> Dict[str, Any]:
    """Return the editable dictionary shape plus the boost token-budget view."""
    return {**tg.load_glossary(), "boost_budget": _boost_budget()}


@router.get("/api/aliases")
async def get_aliases() -> Dict[str, Any]:
    """Return the shared alias entries ``{canonical, variants, kind}``."""
    aliases = tg.load_aliases()
    return {"aliases": aliases, "count": len(aliases)}


@router.put("/api/glossary")
async def put_glossary(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Persist an edited dictionary.

    Writes ``config/transcription_glossary.json`` atomically and clears the
    replacement-rule cache. ``boost_terms`` changes only bind on the next
    whisper launch (boosting is a launch-time arg) — surfaced to the user
    via ``boost_terms_need_restart``.
    """
    try:
        saved = tg.save_glossary(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "glossary": saved,
        "boost_budget": _boost_budget(),
        # Replacement edits are live now; boost-term edits need a relaunch.
        "boost_terms_need_restart": True,
    }


@router.post("/api/glossary/mine")
async def mine_glossary(payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Mine recent transcripts for candidate boost terms + replacements.

    Reads the last *N* days from voice-transcriber's session API over
    loopback and returns reviewable suggestions; it never writes the
    dictionary. ``days`` may override the configured default.
    """
    from src.audio.dictionary_miner import MinerError, mine_suggestions

    days = None
    if isinstance(payload, dict) and payload.get("days") is not None:
        try:
            days = int(payload["days"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="'days' must be an integer")

    try:
        return await mine_suggestions(days=days)
    except MinerError as exc:
        # The corpus app being down / unreachable is an expected, recoverable
        # condition — surface it as 502 with a readable message, not a 500.
        raise HTTPException(status_code=502, detail=redact(exc))
