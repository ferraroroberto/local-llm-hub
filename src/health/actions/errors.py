"""The one way an action says no."""

from __future__ import annotations


class ActionRefused(Exception):
    """Nothing was done. ``kind`` is stable for a caller, ``reason`` is the sentence for a person."""

    def __init__(self, kind: str, reason: str, status: int = 409) -> None:
        super().__init__(reason)
        self.kind, self.reason, self.status = kind, reason, status
