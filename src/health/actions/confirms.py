"""Single-use confirms: a dry run issues one, and only that exact action can spend it."""

from __future__ import annotations

import secrets
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple

from src.health.actions.errors import ActionRefused

CONFIRM_TTL_S = 120.0
_MAX_OUTSTANDING = 100


class Issued(NamedTuple):
    action: str
    target: Dict[str, Any]
    key: List[Any]
    expires_at: float


class ConfirmStore:
    """In memory only, so a hub restart voids every outstanding confirm."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._issued: Dict[str, Issued] = {}

    def issue(self, action: str, target: Dict[str, Any], key: List[Any]) -> str:
        confirm = secrets.token_urlsafe(24)
        with self._lock:
            while len(self._issued) >= _MAX_OUTSTANDING:
                self._issued.pop(next(iter(self._issued)))
            self._issued[confirm] = Issued(action, target, key, self._clock() + CONFIRM_TTL_S)
        return confirm

    def redeem(self, confirm: str, action: str, target: Dict[str, Any]) -> Issued:
        """Spend ``confirm``. Any presentation spends it, a refused one included."""
        with self._lock:
            issued = self._issued.pop(confirm, None)
        if issued is None:
            raise ActionRefused("confirm-unknown", "Refused: this confirm was already used or never issued. Do a new dry run")
        if self._clock() > issued.expires_at:
            raise ActionRefused("confirm-expired", "Refused: this confirm is older than 2 minutes. Do a new dry run")
        if (issued.action, issued.target) != (action, target):
            raise ActionRefused("confirm-mismatch", "Refused: this confirm was issued for something else. Do a new dry run")
        return issued
