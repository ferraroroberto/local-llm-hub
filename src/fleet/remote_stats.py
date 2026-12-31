"""Remote machine liveness + stats + hub-peer probing.

Answers the questions the Machines console cares about, all **independent of whether the hub runs on the peer** except
where noted:

  * :func:`is_reachable` — *is the machine powered on?* A plain TCP connect to
    a liveness port (SSH / RDP), so a box that is up but not running the hub
    (OpenClaw) still reads as online.
  * :func:`collect` — the *same* CPU / RAM / GPU / disk / uptime snapshot the
    local host shows, gathered over the hub user's **own** passwordless SSH
    (``ssh <user>@<addr> "<read-only one-liner>"``) — deliberately NOT the
    forced-command key (that key only runs the bootstrap/sync dispatcher).
    This same general-SSH channel also carries the destructive reboot/shutdown
    power actions (``remote_bootstrap``); the forced-command key is
    solely the hub-lifecycle (bootstrap/sync) path.
  * :func:`remote_models` / :func:`peer_health` — the cross-host peer-probe
    pair (what does the peer report, is its hub reachable), here because
    this module already owns ``dial_address``, the address resolver every
    peer-connect path — including these — dials through.

Per-OS commands emit ``key value`` lines that :func:`_parse` folds into the
same shape as ``machine_console.self_snapshot``'s stats, so a peer card and
the local card render through identical code. No request waits for the SSH
round-trip (over 1 s): each peer's stats are a ``ReadSnapshot``, answered with
the last reading and its age, refreshed behind the reply and filled at startup.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import socket
import threading
import time
from typing import Any, Dict, List, Optional

from src.concurrency.pools import FAN_OUT, run_on
from src.fleet.ssh_exec import run_ssh
from src.host_profile import HostProfile, all_hosts, hub_port, resolve
from src.http_client import get_async_client
from src.snapshots.read_snapshot import Reading, ReadSnapshot

logger = logging.getLogger(__name__)

_TCP_TIMEOUT_S = 2.0
_SSH_CONNECT_TIMEOUT_S = 6
_STATS_MAX_AGE_S = 30.0       # a read past this starts a refresh behind the reply
_STATS_STALE_AFTER_S = 60.0   # past two refresh windows the views show the reading's age
_STATS_RETRY_S = 15.0         # least gap before a read retries a failed refresh
_LIVENESS_PORTS = (22, 3389)  # SSH, then RDP
_WARMUP_RETRY_DELAY_S = 0.5   # pause before the one liveness warm-up retry
# Under MACHINES_POLL_MS (10 s, app_web/static/shared/state.js) so a poll tick always
# sees a fresh-enough probe, while collapsing the Machines tab and the
# fleet-placement grid's otherwise-independent full liveness fans for the
# same host on the same page load.
_LIVENESS_CACHE_TTL_S = 5.0
# Last-known-good *dial address* TTL — long enough that the peer-connect
# paths (model proxy, SSH ops) don't re-pay a probe per call, short enough that
# recovery back to the LAN path (or over to the tailnet name) lands within half
# a minute of the network changing underneath us.
_DIAL_TTL_S = 30.0
# /admin/api/models on the remote peer health-probes every local model it
# owns before responding (observed 2-5.5s under normal load), so this needs
# real headroom above that, not just network RTT — this only guards the
# admin Models-tab merge poll and the peer-health probes below, not any
# request hot path.
REMOTE_HUB_PROBE_TIMEOUT_S = 8.0


# host_id -> the held SSH stats, and the profile its next refresh dials (the
# latest one a caller passed, so an edited address or user takes effect).
_stats_snapshots: Dict[str, ReadSnapshot[Dict[str, Any]]] = {}
_stats_hosts: Dict[str, HostProfile] = {}
_prewarm_enabled = True

# host_id -> (expiry_monotonic, located_address_or_None) — shared by
# is_reachable()/located_address() below. It remembers WHICH
# candidate address answered (LAN, or the tailscale name), not just a bool,
# so the Machines card can badge a peer as reached "via tailnet".
_liveness_cache: Dict[str, tuple[float, Optional[str]]] = {}

# host_id -> (expiry_monotonic, answering) for dormant hosts, plus the
# ids with a background probe in flight. Kept apart from ``_liveness_cache`` so
# the dormant hint's long TTL never stretches a live peer's Online/Offline dot.
_DORMANT_TTL_S = 60.0
_dormant_cache: Dict[str, tuple[float, bool]] = {}
_dormant_inflight: set = set()

# host_id -> (expiry_monotonic, address) — the last-known-good address the
# peer-connect paths should dial. Deliberately a separate cache from
# ``_liveness_cache`` so the two never fight: liveness may expire and
# re-probe on every poll tick while the dial route stays pinned to its
# last-known-good for the longer ``_DIAL_TTL_S``.
_dial_cache: Dict[str, tuple[float, str]] = {}

# host_id -> address currently in use — transition logging only, so the
# LAN→tailnet failover (and the recovery back) is logged once per flip rather
# than once per probe.
_active_route: Dict[str, str] = {}

# host_id -> whether the most recent successful locate() only answered on its
# warm-up retry (the first liveness pass missed cleanly) — a proxy for a
# flaky link, surfaced on the peer card. Updated every time locate()
# actually runs (i.e. on every liveness-cache miss), so it is at least as
# fresh as the Online/Offline dot itself. Never cleared on a failed locate —
# the last successful reading stands until the next one replaces it.
_last_needed_retry: Dict[str, bool] = {}

# Read-only one-liners, validated live against the real peers. Each emits
# `key value` lines; unavailable metrics (e.g. no nvidia-smi) are simply
# omitted and degrade to a missing gauge rather than an error.
_LINUX_STATS_CMD = (
    "echo \"uptime $(awk '{print int($1)}' /proc/uptime)\"\n"
    "echo \"cpu $(vmstat 1 2 | tail -1 | awk '{print 100-$15}')\"\n"
    "free -m | awk '/Mem:/{printf \"mem_total_mb %d\\nmem_used_mb %d\\n\",$2,$3}'\n"
    "df -k / | awk 'NR==2{printf \"disk_total_kb %d\\ndisk_used_kb %d\\n\",$2,$3}'\n"
    # Guarded with `if … then … fi`, not `A && B`: a missing nvidia-smi must
    # leave the script's exit code 0 so `_run_ssh` keeps the (valid) CPU/mem/disk
    # output. With `&&`, an absent nvidia-smi makes the *whole* command exit
    # non-zero and `_run_ssh` discards everything — a Linux peer with no GPU
    # driver (e.g. a fresh Ubuntu box) then shows a wholly blank card.
    "if command -v nvidia-smi >/dev/null 2>&1; then nvidia-smi "
    "--query-gpu=name,memory.used,memory.total,utilization.gpu "
    "--format=csv,noheader,nounits | head -1 | awk -F', *' "
    "'{printf \"gpu_name %s\\ngpu_used_mb %s\\ngpu_total_mb %s\\ngpu_util %s\\n\",$1,$2,$3,$4}'; fi\n"
    # Connection type / MAC / AP+signal. The "active" interface is
    # whichever one owns the outbound default route — a machine that's
    # simultaneously wired *and* has a Wi-Fi fallback up (mac-mini's `en1`,
    # gaming's parked dongle) reports the link the box is actually using
    # right now, not every NIC it happens to have. `ip route get` only
    # consults the routing table (no packet sent), so this is safe to run
    # even against an address that never answers.
    #
    # `/sys/class/net/<iface>/wireless` existing is the standard, tool-free
    # way to tell wired from wireless on Linux — no `iw`/`nmcli` dependency
    # for that part. Wrapped so a missing `iw` (or no wireless dir) still
    # exits 0, same "optional probe never poisons the exit code" contract as
    # the GPU block above.
    "NET_IFACE=$(ip -o route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) "
    "if($i==\"dev\"){print $(i+1); exit}}')\n"
    "if [ -n \"$NET_IFACE\" ]; then\n"
    "  echo \"net_iface $NET_IFACE\"\n"
    "  NET_MAC=$(cat /sys/class/net/$NET_IFACE/address 2>/dev/null)\n"
    "  [ -n \"$NET_MAC\" ] && echo \"net_mac $NET_MAC\"\n"
    "  if [ -d \"/sys/class/net/$NET_IFACE/wireless\" ]; then\n"
    "    echo \"net_wireless 1\"\n"
    "    if command -v iw >/dev/null 2>&1; then\n"
    "      iw dev \"$NET_IFACE\" link 2>/dev/null | awk -F': ' "
    "'/^\\tSSID:/{print \"net_ssid \"$2} /^\\tsignal:/{split($2,a,\" \");"
    "print \"net_signal_dbm \"a[1]}'\n"
    "    fi\n"
    "  else\n"
    "    echo \"net_wireless 0\"\n"
    "  fi\n"
    "fi"
)

_DARWIN_STATS_CMD = (
    "echo \"uptime $(( $(date +%s) - $(sysctl -n kern.boottime | awk -F'[ ,]+' '{print $4}') ))\"\n"
    "echo \"cpu $(top -l 2 -n 0 | grep 'CPU usage' | tail -1 | awk '{print 100-$(NF-1)}')\"\n"
    "echo \"mem_total_mb $(( $(sysctl -n hw.memsize)/1048576 ))\"\n"
    "vm_stat | awk '/page size of/{ps=$8} /Pages active/{a=$3} /Pages wired down/{w=$4} "
    "/Pages occupied by compressor/{c=$5} "
    "END{gsub(/\\./,\"\",a);gsub(/\\./,\"\",w);gsub(/\\./,\"\",c); "
    "printf \"mem_used_mb %d\\n\",(a+w+c)*ps/1048576}'\n"
    "df -k / | awk 'NR==2{printf \"disk_total_kb %d\\ndisk_used_kb %d\\n\",$2,$3}'\n"
    # Connection type / MAC / AP+signal, same "active interface owns
    # the default route" contract as the Linux block above — `route get
    # default` never sends a packet, just reads the routing table. The
    # Hardware Port lookup (`networksetup -listallhardwareports`) is how
    # macOS itself labels an interface as Wi-Fi vs Ethernet/Thunderbolt;
    # matching against it avoids hardcoding "en1 == Wi-Fi" (that mapping
    # isn't guaranteed stable across Macs/OS updates).
    #
    # `sudo -n wdutil info` reads live SSID/RSSI — every peer already carries
    # a passwordless-sudo drop-in for the existing reboot/shutdown/systemctl
    # paths (docs/operations/machines.md), so this rides the same channel rather than
    # adding a new prerequisite. `-n` fails fast (no output, no hang) if the
    # drop-in is ever missing, degrading to "Wi-Fi" with no SSID/signal.
    "NET_IFACE=$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')\n"
    "if [ -n \"$NET_IFACE\" ]; then\n"
    "  echo \"net_iface $NET_IFACE\"\n"
    "  NET_MAC=$(ifconfig \"$NET_IFACE\" 2>/dev/null | awk '/ether/{print $2; exit}')\n"
    "  [ -n \"$NET_MAC\" ] && echo \"net_mac $NET_MAC\"\n"
    "  NET_HWPORT=$(networksetup -listallhardwareports 2>/dev/null | "
    "awk -v d=\"$NET_IFACE\" '/^Hardware Port:/{p=$0} $0 ~ \"Device: \"d\"$\" "
    "{print p; exit}')\n"
    "  if echo \"$NET_HWPORT\" | grep -qi 'Wi-Fi'; then\n"
    "    echo \"net_wireless 1\"\n"
    "    sudo -n wdutil info 2>/dev/null | awk -F': *' "
    "'/^ *SSID/{print \"net_ssid \"$2} /^ *RSSI/{split($2,a,\" \");"
    "print \"net_signal_dbm \"a[1]}'\n"
    "  else\n"
    "    echo \"net_wireless 0\"\n"
    "  fi\n"
    "fi"
)


def _stats_command(platform: str) -> Optional[str]:
    if platform == "linux":
        return _LINUX_STATS_CMD
    if platform == "darwin":
        return _DARWIN_STATS_CMD
    return None


def _probe_port(address: str, port: int) -> bool:
    try:
        with socket.create_connection((address, port), timeout=_TCP_TIMEOUT_S):
            return True
    except OSError:
        return False


def _probe_liveness_ports(address: str) -> bool:
    """One pass over the liveness ports, probed **concurrently**; True as soon
    as any accepts. Probing in parallel bounds one pass at the slowest single
    port (~2 s) instead of the sum of every port's timeout
    (``len(_LIVENESS_PORTS) * _TCP_TIMEOUT_S`` = 4 s/pass), so the two-pass
    warm-up costs ~4.5 s instead of ~8.5 s for a peer that's genuinely off."""
    # Not a ``with`` block: its exit joins every worker, so an up box with one
    # port filtered still waited out that port's timeout after another had
    # already answered. ``wait=False`` lets the straggler finish alone.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(_LIVENESS_PORTS))
    try:
        futures = [pool.submit(_probe_port, address, port) for port in _LIVENESS_PORTS]
        return any(f.result() for f in concurrent.futures.as_completed(futures))
    finally:
        pool.shutdown(wait=False)


def _candidates(host: HostProfile) -> List[str]:
    """Ordered addresses to try for ``host``: the wired LAN ``address:``
    first (no WireGuard hop while the wire is healthy — an explicit
    non-goal of the fallback), then the ``tailscale:`` MagicDNS name, which is
    NIC-independent and survives a wired→Wi-Fi failover onto a DHCP pool
    address."""
    out: List[str] = []
    if host.address:
        out.append(host.address)
    if host.tailscale and host.tailscale != host.address:
        out.append(host.tailscale)
    return out


def _record_route(host: HostProfile, winner: str) -> None:
    """Log the LAN→tailnet failover — and the recovery back — at info level,
    once per transition. A silent wired failure must be visible in the
    logs, not masked by the fallback working."""
    prev = _active_route.get(host.id)
    if winner == prev:
        return
    _active_route[host.id] = winner
    if host.tailscale and winner == host.tailscale and winner != host.address:
        logger.info(
            "🛰️ peer %s: LAN address %s unreachable — falling back to tailnet %s",
            host.id, host.address, host.tailscale,
        )
    elif prev is not None and prev == host.tailscale:
        logger.info(
            "🔌 peer %s: LAN address %s answers again — dropping tailnet fallback %s",
            host.id, winner, host.tailscale,
        )


def _locate_once(host: HostProfile) -> Optional[str]:
    """One pass over the candidate addresses, LAN first — the first address
    with an accepting liveness port wins; ``None`` when none answers."""
    for addr in _candidates(host):
        if _probe_liveness_ports(addr):
            return addr
    return None


def locate(host: HostProfile) -> Optional[str]:
    """TCP-connect liveness probe — *is the machine on, and at which address?*
    Independent of SSH auth or the hub: returns the first candidate address
    (LAN, then the tailscale name) with an accepting liveness port, or
    ``None`` when the box is genuinely unreachable everywhere.

    A peer whose NIC has idled into power-save (C-state / Wake-on-LAN sleep)
    routinely drops the *first* SYN and answers the next — so a single warm-up
    retry (the first attempt has already begun waking the NIC) keeps a live box
    from flickering to "down" between polls (gaming did exactly this on
    the first probe after idle). A genuinely-off box still returns None, just
    after two passes; probes run concurrently per host, so the extra latency
    never blocks the rest of the fleet."""
    if not _candidates(host):
        return None
    addr = _locate_once(host)
    needed_retry = False
    if addr is None:
        time.sleep(_WARMUP_RETRY_DELAY_S)
        addr = _locate_once(host)
        needed_retry = addr is not None
    if addr is not None:
        _record_route(host, addr)
        _last_needed_retry[host.id] = needed_retry
    return addr


def connection_flaky(host: HostProfile) -> Optional[bool]:
    """True when the most recent successful liveness probe for ``host`` only
    answered on the warm-up retry (the first pass missed cleanly) — a
    simple proxy for a flaky link, surfaced as a card badge. ``None``
    when the peer has never been successfully located in this process's
    lifetime (fresh start, or genuinely down since boot)."""
    return _last_needed_retry.get(host.id)


async def located_address(host: HostProfile) -> Optional[str]:
    """Cached :func:`locate`, keyed by host id — the address the peer is
    currently reachable at (its LAN ``address:``, or its ``tailscale:`` name
    when only the tailnet answers), ``None`` when it's down.

    The Machines tab (``machine_console``) and the fleet-placement grid
    (``app_web/routers/fleet/fleet_placement.py``) both probe the same hosts on the
    same page load and again on every poll tick — each paying an independent
    full TCP liveness fan without this cache. A short TTL (under the 10 s
    Machines poll) collapses that duplication while staying fresh enough that
    neither surface visibly lags a real state change. The Machines card
    compares the winner against ``host.tailscale`` to badge "via tailnet"."""
    now = time.monotonic()
    cached = _liveness_cache.get(host.id)
    if cached is not None and cached[0] > now:
        return cached[1]
    result = await run_on(FAN_OUT, locate, host)
    _liveness_cache[host.id] = (now + _LIVENESS_CACHE_TTL_S, result)
    return result


async def is_reachable(host: HostProfile) -> bool:
    """Cached liveness, keyed by host id — see :func:`located_address`,
    which this simply booleanizes."""
    return await located_address(host) is not None


def _refresh_dormant(host: HostProfile) -> None:
    """Probe a dormant host now (blocking, one pass) and cache the answer."""
    answering = _locate_once(host) is not None
    _dormant_cache[host.id] = (time.monotonic() + _DORMANT_TTL_S, answering)


def _kick_dormant_refresh(host: HostProfile) -> None:
    """Run :func:`_refresh_dormant` on a daemon thread, at most one per host at
    a time — the same fire-and-forget shape as :func:`_kick_refresh`."""
    with _refresh_lock:
        if host.id in _dormant_inflight:
            return
        _dormant_inflight.add(host.id)

    def _worker() -> None:
        try:
            _refresh_dormant(host)
        except Exception:  # noqa: BLE001 — a failed probe leaves the last answer standing
            logger.debug("dormant answering probe for %s failed", host.id, exc_info=True)
        finally:
            with _refresh_lock:
                _dormant_inflight.discard(host.id)

    threading.Thread(target=_worker, daemon=True, name=f"dormant-probe-{host.id}").start()


async def is_answering_cached(host: HostProfile) -> bool:
    """Is a dormant (intentionally off) host answering again? Never waits for a
    probe.

    A box that really is off exhausts every candidate address on both
    :func:`locate` passes (~8.5 s live), and :func:`is_reachable`'s 5 s cache is
    shorter than the 10 s Machines poll, so awaiting it held every
    ``/admin/api/machines/status`` response for that long. The answer is only a
    "switch dormant off?" hint, so it is served from a ``_DORMANT_TTL_S`` cache
    (stale included) and refreshed on a background thread with one liveness
    pass. Before the first probe finishes it reads ``False``; a box that came
    back shows within a poll or two of the probe landing."""
    cached = _dormant_cache.get(host.id)
    if cached is None or cached[0] <= time.monotonic():
        _kick_dormant_refresh(host)
    return cached[1] if cached is not None else False


# Host ids with a background dial-route refresh currently in flight —
# dedup guard so a burst of cache-miss dials spawns one probe thread, not one
# per call.
_refresh_inflight: set = set()
_refresh_lock = threading.Lock()


def _refresh_route(host: HostProfile) -> str:
    """Probe the candidate addresses now (blocking, one pass) and pin the
    winner — or the LAN primary when everything is dead, so callers fail with
    exactly the same connect errors as before the fallback existed — as the
    dial route for ``_DIAL_TTL_S``."""
    winner = _locate_once(host)
    if winner is not None:
        _record_route(host, winner)
    addr = winner or _candidates(host)[0]
    _dial_cache[host.id] = (time.monotonic() + _DIAL_TTL_S, addr)
    return addr


def _kick_refresh(host: HostProfile) -> None:
    """Run :func:`_refresh_route` on a daemon thread, at most one per host at
    a time. Fire-and-forget by design: the caller has already been handed the
    stale/best-guess route and must not wait on the probe."""
    with _refresh_lock:
        if host.id in _refresh_inflight:
            return
        _refresh_inflight.add(host.id)

    def _worker() -> None:
        try:
            _refresh_route(host)
        except Exception:  # noqa: BLE001 — a failed probe must never kill the thread loudly
            logger.debug("dial-route refresh for %s failed", host.id, exc_info=True)
        finally:
            with _refresh_lock:
                _refresh_inflight.discard(host.id)

    threading.Thread(target=_worker, daemon=True, name=f"dial-refresh-{host.id}").start()


def dial_address(host: HostProfile, *, wait: bool = False) -> Optional[str]:
    """The address the peer-connect paths (model-proxy upstream, SSH ops,
    remote stats) should dial right now: the LAN ``address:`` while it
    answers, the ``tailscale:`` MagicDNS name when the LAN path is dead.

    * A host with no ``tailscale:`` name (or no fallback distinct from its
      address) short-circuits to today's behavior — its single address, zero
      probing.
    * With both configured, the winner of a liveness-port probe is cached as
      last-known-good for ``_DIAL_TTL_S``; a fresh :func:`located_address`
      result is reused rather than re-probing.
    * When *both* paths are dead the LAN primary is pinned — callers then fail
      with the plain connect errors of the LAN address.

    ``wait=False`` (the default) **never blocks**: on a cache miss it returns
    the current best guess (last route, else the LAN primary) immediately and
    refreshes the route on a background thread — this is the only safe mode on
    the event loop, where a probe of a dark address would stall every request
    for seconds (a dead peer's connect probes time out, and that latency
    landed on unrelated requests when this first shipped blocking). The
    trade-off is one possibly-stale dial right after a route change, corrected
    within the probe's own duration. ``wait=True`` probes inline and is for
    code already off the loop (SSH worker threads,
    :func:`dial_address_async`)."""
    cands = _candidates(host)
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    now = time.monotonic()
    cached = _dial_cache.get(host.id)
    if cached is not None and cached[0] > now:
        return cached[1]
    live = _liveness_cache.get(host.id)
    if live is not None and live[0] > now and live[1] is not None:
        _dial_cache[host.id] = (now + _DIAL_TTL_S, live[1])
        return live[1]
    if wait:
        return _refresh_route(host)
    _kick_refresh(host)
    # Expired-but-known route first, then whatever transition tracking last
    # saw, then the LAN primary — the same address a LAN-only dial uses.
    if cached is not None:
        return cached[1]
    return _active_route.get(host.id) or cands[0]


async def dial_address_async(host: HostProfile) -> Optional[str]:
    """:func:`dial_address` with an inline probe, run off the event loop —
    async callers get the *resolved* route (worth the probe's latency) without
    stalling the loop."""
    return await run_on(FAN_OUT, dial_address, host, wait=True)


def _run_ssh(host: HostProfile, command: str) -> Optional[str]:
    """Run a read-only command over the hub user's own SSH (not the
    forced-command key). Returns stdout, or None on any failure. Dials the
    host's currently-live address (LAN, else tailnet)."""
    result = run_ssh(
        f"{host.ssh_user}@{dial_address(host, wait=True)}",
        command,
        timeout=_SSH_CONNECT_TIMEOUT_S + 12,
        connect_timeout=_SSH_CONNECT_TIMEOUT_S,
    )
    if result.error is not None:
        logger.debug("remote stats ssh to %s failed: %s", host.id, result.error)
        return None
    if result.returncode != 0:
        logger.info(
            "remote stats ssh to %s exited %s: %s",
            host.id, result.returncode, result.stderr.strip(),
        )
        return None
    return result.stdout


def _num(kv: Dict[str, str], key: str) -> Optional[float]:
    try:
        return float(kv[key])
    except (KeyError, ValueError):
        return None


def _parse(raw: str) -> Dict[str, Any]:
    """Fold ``key value`` lines into the ``self_snapshot`` stats shape."""
    kv: Dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(" ", 1)
        if len(parts) == 2:
            kv[parts[0]] = parts[1].strip()

    stats: Dict[str, Any] = {"uptime_seconds": _num(kv, "uptime")}

    cpu = _num(kv, "cpu")
    stats["cpu"] = {"percent": cpu} if cpu is not None else None

    mem_total, mem_used = _num(kv, "mem_total_mb"), _num(kv, "mem_used_mb")
    if mem_total and mem_used is not None:
        stats["ram"] = {
            "used_gb": round(mem_used / 1024, 2),
            "total_gb": round(mem_total / 1024, 2),
            "percent": round(mem_used / mem_total * 100, 1),
        }
    else:
        stats["ram"] = None

    disk_total, disk_used = _num(kv, "disk_total_kb"), _num(kv, "disk_used_kb")
    if disk_total and disk_used is not None:
        gib = 1024 * 1024
        stats["disk"] = {
            "used_gb": round(disk_used / gib, 2),
            "total_gb": round(disk_total / gib, 2),
            "percent": round(disk_used / disk_total * 100, 1),
        }
    else:
        stats["disk"] = None

    gpus = []
    gpu_total = _num(kv, "gpu_total_mb")
    if gpu_total:
        gpu_used = _num(kv, "gpu_used_mb")
        gpus.append({
            "name": kv.get("gpu_name"),
            "used_mb": gpu_used,
            "total_mb": gpu_total,
            "vram_percent": round(gpu_used / gpu_total * 100, 1) if gpu_used is not None else None,
            "util_percent": _num(kv, "gpu_util"),
        })
    stats["gpus"] = gpus

    # Connection type / MAC / AP+signal — None when the peer's OS has
    # no probe for this (or the SSH one-liner's network block failed), same
    # graceful-degrade contract as every other field above.
    network: Optional[Dict[str, Any]] = None
    if "net_iface" in kv:
        wireless_raw = kv.get("net_wireless")
        network = {
            "iface": kv.get("net_iface"),
            "mac": kv.get("net_mac"),
            "wireless": (wireless_raw == "1") if wireless_raw is not None else None,
            "ssid": kv.get("net_ssid"),
            "signal_dbm": _num(kv, "net_signal_dbm"),
        }
    stats["network"] = network
    return stats


def _fetch_stats(host_id: str) -> Dict[str, Any]:
    """One SSH read of a peer's stats. Raises when nothing was read, so the
    snapshot keeps the last good reading instead of storing an empty one."""
    host = _stats_hosts[host_id]
    command = _stats_command(host.platform)
    raw = _run_ssh(host, command) if command else None
    if not raw:
        raise RuntimeError(f"no stats from {host_id}")
    return _parse(raw)


def _stats_snapshot(host: HostProfile) -> Optional[ReadSnapshot[Dict[str, Any]]]:
    """``host``'s held stats; None when the platform has no probe or the host
    has no SSH target."""
    if _stats_command(host.platform) is None or not host.can_ssh:
        return None
    _stats_hosts[host.id] = host
    snapshot = _stats_snapshots.get(host.id)
    if snapshot is None:
        host_id = host.id
        snapshot = _stats_snapshots[host_id] = ReadSnapshot(
            f"machine_stats {host_id}",
            lambda: run_on(FAN_OUT, _fetch_stats, host_id),
            max_age_s=_STATS_MAX_AGE_S,
            stale_after_s=_STATS_STALE_AFTER_S,
            tick_s=_STATS_RETRY_S,
        )
    return snapshot


async def collect(host: HostProfile) -> Optional[Reading[Dict[str, Any]]]:
    """The peer's CPU/RAM/GPU/disk/uptime over general SSH, without waiting for
    SSH: the last reading with its age and state (``unknown`` with no value
    until the peer has answered once). None when there is no probe for it
    (caller still has TCP reachability). Callers must not mutate the value."""
    snapshot = _stats_snapshot(host)
    return None if snapshot is None else await snapshot.read()


async def prewarm_stats() -> None:
    """Read every probed peer once, so the first open after a restart has
    stats. A peer that does not answer stays ``unknown`` for a read to retry."""
    if not _prewarm_enabled:
        return
    active_id = resolve().id
    snapshots = [
        _stats_snapshot(h) for h in all_hosts()
        if h.id != active_id and h.address and not h.dormant
    ]
    await asyncio.gather(*(s.warm() for s in snapshots if s is not None))


def _reset_stats_snapshots_for_tests() -> None:
    """Drop every held reading and keep the startup fill off."""
    global _prewarm_enabled
    _stats_snapshots.clear()
    _stats_hosts.clear()
    _prewarm_enabled = False


# ------------------------------------------------------------- peer probes
# Cross-host: does the peer run its own hub, is it reachable, and what does
# it report — moved from services.py.


async def remote_models(
    owner: HostProfile, timeout_s: float = REMOTE_HUB_PROBE_TIMEOUT_S
) -> Optional[List[Dict[str, Any]]]:
    """GET ``{owner's hub}/admin/api/models`` — used to merge a remote
    host's own model rows into this hub's Models tab.

    Returns ``None`` (not ``[]``) on any failure — lets the caller tell
    "peer unreachable" apart from "peer reachable, reports zero models"
    and fall back to a locally-synthesized offline row instead of
    silently dropping the model from the list.
    """
    # Local import: remote_proxy imports this module, so a module-level
    # import here would be circular.
    from src.fleet.remote_proxy import remote_auth_headers

    if owner.dormant:  # intentionally off: never dialled
        logger.debug("remote_models(%s): dormant — not dialled", owner.id)
        return None
    address = await dial_address_async(owner)
    if not address:
        logger.info("remote_models(%s): no dial address resolved", owner.id)
        return None
    base = f"http://{address}:{hub_port()}"
    headers = remote_auth_headers(owner.id)
    try:
        # local_only=true: two bidirectionally cross-enabled hosts would
        # otherwise recurse into each other's /api/models forever.
        # Shared pooled client — see services.langfuse_health().
        r = await get_async_client().get(
            f"{base}/admin/api/models",
            params={"local_only": "true"},
            headers=headers,
            timeout=timeout_s,
        )
        if r.status_code >= 400:
            logger.info("remote_models(%s): HTTP %s from %s", owner.id, r.status_code, base)
            return None
        body = r.json()
        rows = body.get("models") if isinstance(body, dict) else None
        return rows if isinstance(rows, list) else None
    except Exception as exc:  # noqa: BLE001 — network / connection / DNS / bad JSON
        logger.info("remote_models(%s): probe failed: %s", owner.id, exc)
        return None


async def peer_health(
    host_id: str, timeout_s: float = REMOTE_HUB_PROBE_TIMEOUT_S
) -> Dict[str, Any]:
    """Probe any hub-running peer host's own hub `/health` endpoint.

    Clone of ``services.langfuse_health()``'s try/timeout shape, but the
    address comes from :func:`dial_address_async` (the host's LAN
    ``address:``, falling back to its ``tailscale:`` name when the LAN path
    is dead) + ``hub_port()`` — the same single source of truth
    the remote proxy already resolves against, not a new env var. When
    reachable, also compares build identity against the peer's
    ``/admin/api/version`` — its own try/except so a
    reachable-but-erroring version fetch never flips ``reachable`` back to
    ``False``.
    """
    from src.host_profile import get_host
    from src.process.process_identity import git_sha

    owner = get_host(host_id)
    if owner is not None and owner.dormant:
        # Intentionally off: not dialled, so failover and the sync
        # paths see "not reachable" without a probe, and no caller can raise
        # an outage for it.
        return {"reachable": False, "dormant": True, "error": "dormant", "address": None}
    address = await dial_address_async(owner) if owner is not None else None
    if owner is None or not address:
        return {"reachable": False, "error": f"host {host_id!r} has no address configured", "address": None}
    base = f"http://{address}:{hub_port()}"
    try:
        # Shared pooled client — see services.langfuse_health().
        # hub-client-id-exempt: a peer hub liveness probe
        r = await get_async_client().get(f"{base}/health", timeout=timeout_s)
        result: Dict[str, Any] = {
            "reachable": r.status_code < 500,
            "status_code": r.status_code,
            "error": "" if r.status_code < 500 else f"HTTP {r.status_code}",
            "address": base,
        }
    except Exception as exc:  # noqa: BLE001 — network / connection / DNS
        logger.debug("peer health of %s failed: %s: %s", host_id, type(exc).__name__, exc)
        return {
            "reachable": False,
            "status_code": 0,
            "error": type(exc).__name__,
            "address": base,
        }

    local_sha = git_sha()
    result["local_git_sha"] = local_sha
    result["remote_git_sha"] = None
    result["git_sha_match"] = None
    if result["reachable"]:
        try:
            # hub-client-id-exempt: a peer hub build probe, not a feature call
            v = await get_async_client().get(f"{base}/admin/api/version", timeout=timeout_s)
            remote_sha = v.json().get("git_sha") if v.status_code < 500 else None
            result["remote_git_sha"] = remote_sha
            # Only compare when both SHAs are real values; otherwise leave
            # git_sha_match as the None set above ("Build not compared"),
            # never fold a missing SHA into "Out of sync" (False).
            if (
                remote_sha is not None
                and remote_sha != "unknown"
                and local_sha != "unknown"
            ):
                result["git_sha_match"] = remote_sha == local_sha
        except Exception:  # noqa: BLE001 — version probe is best-effort
            pass
    return result
