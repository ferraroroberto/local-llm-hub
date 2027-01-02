"""Save every dictation the hub transcribes in voice-transcriber's history.

After a successful speech-to-text result, the text is sent in the background to
voice-transcriber's ``POST /api/save-text`` with the calling app as ``source``
(the repo part of ``X-Client-Id``). Best effort: the caller's response never
waits for the save, and a failed save is one info line.

``config/dictation_history.json`` holds the global switch, voice-transcriber's
address and the client ids that are never forwarded; it is read per dictation,
so an edit applies at once. ``LLM_HUB_DICTATION_HISTORY=0`` turns forwarding
off for a process, which test hubs set so they never write to a live history.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import wave
from pathlib import Path
from typing import Any, Dict, Optional, Set
from urllib.parse import urlsplit

import httpx

from src.concurrency.pools import BACKGROUND, run_on

from ..atomic_write import read_json

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "dictation_history.json"
ENV_SWITCH = "LLM_HUB_DICTATION_HISTORY"
# Marks a request one hub sends to another: the first hub saves the dictation,
# so the second must not (a stream's decode passes would each be saved too).
RELAYED_HEADER = "X-Hub-Relayed"
# voice-transcriber keeps its own takes already; this hub's own calls are
# model pings and benchmarks, not dictations.
_NEVER_FORWARDED = frozenset({"voice-transcriber", "local-llm-hub"})
_UNIDENTIFIED = "unknown"
_SAVE_TIMEOUT_S = 5.0

# The event loop holds tasks weakly; this keeps a save alive until it ends.
_PENDING: Set["asyncio.Task[None]"] = set()


def save_target(client_id: str, *, relayed: bool = False) -> Optional[Dict[str, str]]:
    """``{"base_url", "source"}`` when this caller's dictation is to be saved,
    else ``None``."""
    if relayed or os.environ.get(ENV_SWITCH) == "0":
        return None
    config = read_json(CONFIG_PATH, "dictation history config")
    if not isinstance(config, dict) or not config.get("enabled"):
        return None
    base_url = str(config.get("base_url") or "").rstrip("/")
    client = client_id.strip()
    source = client.split("/", 1)[0] or _UNIDENTIFIED
    skipped = {str(entry) for entry in config.get("skip_client_ids") or []}
    if not base_url or source in _NEVER_FORWARDED or skipped & {client, source}:
        return None
    return {"base_url": base_url, "source": source}


def wav_seconds(body: bytes) -> Optional[float]:
    """Length of the first PCM WAV found in ``body`` (a bare file or a
    multipart upload); ``None`` for any other audio."""
    start = body.find(b"RIFF")
    if start < 0:
        return None
    try:
        with wave.open(io.BytesIO(body[start:]), "rb") as clip:
            return round(clip.getnframes() / clip.getframerate(), 2)
    except (wave.Error, EOFError, ZeroDivisionError):
        return None


def transcript_of(content: bytes, content_type: str) -> Dict[str, Any]:
    """The dictated ``text`` in a transcription response, with the ``language``
    and ``duration`` a ``verbose_json`` answer adds. Subtitle formats are not
    dictations and give no text."""
    if "json" in content_type:
        try:
            document = json.loads(content)
        except ValueError:
            return {}
        return document if isinstance(document, dict) else {}
    text = content.decode("utf-8", "replace")
    if text.startswith("WEBVTT") or " --> " in text:
        return {}
    return {"text": text}


def forward(
    target: Dict[str, str], text: Any, *, language: Optional[str] = None,
    duration: Optional[float] = None,
) -> None:
    """Start the save and return at once; empty text is not saved."""
    if not isinstance(text, str) or not text.strip():
        return
    payload: Dict[str, Any] = {"text": text.strip(), "source": target["source"]}
    if language:
        payload["language"] = language
    if duration is not None:
        payload["duration_seconds"] = duration
    task = asyncio.get_running_loop().create_task(_save(target["base_url"], payload))
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


def _post(url: str, payload: Dict[str, Any]) -> None:
    # voice-transcriber's certificate is self-signed on loopback only.
    loopback = urlsplit(url).hostname in {"127.0.0.1", "localhost", "::1"}
    # security-exempt: url is base_url from the owner-edited config/dictation_history.json; no request reaches it
    httpx.post(url, json=payload, verify=not loopback, timeout=_SAVE_TIMEOUT_S).raise_for_status()


async def _save(base_url: str, payload: Dict[str, Any]) -> None:
    try:
        await run_on(BACKGROUND, _post, f"{base_url}/api/save-text", payload)
    except Exception as exc:  # noqa: BLE001 - best effort, whatever went wrong
        logger.info(
            "ℹ️ dictation from %s not saved to history: %s: %s",
            payload["source"], type(exc).__name__, exc,
        )
