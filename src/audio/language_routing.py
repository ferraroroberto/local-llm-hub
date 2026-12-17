"""Route a transcription to a backend that honours its ``language`` hint.

A caller that sends ``language=es`` has said what it needs. A backend that
auto-detects and ignores the hint (Parakeet) would drop it silently and answer
a plausible transcript in the wrong language. Each transcription row declares
the hints it can honour in ``models.yaml`` ``languages:`` (empty means any);
this module reads the hint from the request and narrows the candidate chain.

On the role path a model that cannot honour the hint is skipped: that is
routing, not failover, so it is logged at info. An explicitly addressed model
that cannot honour it is refused with a 400 naming both, never answered by a
different model and never answered in the wrong language.
"""

from __future__ import annotations

import logging
import re
from typing import List, Optional, Tuple

from fastapi import HTTPException

from ..model_registry import Model

logger = logging.getLogger(__name__)

_LANGUAGE_FIELD = re.compile(rb'name="language"\r?\n\r?\n([^\r\n]*)')
# Values that ask the backend to detect, which every backend can do.
_NO_HINT = {"", "auto"}


def language_hint(body: bytes) -> Optional[str]:
    """The request's explicit language as a lowercase base code (``EN-us`` →
    ``en``), or ``None`` when it sent none or asked for detection.

    Read from the raw multipart body the same way the ``model`` field is: the
    head first, where standard clients put plain fields, then the whole body.
    """
    match = _LANGUAGE_FIELD.search(body[: 16 * 1024]) or _LANGUAGE_FIELD.search(body)
    if not match:
        return None
    raw = match.group(1).decode("ascii", errors="ignore").strip().lower()
    code = re.split(r"[-_]", raw, maxsplit=1)[0]
    return None if code in _NO_HINT else code


def honours(model: Model, language: str) -> bool:
    """True when ``model`` can honour an explicit ``language`` hint."""
    return not model.languages or language in model.languages


def route_by_language(
    chain: List[Model], language: Optional[str], *, explicit: bool, requested: str,
) -> Tuple[List[Model], bool]:
    """The candidates that can honour ``language``, and whether any was skipped.

    ``explicit`` marks a request that addressed one concrete model: it is
    refused rather than narrowed. A role chain left with no candidate is
    refused too, since every remaining answer would ignore the hint.
    """
    if not language:
        return chain, False
    kept = [m for m in chain if honours(m, language)]
    if len(kept) == len(chain):
        return chain, False
    if explicit:
        model = chain[0]
        logger.warning(
            "⚠️ audio request rejected: %s cannot honour language=%s (honours %s)",
            model.id, language, ",".join(model.languages),
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"model '{model.id}' cannot honour language '{language}': it "
                f"auto-detects the spoken language and ignores the hint (it is "
                f"trusted for: {', '.join(model.languages)}). Address a model "
                f"that takes the hint, such as whisper, or the role (omit model) "
                f"to be routed to one."
            ),
        )
    for model in chain:
        if model not in kept:
            logger.info(
                "ℹ️ audio language skip: %s cannot honour language=%s (honours %s), "
                "routing %s to the next model in its chain",
                model.id, language, ",".join(model.languages), requested,
            )
    if not kept:
        raise HTTPException(
            status_code=400,
            detail=(
                f"no model in the {requested} chain can honour language "
                f"'{language}' (chain: {', '.join(m.id for m in chain)})"
            ),
        )
    return kept, True
