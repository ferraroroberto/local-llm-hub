"""What a dry run answers and what a finished action reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, NamedTuple, Optional

CONFIRMED, NOT_CONFIRMED, FAILED = "confirmed", "not confirmed", "failed"


@dataclass(frozen=True)
class Plan:
    """``takes_down`` names everything the action ends; ``key`` is what must not have
    changed between the dry run and the action."""

    takes_down: List[str]
    notes: List[str] = field(default_factory=list)
    key: List[Any] = field(default_factory=list)
    readings: Dict[str, Any] = field(default_factory=dict)


class Outcome(NamedTuple):
    """``result`` rests on a reading taken after the action, never on the command's own answer."""

    result: str
    detail: str
    readings: Optional[Dict[str, Any]] = None
