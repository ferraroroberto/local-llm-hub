"""Resolve which host profile from config/models.yaml applies to this machine.

The registry keeps per-host settings (which models are enabled, etc.)
keyed by a short id. At runtime we pick the matching row based on
`sys.platform` and hostname, with `default: true` as a tiebreaker and
`LOCAL_LLM_HUB_HOST` as an explicit override, set in the environment or in
`.env`.

``_load_config()`` below is also the single cached YAML loader for
``config/models.yaml`` — ``src/model_registry.py`` imports it directly
rather than keeping its own parallel cache of the same file.

Machine *identity* is deliberately NOT in that committed file: this
repo is public, and the per-host addressing (`address`, `tailscale`, `mac`,
`ssh_user`, `rdp`) is a map of a private network, as is the `actions_runner`
block that names a hosted CI runner. Those six fields live in
a gitignored sibling, ``config/machines.local.yaml``, which ``_load_config()``
merges onto the ``hosts:`` rows -- same committed-sample pattern this repo
already uses for ``config/machine_specs.yaml`` and ``config/webapp_config.json``.
The overlay is optional by design: a fresh clone without one boots fine and
every peer-dependent feature simply stays inert (all five fields are
``Optional`` on ``HostProfile``, and ``can_ssh`` already degrades to False).
It warns, because a measurement taken without it silently covers one machine.
A linked git worktree has no overlay of its own (git checks out tracked files
only), so it reads the primary checkout's: see ``machines_path()``.

The same overlay carries one non-identity field, ``dormant``: whether
a machine is intentionally off is a fact about *this* operator's fleet, set
from Settings, so it lives machine-local too and never reaches a commit.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "models.yaml"
ENV_PATH = PROJECT_ROOT / ".env"
ENV_OVERRIDE = "LOCAL_LLM_HUB_HOST"


@dataclass(frozen=True)
class HostProfile:
    id: str
    platform: str
    enabled: List[str]
    hostname: Optional[str] = None
    default: bool = False
    source: str = ""  # human-readable description of how we picked it
    # LAN address (IP or resolvable hostname) other hosts dial to reach this
    # machine's own hub — e.g. "192.168.1.11". Unset on hosts nothing ever
    # proxies to (today, that's fine; only a host that owns a remote-tagged
    # model row needs one). See src/fleet/remote_proxy.py.
    address: Optional[str] = None
    # SSH login for the remote-bootstrap/sync endpoints — not a
    # secret, just which account to log in as; the private key path lives
    # in .env (LOCAL_LLM_HUB_SSH_KEY), never in this committed file. Unset
    # on hosts nothing ever SSHes into. See src/fleet/remote_bootstrap.py.
    ssh_user: Optional[str] = None
    # --- Machines-tab console metadata — never touches model routing.
    # A human label + one-line role + Lucide glyph id for the machine card.
    display_name: Optional[str] = None
    role: Optional[str] = None
    icon: Optional[str] = None
    # Intentionally off: a neutral card, never alerted on and never
    # reached by failover, placement, reconcile or sync. Set from Settings
    # into the machine-local overlay (or by hand in either file).
    dormant: bool = False
    # Tailscale magic-DNS hostname — peer reachability + off-LAN RDP target.
    tailscale: Optional[str] = None
    # Remote-Desktop launch target: {"address": ..., "user": ...}. Unset on
    # hosts with no RDP path (e.g. the local host, or SSH/VNC-only peers).
    rdp: Optional[Dict[str, str]] = None
    # Wired-NIC MAC address for Wake-on-LAN, e.g. "aa:bb:cc:dd:ee:ff".
    # WiFi WOL is unsupported — unset on hosts with no wired NIC (e.g. a
    # laptop) or that nothing ever wakes remotely.
    mac: Optional[str] = None
    # A GitHub Actions self-hosted runner this machine hosts: {dir, repo, name,
    # workflow}, every key optional (``fleet/actions_runner.py`` reads the repo
    # and name from the runner folder). An empty mapping enables the Runner
    # section with defaults; ``None`` means the machine hosts no runner. It
    # names a repo and a registered runner, so it is overlay-only.
    actions_runner: Optional[Dict[str, Any]] = None
    # Discrete-GPU VRAM ceiling in MB, promoted from docs/operations/machines.md's
    # prose hardware facts. The fleet placement grid sums a host's placed
    # models' ``est_vram_mb`` and warns (advisory only, never blocks) when the
    # total exceeds this. Unset on hosts with no discrete-VRAM notion to check
    # against — the Apple-silicon Mac Mini (unified memory) and managed-only
    # boxes that serve no models; a host with no ceiling never warns.
    vram_mb: Optional[int] = None
    # Total system RAM in MB, promoted from docs/operations/machines.md's prose
    # hardware facts like ``vram_mb`` above. Display-only context on the
    # Models tab's fleet summary — never feeds a warning or a routing
    # decision. Unset where the fact isn't documented.
    ram_mb: Optional[int] = None

    @property
    def can_ssh(self) -> bool:
        """True when this host has both an address and an ssh_user — the
        prerequisite for the SSH-driven actions (remote uptime, reboot,
        shutdown). The active host and any SSH-less peer return False."""
        return bool(self.address and self.ssh_user)


# Parsed-YAML cache, keyed by the resolved config path. The README's
# contract is "edit the YAML and restart the hub to pick up changes," so a
# single hub request shouldn't pay several YAML parses behind the scenes
# (resolve() + hub_port() + hub_bind_host() + model_registry's all_models()/
# desired_model_ids() all read the same file). Keying on the path means
# swapping ``CONFIG_PATH`` (as the tests do) transparently busts the cache.
_CONFIG_CACHE: Dict[str, Dict[str, Any]] = {}


# Per-host identity fields the public config never carries -- supplied by the
# gitignored overlay instead. Kept as one tuple so the merge, the
# example file and the docs can't drift apart silently.
IDENTITY_FIELDS = ("address", "tailscale", "mac", "ssh_user", "rdp", "actions_runner")

# Everything the overlay may set: identity plus the operator's dormant flag.
# `dormant: false` is a real value (it overrides a committed `true`),
# which is why the merge below tests `is not None`, never truthiness.
OVERLAY_FIELDS = IDENTITY_FIELDS + ("dormant",)


def primary_checkout() -> Optional[Path]:
    """The primary checkout's root when the config in use belongs to a linked
    git worktree, else ``None``.

    Read from git's own marker files rather than by spawning git: a linked
    worktree's ``.git`` is a file naming its git dir, whose ``commondir`` leads
    back to the primary's ``.git``. A submodule has no ``commondir``.
    """
    if CONFIG_PATH.parent.name != "config":
        return None
    root = CONFIG_PATH.parent.parent
    marker = root / ".git"
    if not marker.is_file():
        return None
    try:
        key, _, value = marker.read_text(encoding="utf-8").strip().partition(":")
        if key != "gitdir":
            return None
        gitdir = root / value.strip()
        back = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        common = (gitdir / back).resolve()
    except OSError:
        return None
    return common.parent if common.name == ".git" else None


def local_machines_path() -> Path:
    """This checkout's own overlay, the only one ever written -- always a
    sibling of the config actually in use, never a fixed constant. Tests that
    repoint ``CONFIG_PATH`` at a temp file therefore get *that* directory's
    overlay (usually none), never this machine's real one."""
    return CONFIG_PATH.parent / "machines.local.yaml"


def machines_path() -> Path:
    """The gitignored identity overlay to read: this checkout's own, else, in a
    linked worktree, the primary checkout's."""
    local = local_machines_path()
    if local.exists():
        return local
    primary = primary_checkout()
    if primary is not None:
        borrowed = primary / "config" / local.name
        if borrowed.exists():
            return borrowed
    return local


def _merge_identity(data: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``machines.local.yaml``'s per-host identity (and ``dormant``)
    onto the ``hosts:`` rows. Absent overlay, unreadable overlay, or a host it says nothing about
    all mean the same thing: those fields stay unset and the peer features
    that need them stay inert. Never raises -- a broken overlay must not stop
    the hub booting."""
    path = machines_path()
    if not path.exists():
        if len(data.get("hosts") or {}) > 1:
            logger.warning(
                "⚠️ %s is missing: no peer has an address, so peers are skipped "
                "and anything measured here covers this machine only",
                path,
            )
        return data
    if path != local_machines_path():
        logger.info("ℹ️ linked worktree: reading machine identity from %s", path)
    try:
        overlay = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        # Visible, not silent: a dead overlay is why peer dialling would
        # suddenly go quiet, and a silent None is exactly what makes that
        # class of failure take weeks to find.
        logger.warning("ignoring unreadable %s: %s", path.name, exc)
        return data

    rows = overlay.get("hosts") or {}
    if not isinstance(rows, dict):
        logger.warning("ignoring %s: 'hosts:' is not a mapping", path.name)
        return data

    hosts = data.get("hosts") or {}
    for host_id, ident in rows.items():
        if not isinstance(ident, dict) or host_id not in hosts:
            continue
        for field in OVERLAY_FIELDS:
            if ident.get(field) is not None:
                hosts[host_id][field] = ident[field]
    return data


def _load_config() -> Dict[str, Any]:
    key = str(CONFIG_PATH)
    cached = _CONFIG_CACHE.get(key)
    if cached is not None:
        return cached
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"config file missing: {CONFIG_PATH}")
    data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    data = _merge_identity(data)
    _CONFIG_CACHE[key] = data
    return data


def _row_to_profile(host_id: str, row: Dict[str, Any], *, source: str) -> HostProfile:
    return HostProfile(
        id=host_id,
        platform=str(row.get("platform", "")),
        enabled=list(row.get("enabled", []) or []),
        hostname=row.get("hostname"),
        default=bool(row.get("default", False)),
        source=source,
        address=row.get("address"),
        ssh_user=row.get("ssh_user"),
        display_name=row.get("display_name"),
        role=row.get("role"),
        icon=row.get("icon"),
        dormant=bool(row.get("dormant", False)),
        tailscale=row.get("tailscale"),
        rdp=row.get("rdp"),
        mac=row.get("mac"),
        actions_runner=row.get("actions_runner"),
        vram_mb=int(row["vram_mb"]) if row.get("vram_mb") is not None else None,
        ram_mb=int(row["ram_mb"]) if row.get("ram_mb") is not None else None,
    )


# Keyed by path like ``_CONFIG_CACHE``: a running process keeps the row it
# started with, and the next restart picks up an edited ``.env``.
_ENV_FILE_CACHE: Dict[str, Optional[str]] = {}


def _env_file_override() -> Optional[str]:
    """The override as ``.env`` sets it, or ``None``.

    Read here because only the hub process loads ``.env`` into its environment,
    and the installer, tray and ``run_backend`` must pick the same row. Only
    this key is read; nothing else from the file enters the process.
    """
    key = str(ENV_PATH)
    if key not in _ENV_FILE_CACHE:
        value: Optional[str] = None
        if ENV_PATH.exists():
            try:
                from dotenv import dotenv_values

                value = dotenv_values(ENV_PATH).get(ENV_OVERRIDE)
            except ImportError:
                logger.warning(
                    "python-dotenv is not installed: %s in .env is ignored", ENV_OVERRIDE
                )
        _ENV_FILE_CACHE[key] = value
    return _ENV_FILE_CACHE[key]


def resolve() -> HostProfile:
    """Pick the host profile for this machine.

    Precedence:
      1. `LOCAL_LLM_HUB_HOST` selects an exact id: the env var when it is set,
         else the value in `.env`.
      2. Any host row whose `hostname` equals `socket.gethostname()`.
      3. Any host row matching `sys.platform` with `default: true`.
      4. Any host row matching `sys.platform`.
    """
    cfg = _load_config()
    hosts: Dict[str, Any] = cfg.get("hosts") or {}
    if not hosts:
        raise RuntimeError(f"no 'hosts' defined in {CONFIG_PATH}")

    from_env = ENV_OVERRIDE in os.environ
    override = os.environ[ENV_OVERRIDE] if from_env else _env_file_override()
    if override:
        if override not in hosts:
            # A value read from .env is not echoed: that file holds secrets.
            named = (
                f"{ENV_OVERRIDE}={override!r}" if from_env else f"{ENV_OVERRIDE} in .env"
            )
            raise RuntimeError(
                f"{named} names no row in config hosts: {sorted(hosts.keys())}"
            )
        source = f"{'env' if from_env else '.env'} {ENV_OVERRIDE}"
        return _row_to_profile(override, hosts[override], source=source)

    this_host = socket.gethostname().lower()
    this_platform = sys.platform

    for host_id, row in hosts.items():
        hn = row.get("hostname")
        if hn and str(hn).lower() == this_host:
            return _row_to_profile(host_id, row, source=f"hostname match {this_host}")

    for host_id, row in hosts.items():
        if row.get("platform") == this_platform and row.get("default"):
            return _row_to_profile(host_id, row, source=f"default for {this_platform}")

    for host_id, row in hosts.items():
        if row.get("platform") == this_platform:
            return _row_to_profile(host_id, row, source=f"first match for {this_platform}")

    raise RuntimeError(
        f"no host row matched platform={this_platform} "
        f"hostname={this_host} (available: {sorted(hosts.keys())})"
    )


def get_host(host_id: str) -> Optional[HostProfile]:
    """Look up any declared host row by id — including hosts other than the
    one this process is running on. Used to resolve a remote model's owning
    host's ``address`` (see src/fleet/remote_proxy.py); ``resolve()`` above only
    ever returns the *active* host's profile, not an arbitrary one.
    """
    cfg = _load_config()
    hosts: Dict[str, Any] = cfg.get("hosts") or {}
    row = hosts.get(host_id)
    if row is None:
        return None
    return _row_to_profile(host_id, row, source=f"lookup {host_id!r}")


def all_hosts() -> List[HostProfile]:
    """Every declared host row as a profile, in config order — the machine
    console's inventory. Unlike ``resolve()`` (the active host) or
    ``get_host()`` (one by id), this returns the whole fleet, including
    managed-only machines that serve no models (OpenClaw, gaming).
    """
    cfg = _load_config()
    hosts: Dict[str, Any] = cfg.get("hosts") or {}
    return [
        _row_to_profile(host_id, row, source="all_hosts")
        for host_id, row in hosts.items()
    ]


def hub_port() -> int:
    cfg = _load_config()
    return int((cfg.get("hub") or {}).get("port", 8000))


def hub_bind_host() -> str:
    """The hub's bind address: ``hub.bind_host`` in ``config/models.yaml``,
    loopback when the key is absent so a config without one never opens the
    hub to the LAN by accident."""
    cfg = _load_config()
    return str((cfg.get("hub") or {}).get("bind_host", "127.0.0.1"))
