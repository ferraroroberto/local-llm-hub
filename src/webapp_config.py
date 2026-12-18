"""Webapp-specific configuration loader for the /admin sub-app.

Stored separately from ``config/models.yaml`` because these settings are
secrets/instance-local, not model routing. Nothing in the admin SPA writes
this file — it is authored by hand-editing ``config/webapp_config.json`` and
by the tray's ``ensure_auth_token`` on first boot (minting a bearer token if
none exists). The parent hub, the /admin sub-app and the tray all read it so
every surface shares one source of truth.

Holds:
  * auth token (bearer) and optional password gate
  * tailnet allowlist (extra IPs/CIDRs beyond loopback that bypass
    bearer-token enforcement)
  * CORS allowed origins (extra browser origins beyond loopback that may
    read a hub response from page JavaScript)
"""

from __future__ import annotations

import ipaddress
import json
import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode, urlparse, urlunparse

from .atomic_write import atomic_write_text
from .fsio.runtime_files import make_dirs

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "webapp_config.json"
SAMPLE_CONFIG_PATH = PROJECT_ROOT / "config" / "webapp_config.sample.json"


@dataclass
class WebappConfig:
    """User-authored, persisted webapp settings."""

    # Bearer token enforced when the request did NOT come from a
    # loopback IP. Empty string disables enforcement entirely.
    auth_token: str = ""
    # Optional password gate that hands the bearer token back to the
    # browser when the user types it correctly. Lets a fresh device
    # bootstrap without copy-pasting a tokenised URL.
    auth_password: str = ""
    # Extra IPs / CIDRs allowed to bypass the bearer-token gate on top
    # of loopback. Empty by default — keep auth strict.
    extra_allowlist: list = field(default_factory=list)
    # Extra browser origins allowed to call the hub from page JavaScript,
    # on top of loopback (which is always allowed — see src/cors_policy.py).
    # Exact origins only, e.g. "https://llm.example.com"; a "*" entry is
    # dropped with a warning rather than honoured. Read once at startup,
    # so a change here needs a hub restart — unlike ``auth_token``.
    cors_allow_origins: list = field(default_factory=list)


class WebappConfigError(Exception):
    """The config file exists but could not be read or parsed.

    Deliberately not folded into ``WebappConfig()``: defaults are what an
    *unset* field means (``auth_token=""`` is "enforcement off"), so a caller
    handed defaults for a broken file acts on settings nobody chose.
    Each caller decides what "unknown" means for it.
    """


def load_webapp_config(path: Optional[Path] = None) -> WebappConfig:
    """Load the webapp config; defaults only when the file is absent.

    Raises :class:`WebappConfigError` when the file exists but is unreadable,
    not JSON, not a JSON object, or carries a field of an unusable type.
    """
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not target.exists():
        logger.info(
            f"📂 webapp_config not found at {target}, using defaults "
            f"(file will be created when settings change)"
        )
        return WebappConfig()

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"top level is {type(raw).__name__}, not an object")
        return WebappConfig(
            auth_token=str(raw.get("auth_token", "")),
            auth_password=str(raw.get("auth_password", "")),
            extra_allowlist=list(raw.get("extra_allowlist") or []),
            cors_allow_origins=list(raw.get("cors_allow_origins") or []),
        )
    except (OSError, ValueError, TypeError) as exc:
        # ValueError covers json.JSONDecodeError. The message names the file
        # and the parser's position, never the file's contents.
        raise WebappConfigError(f"could not read {target}: {exc}") from exc


def save_webapp_config(cfg: WebappConfig, path: Optional[Path] = None) -> Path:
    """Atomically write the config back to disk."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    make_dirs(target.parent)

    payload = {
        "auth_token": cfg.auth_token,
        "auth_password": cfg.auth_password,
        "extra_allowlist": cfg.extra_allowlist,
        "cors_allow_origins": cfg.cors_allow_origins,
    }

    atomic_write_text(target, json.dumps(payload, indent=2))
    logger.info(f"💾 Saved webapp_config to {target}")
    return target


def ensure_auth_token(cfg: Optional[WebappConfig] = None) -> WebappConfig:
    """Mint a random bearer token if the config has none. Returns the
    (possibly updated) config. Called by the tray on boot so the user
    never has an unprotected non-loopback hub by accident.

    Lets :class:`WebappConfigError` propagate: minting a token over an
    unreadable file would overwrite it, losing its password, allowlist and
    CORS origins.
    """
    cfg = cfg if cfg is not None else load_webapp_config()
    if cfg.auth_token:
        return cfg
    cfg.auth_token = secrets.token_urlsafe(32)
    save_webapp_config(cfg)
    logger.info("🔐 Generated a fresh bearer token for the admin webapp")
    return cfg


def append_auth_token(url: str, token: Optional[str]) -> str:
    """Return ``url`` with ``?token=<token>`` appended when ``token`` is set."""
    if not token:
        return url
    parsed = urlparse(url)
    existing = parsed.query
    extra = urlencode({"token": token})
    new_query = f"{existing}&{extra}" if existing else extra
    return urlunparse(parsed._replace(query=new_query))


LOOPBACK_BIND_HOST = "127.0.0.1"


def is_loopback_bind(host: str) -> bool:
    """True when ``host`` is reachable from this machine only."""
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip().strip("[]")).is_loopback
    except ValueError:
        # A hostname other than localhost can resolve to any interface.
        return False


def guarded_bind_host(
    bind_host: str,
    load: Callable[[], WebappConfig] = lambda: load_webapp_config(),
) -> str:
    """The address the hub may actually bind: ``bind_host`` unchanged when it
    is loopback or a bearer token is configured, loopback otherwise.

    A wide bind with ``auth_token == ""`` would serve every route to the
    network with enforcement off, so the hub narrows itself to loopback and
    logs why instead. An unreadable config is an unknown token, never "set",
    so it narrows too.
    """
    if is_loopback_bind(bind_host):
        return bind_host
    try:
        token = load().auth_token
    except WebappConfigError as exc:
        logger.error(
            "❌ hub.bind_host is %s but webapp_config could not be loaded (%s): "
            "binding %s only until the file is fixed",
            bind_host, exc, LOOPBACK_BIND_HOST,
        )
        return LOOPBACK_BIND_HOST
    if token:
        return bind_host
    logger.error(
        "❌ hub.bind_host is %s but no auth_token is set in "
        "config/webapp_config.json: binding %s only. Set a token (the "
        "Windows tray mints one on boot) and restart the hub to serve "
        "the network",
        bind_host, LOOPBACK_BIND_HOST,
    )
    return LOOPBACK_BIND_HOST
