"""Port/PID utilities for the hub's own listening port, plus the tri-state
ownership vocabulary shared with per-model backend tracking.

**Ownership model.** A single hub process binds :8000; whoever spawned it
owns it. Callers that want to know who currently holds a port — the admin
SPA's hub/models routers, ``backend_process.py`` for per-model ports —
report their own ``running`` flag (they track their own process handle;
this module doesn't) and classify into:

* ``OWNERSHIP_OURS`` — the caller reports it holds the process itself.
* ``OWNERSHIP_EXTERNAL`` — port is held by someone else's process. We
  can talk to it through the network and force-kill it via
  :func:`kill_pid`, but we have no log tail (Windows can't attach to
  another process's stdout post-hoc).
* ``OWNERSHIP_NONE`` — nothing on the port.

This module does not spawn or own the hub process itself — the tray
drives the hub through its own ``HubProcess`` (``tray/tray.py``) and the
admin restart goes through ``src/process/hub_process_control.py``'s
``_respawn_watchdog``. What's left here is the cross-platform PID/port
lookup (``find_port_pids``, ``snapshot_listening_pids``, ``kill_pid``,
:func:`resolve_external_pid`) and the ownership constants, both still used
by ``backend_process.py`` and the admin routers.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import socket
import subprocess
import sys
from typing import Optional

from ..host_profile import hub_bind_host, hub_port
from ..http_client import get_sync_client
from ..no_window import NO_WINDOW

logger = logging.getLogger(__name__)

# Uvicorn binds on all interfaces so other machines on the LAN can reach
# the server. Health checks + the canonical "self" URL still use loopback.
BIND_HOST = hub_bind_host()
LOCAL_HOST = "127.0.0.1"
PORT = hub_port()
BASE_URL = f"http://{LOCAL_HOST}:{PORT}"

OWNERSHIP_OURS = "ours"
OWNERSHIP_EXTERNAL = "external"
OWNERSHIP_NONE = "none"

# On Windows, give the child its own process group and a hidden console of
# its own, so a console event aimed at the launcher never reaches it and
# silent parents (pythonw, e.g. the tray) don't spawn a stray cmd window.
WIN_NEW_GROUP = (
    subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW if sys.platform == "win32" else 0
)


def lan_ip() -> Optional[str]:
    """Best-effort LAN IP of this machine.

    Uses the UDP-connect trick: no packet is actually sent, but the OS
    routing table picks the outbound interface, which is the address
    other machines on the LAN should use to reach us. Returns None if
    no route is available (fully offline).
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()




def is_reachable(timeout: float = 1.5) -> bool:
    try:
        # hub-client-id-exempt: a hub liveness probe
        r = get_sync_client().get(f"{BASE_URL}/health", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def snapshot_listening_pids() -> dict[int, list[int]] | None:
    """One-shot map of every listening TCP port → PID list.

    The legacy :func:`find_port_pids` shells out per-port. The admin
    webapp's Models tab queries ownership + pid for every backend on
    every poll — O(N) ``netstat`` invocations at ~1 s each adds up
    fast. This consolidates the lookup into a single in-process call
    via :func:`psutil.net_connections` (~2 ms for ~70 sockets), with
    netstat / lsof kept as the fallback if psutil refuses (Windows
    sometimes denies access without admin for system-wide queries).

    Returns ``None`` — not ``{}`` — when every lookup path failed: an empty
    dict must mean "confirmed nothing listening", never "couldn't tell".
    Callers must treat ``None`` as "unknown", not "down". A fallback command
    that exits non-zero failed only if it printed no rows: a partial scan
    keeps its rows.
    """
    try:
        import psutil

        result: dict[int, set[int]] = {}
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status != psutil.CONN_LISTEN:
                continue
            if conn.laddr is None or not conn.pid:
                continue
            result.setdefault(conn.laddr.port, set()).add(conn.pid)
        if result:
            return {p: sorted(pids) for p, pids in result.items()}
    except ImportError:
        logger.debug("snapshot_listening_pids: psutil not installed — falling back")
    except (psutil.AccessDenied, RuntimeError) as exc:
        logger.warning("snapshot_listening_pids: psutil refused (%s) — falling back", exc)
    except Exception as exc:  # noqa: BLE001 — never let observability poison the hub
        logger.warning("snapshot_listening_pids: psutil lookup failed (%s) — falling back", exc)

    # Fallback: shell out. ~1 s on Windows; only triggered if psutil
    # refused (admin denial on a locked-down box) or hit an OS error.
    return _command_listening_pids()


def _netstat_rows(output: str) -> dict[int, set[int]]:
    """Port → PIDs of the ``LISTENING`` rows of ``netstat -ano``."""
    rows: dict[int, set[int]] = {}
    line_re = re.compile(r"\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)")
    for line in output.splitlines():
        m = line_re.match(line)
        if m:
            rows.setdefault(int(m.group(1)), set()).add(int(m.group(2)))
    return rows


def _lsof_rows(output: str) -> dict[int, set[int]]:
    """Port → PIDs of ``lsof -FpPn`` field output."""
    rows: dict[int, set[int]] = {}
    pid: int | None = None
    for line in output.splitlines():
        if line.startswith("p"):
            try:
                pid = int(line[1:])
            except ValueError:
                pid = None
        elif line.startswith("n") and pid is not None:
            tail = line[1:]
            if ":" in tail:
                try:
                    port = int(tail.rsplit(":", 1)[-1])
                except ValueError:
                    continue
                rows.setdefault(port, set()).add(pid)
    return rows


def _command_listening_pids() -> dict[int, list[int]] | None:
    """The ``netstat`` / ``lsof`` half of :func:`snapshot_listening_pids`, same contract."""
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True, encoding="oem", errors="replace", timeout=5,
                creationflags=NO_WINDOW,
            )
            rows = _netstat_rows(proc.stdout)
            failed = proc.returncode != 0
        else:
            proc = subprocess.run(
                ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-FpPn"],
                capture_output=True, text=True, timeout=5,
            )
            rows = _lsof_rows(proc.stdout)
            # lsof also exits 1 when nothing matches, and then says nothing on stderr.
            failed = proc.returncode != 0 and not (proc.returncode == 1 and not proc.stderr.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning(
            "snapshot_listening_pids: netstat/lsof fallback failed (%s) — "
            "listening ports could not be determined", exc,
        )
        return None
    if failed and not rows:
        logger.warning(
            "snapshot_listening_pids: netstat/lsof exited %s with no rows (%s) — "
            "listening ports could not be determined",
            proc.returncode, (proc.stderr or "").strip()[:200] or "no stderr",
        )
        return None
    return {p: sorted(pids) for p, pids in rows.items()}


def find_port_pids(port: int) -> list[int]:
    """Return PIDs of processes listening on `port`, if any.

    A thin lookup over :func:`snapshot_listening_pids` (psutil fast path,
    ``netstat`` / ``lsof`` fallback), so there is one listener parser in this
    module. Returns [] both when nothing is listening and when the snapshot
    itself is unknown (``None``) — this call site only ever uses the result
    to pick a PID to act on, so "nothing to act on" is the right fallback
    either way; the ambiguity is already logged inside the snapshot call.
    """
    listening = snapshot_listening_pids()
    return listening.get(port, []) if listening is not None else []


def resolve_external_pid(running: bool, port: int) -> Optional[int]:
    """The external-PID half of the ownership check (see module docstring).

    ``running=True`` means the caller already holds the port itself, so
    there is nothing external to report. This module has no process
    handle of its own for the hub's port, so its own callers always pass
    ``running=False`` (see :func:`external_pid`).
    """
    if running:
        return None
    pids = find_port_pids(port)
    return pids[0] if pids else None


def external_pid() -> Optional[int]:
    """PID currently holding the hub's own port, if any.

    This module doesn't spawn or track the hub process itself (see the
    module docstring), so this is always a lookup of *someone else's*
    process — equivalent to ``resolve_external_pid(False, PORT)``. Used by
    ``run_backend.py``'s manual/verification hub launcher to report who
    already owns :8000 when adopting instead of spawning."""
    return resolve_external_pid(False, PORT)


def kill_pid(target_pid: int) -> tuple[bool, str]:
    """Force-kill a PID. Uses taskkill on Windows, SIGKILL elsewhere."""
    try:
        if sys.platform == "win32":
            r = subprocess.run(
                ["taskkill", "/F", "/PID", str(target_pid)],
                capture_output=True, encoding="oem", errors="replace", timeout=5,
                creationflags=NO_WINDOW,
            )
            if r.returncode == 0:
                return True, f"killed pid {target_pid}"
            return False, (r.stderr or r.stdout or "taskkill failed").strip()
        else:
            os.kill(target_pid, signal.SIGKILL)
            return True, f"killed pid {target_pid}"
    except ProcessLookupError:
        return True, f"pid {target_pid} already gone"
    except Exception as e:
        return False, f"error killing {target_pid}: {e}"


