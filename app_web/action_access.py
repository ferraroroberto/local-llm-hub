"""Who may run a machine action: this machine, the owner's tailnet, or the token.

Stricter than the admin API's own rules, because an action can take Docker or a
process down: an unset token and the address allowlist admit nobody here. The
tailnet is admitted without a token, so it has to be told apart from a public
tunnel, which reaches the hub over loopback in the same way.

``tailscale serve`` overwrites ``X-Forwarded-For`` with the one address of the
tailnet device that called and marks a public Funnel request with
``Tailscale-Funnel-Request``; both are set by Tailscale after dropping what the
client sent. cloudflared always adds its ``cf-`` headers, and an ordinary reverse
proxy appends to ``X-Forwarded-For``, so a client that forges a tailnet address
through one of them still arrives with a header or a second address that gives
it away.
"""

from __future__ import annotations

import hmac
import ipaddress
import re
from typing import Mapping, Optional

ACTIONS_PATH = "/api/machines/actions"
# Tailscale's address blocks for devices: https://tailscale.com/kb/1033/ip-and-dns-addresses
_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_PUBLIC_TUNNEL_PREFIXES = ("cf-", "cdn-loop", "tailscale-funnel-request", "forwarded", "via", "x-real-ip")


def is_action_path(path: str) -> bool:
    """Whether ``path`` (the sub-app's view) is one of the action routes."""
    return path == ACTIONS_PATH or path.startswith(ACTIONS_PATH + "/")


def _in_tailnet(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return False
    return any(ip in block for block in _TAILNET)


def _off_tailnet_page(headers: Mapping[str, str]) -> bool:
    """Whether a browser made the request for a page other than this hub's own.

    The hub's own page sends its own host as ``Origin``. Its name has to be a tailnet
    name or address too, so a public name pointed at a tailnet address is refused."""
    origin = (headers.get("origin") or "").strip().lower()
    if not origin:
        return (headers.get("sec-fetch-site") or "same-origin").strip().lower() not in ("same-origin", "none")
    scheme, _, host = origin.partition("://")
    name = re.sub(r":\d+$", "", host).strip("[]")
    # Behind tailscale serve the name the browser used is in the forwarded header, which Tailscale sets itself.
    own = (headers.get("x-forwarded-host") or headers.get("host") or "").strip().lower()
    return (scheme not in ("http", "https") or host != own
            or not (name.endswith(".ts.net") or _in_tailnet(name)))


def is_tailnet_caller(client_host: str, server_host: str, headers: Mapping[str, str], loopback: bool) -> bool:
    """Whether the request comes from a device on the tailnet.

    ``server_host`` is the address it arrived on: a direct call has to use the
    machine's own tailnet address as well, because other networks share the block."""
    if any(name.lower().startswith(_PUBLIC_TUNNEL_PREFIXES) for name in headers.keys()) or _off_tailnet_page(headers):
        return False
    forwarded = headers.get("x-forwarded-for")
    if loopback:
        return forwarded is not None and _in_tailnet(forwarded)
    return forwarded is None and _in_tailnet(client_host) and _in_tailnet(server_host)


def holds_token(presented: str, token: Optional[str]) -> bool:
    """Whether the request carries the configured token; no configured token never matches."""
    expected = (token or "").strip()
    return bool(expected and presented) and hmac.compare_digest(presented.encode(), expected.encode())
