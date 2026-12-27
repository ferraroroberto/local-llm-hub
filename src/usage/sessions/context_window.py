"""Context %: how full the model's context window was on one model call.

``context % = 100 * prompt tokens of one model call (cached included) / model window``.
The definition and the window table are the ones github-copilot-usage documents, so the
two apps' figures compare; a test holds this table and ``docs/clients/session-database.md``
equal. A model with no known window is unknown (``None``), never 0.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, Optional

# Canonical model name -> the vendor's published window in tokens. Exact names only:
# a model never inherits a sibling's window.
WINDOWS: Dict[str, int] = {
    "claude-haiku-4.5": 200_000,
    "claude-haiku-5.5": 1_000_000,
    "claude-sonnet-4": 200_000,
    "claude-sonnet-4.5": 200_000,
    "claude-sonnet-4.6": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-sonnet-5.5": 1_000_000,
    "claude-sonnet-5.6": 1_000_000,
    "claude-opus-4.5": 200_000,
    "claude-opus-4.6": 1_000_000,
    "claude-opus-4.7": 1_000_000,
    "claude-opus-4.8": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-opus-5.5": 1_000_000,
    "claude-opus-5.6": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-fable-5.2": 1_000_000,
    "gpt-4.1": 1_047_576,
    "gpt-4o": 128_000,
    "gpt-5": 400_000,
    "gpt-5-mini": 400_000,
    "gpt-5.1": 400_000,
    "gpt-5.2": 400_000,
    "gpt-5.3-codex": 400_000,
    "gpt-5.4": 1_050_000,
    "gpt-5.4-mini": 400_000,
    "gpt-5.5": 1_050_000,
    "gpt-5.6-luna": 1_050_000,
    "gpt-5.6-terra": 1_050_000,
    "gpt-5.6-sol": 1_050_000,
    "gpt-6-luna": 1_050_000,
    "gpt-6.1-terra": 1_050_000,
    "gpt-6.1-sol": 1_050_000,
    "gemini-3-flash": 1_048_576,
    "gemini-3-flash-preview": 1_048_576,
    "gemini-3.1-pro": 1_048_576,
    "gemini-3.1-pro-preview": 1_048_576,
    "mai-code-2": 1_050_000,
    "mai-code-2-flash": 1_050_000,
}

# The marks turns are counted above (strictly), in percent.
THRESHOLDS = (20, 30)

_SEPARATORS = re.compile(r"[\s_\-]+")
_DATE_SUFFIX = re.compile(r"-20\d{2}-?(?:0[1-9]|1[0-2])-?(?:0[1-9]|[12]\d|3[01])$")
# "claude-sonnet-4-5" is how the vendor's API spells "claude-sonnet-4.5".
_CLAUDE_HYPHEN_VERSION = re.compile(r"^(claude-[a-z]+-\d+)-(\d{1,2})$")


def canonical_model(model: str) -> str:
    """The name two spellings of one model share: case, separators and release date removed."""
    text = unicodedata.normalize("NFKC", model or "").casefold().strip()
    text = _SEPARATORS.sub("-", text).strip("-")
    text = _DATE_SUFFIX.sub("", text).strip("-") or text
    return _CLAUDE_HYPHEN_VERSION.sub(r"\1.\2", text) or "unknown"


def window_for(model: str) -> Optional[int]:
    """The model's window in tokens, or None when it is not in the table."""
    return WINDOWS.get(canonical_model(model))


def context_pct(tokens: Optional[int], model: str) -> Optional[float]:
    """Context % of one call, one decimal; None when the prompt or the window is unknown."""
    window = window_for(model)
    if window is None or not tokens or tokens < 0:
        return None
    return round(100.0 * tokens / window, 1)
