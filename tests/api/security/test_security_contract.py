"""Remote-control security contract: this hub's redirect, replay and ticket behaviour.

The checks live in fleet_ratchets.security_contract; each test below drives the hub's own code
path. The hub serves no webhook, so the replay control is exempt (marker below). Contract:
docs/ratchets/safety/security-ratchet.md ("Safe remote control").
"""

from __future__ import annotations

import functools

from fleet_ratchets.security_contract import (
    assert_redirect_to_metadata_refused,
    assert_ticket_single_use,
)

from scripts import _lib
from src.safe_outbound import OutboundRefused
from src.safe_outbound import fetch as safe_fetch
from tests.routers.test_url_tickets import (  # noqa: F401 - fixtures pytest injects by name
    _WS_PATH,
    _mint,
    _never_dial_upstream,
    _ws_admitted,
    client,
)

# security-contract-exempt: replay: the hub exposes no webhook route; every POST it serves is a
# bearer- or loopback-gated admin or model call, and no provider delivers signed events to it.


def test_a_redirect_to_the_metadata_address_is_refused(monkeypatch) -> None:
    # The installer's release lookup is the hub's outbound fetch of a URL it did not hard-code.
    # Loopback is allowed only so the test's own server can be the first hop.
    monkeypatch.setattr(_lib, "safe_fetch", functools.partial(safe_fetch, allow_loopback=True))

    def fetch(url: str) -> object:
        try:
            return _lib.fetch_release(url)
        except _lib.InstallError as exc:
            # The installer wraps a refusal; the contract wants the refusal itself, not any failure.
            if isinstance(exc.__cause__, OutboundRefused):
                raise exc.__cause__ from None
            raise

    assert_redirect_to_metadata_refused(fetch, refused=OutboundRefused)


def test_a_socket_ticket_opens_one_connection(client) -> None:  # noqa: F811 - the imported fixture
    assert_ticket_single_use(
        mint=lambda: _mint(client, _WS_PATH),
        redeem=lambda ticket: _ws_admitted(client, ticket),
    )
