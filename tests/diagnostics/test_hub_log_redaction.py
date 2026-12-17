"""The access log never carries a credential from a request's query string."""

from __future__ import annotations

import io
import logging
import logging.config

from uvicorn.config import LOGGING_CONFIG

from src import hub_log

SECRET = "s3cr3t-T0ken_value"


def _access_line(path: str) -> tuple[str, list[str]]:
    """Log one access record the way uvicorn's protocol does, after uvicorn's own
    dictConfig, and return what its stdout handler and the Hub tab ring saw."""
    logging.config.dictConfig(LOGGING_CONFIG)
    hub_log.install_root_handler()
    access = logging.getLogger("uvicorn.access")
    stream = io.StringIO()
    capture = logging.StreamHandler(stream)
    capture.setFormatter(logging.getLogger("uvicorn.access").handlers[0].formatter)
    access.addHandler(capture)
    try:
        access.info('%s - "%s %s HTTP/%s" %d', "100.64.0.9:0", "GET", path, "1.1", 200)
    finally:
        access.removeHandler(capture)
    return stream.getvalue(), hub_log.HUB_LOG.lines(5)


def test_token_query_is_redacted_on_every_handler() -> None:
    out, ring = _access_line(f"/admin/api/hub/log/tail?token={SECRET}&n=50")
    assert SECRET not in out
    assert SECRET not in ring[-1]
    assert "token=<redacted>&n=50" in out
    assert "token=<redacted>&n=50" in ring[-1]


def test_other_credential_names_are_redacted() -> None:
    for name in ("api_key", "key", "password", "TOKEN"):
        out, _ = _access_line(f"/admin/?{name}={SECRET}")
        assert SECRET not in out, name


def test_filter_installed_once() -> None:
    hub_log.install_root_handler()
    hub_log.install_root_handler()
    access = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, hub_log.CredentialRedactFilter) for f in access.filters) == 1


def test_ordinary_query_untouched() -> None:
    assert hub_log.redact_credentials("/v1/models?monkey=1&limit=5") == "/v1/models?monkey=1&limit=5"
