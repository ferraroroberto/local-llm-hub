"""Short-lived, single-use, path-bound tickets for URLs that cannot carry a header.

A WebSocket handshake and an ``EventSource`` cannot send ``Authorization``, so
the page asks ``POST /admin/api/auth/ticket`` (header-authenticated) for a
ticket bound to the one path it is about to open and puts that in the URL
instead of the reusable bearer. The first presentation burns the ticket, so one
copied out of a log, the history or a ``Referer`` header is already spent.

One store per process, shared by the ``/admin`` sub-app and the parent hub app:
the mint route lives on the first while a socket route on the second may redeem.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional
from urllib.parse import unquote

# Long enough for a phone on a slow link to open the connection right after
# asking, short enough that a leaked ticket is useless by the time anyone reads it.
TICKET_TTL_SECONDS = 30.0

# Unredeemed tickets are capped so a caller looping on the mint route cannot
# grow the store without bound; the oldest go first.
MAX_OUTSTANDING = 1000

# One request names every URL the page is about to open; a handful, never a bulk mint.
MAX_PATHS_PER_MINT = 4

QUERY_PARAM = "ticket"


@dataclass(frozen=True)
class _Ticket:
    path: str
    expires_at: float


def normalize_path(path: str) -> str:
    """The decoded form the server routes on, so a percent-encoded path the
    page built matches ``request.url.path``."""
    return unquote(path or "")


class TicketStore:
    """In-memory ticket store."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: Dict[str, _Ticket] = {}

    def mint(self, path: str) -> str:
        """A new ticket good once, for ``path`` only, for ``TICKET_TTL_SECONDS``."""
        now = self._clock()
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            self._tickets = {t: rec for t, rec in self._tickets.items() if rec.expires_at > now}
            while len(self._tickets) >= MAX_OUTSTANDING:
                self._tickets.pop(next(iter(self._tickets)))
            self._tickets[ticket] = _Ticket(normalize_path(path), now + TICKET_TTL_SECONDS)
        return ticket

    def redeem(self, ticket: str, path: str) -> bool:
        """Whether ``ticket`` is live and was minted for ``path``.

        Any presentation spends it, a refused one included: a ticket offered on
        the wrong path has leaked somewhere and must not be tried again.
        """
        if not ticket:
            return False
        with self._lock:
            record = self._tickets.pop(ticket, None)
        if record is None or record.expires_at <= self._clock():
            return False
        return record.path == normalize_path(path)


TICKETS = TicketStore()


def redeem_from_query(query_params, path: str) -> bool:
    """Spend the ``?ticket=`` of a URL; whether it is good for ``path``."""
    return TICKETS.redeem((query_params.get(QUERY_PARAM) or "").strip(), path)


def mintable_path(path: Optional[str]) -> bool:
    """Only the hub's own authenticated GET/socket URLs get tickets, never an arbitrary path."""
    from src.audio.server_audio_stream import STREAM_PATH

    path = normalize_path(path or "")
    return path == STREAM_PATH or path.startswith("/admin/api/") or path == "/admin/frontier"
