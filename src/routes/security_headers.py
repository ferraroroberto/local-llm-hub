"""Browser hardening headers on every HTTP response of the hub.

The admin SPA keeps its bearer token in the page's storage, so a page that
frames it can trick a signed-in owner into clicking its controls (restart,
reboot, stop). ``frame-ancestors 'none'`` plus ``X-Frame-Options: DENY`` refuse
every framing parent; no fleet app embeds the admin. ``nosniff`` stops a
browser from executing a response as a type its server did not declare, and
``no-referrer`` keeps a bookmarked ``?token=`` URL out of the ``Referer`` sent to any
link the page opens.

A pure ASGI layer rather than ``BaseHTTPMiddleware``: it only edits the
``http.response.start`` message, so event streams and large bodies pass
through unbuffered. A header a route already set wins.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, MutableMapping

from starlette.datastructures import MutableHeaders

Message = MutableMapping[str, Any]
ASGIApp = Callable[[Message, Callable[[], Awaitable[Message]], Callable[[Message], Awaitable[None]]], Awaitable[None]]

SECURITY_HEADERS = (
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy", "frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)


class SecurityHeadersMiddleware:
    """Add :data:`SECURITY_HEADERS` to each HTTP response that lacks them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Message, receive: Callable[[], Awaitable[Message]],
                       send: Callable[[Message], Awaitable[None]]) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    if name not in headers:
                        headers.append(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
