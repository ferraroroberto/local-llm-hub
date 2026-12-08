"""Read the owner-armed socket trace for the seconds before a Tcpip 4231/4266.

A burst of sockets that are bound and closed without connecting can exhaust
the dynamic range in under a second and leave no TIME_WAIT behind, so neither
the 30 s sample nor the 1 s window sees it. A kernel trace with process ids
can. Arming that trace needs an elevated shell, so the owner runs
``scripts/port_trace.ps1 -Arm`` once: it starts a size-capped circular ETW
session on the Winsock AFD, TCPIP, WinNAT and HNS providers and registers a
SYSTEM task that, on each 4231/4266, stops the session, moves its file into
this folder as ``trace-<UTC stamp>.etl`` with a ``.json`` sidecar (what the
session captured, the excluded port ranges) and starts it again.

AFD sees only user-mode sockets; the TCPIP transport's port events and WinNAT's
bindings also cover kernel callers, so a burst from a container NAT or a
kernel client shows up as allocations with no matching AFD binds.

This module only reads what that task saved. It never starts, stops or
flushes a trace session, and the hub cannot: the session belongs to an
administrator. For a new event it finds the first saved file stamped at or
after the event and counts each process's socket creates, binds, closes and
port reservations, and each process's or component's port allocations, in the
``trace_window_s`` before it, with one ``wevtutil`` query that returns only
those events (it still scans the whole file, so its time budget follows the
file's size). Every state other than ``ok`` says the holder is not confirmed;
none of them is an all-clear. An ``ok`` read carries a ``finding``: ``holder``,
``no_burst`` (readings attached) or ``unknown``.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from calendar import timegm
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from ..no_window import NO_WINDOW
from .port_probe import EVENT_NS
from .port_store import PortStore

logger = logging.getLogger(__name__)

MARKER = "armed.json"
SAVED_GLOB = "trace-*.etl"
_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
# wevtutil scans a whole saved file whatever the time filter says, so the read's cost follows the
# file's size, not the 5 s window. A 512 MB file took 117-139 s on a quiet box (about 0.25 s per MB)
# and runs past 120 s with several gates running; 1 s per MB leaves four times that headroom.
_SCAN_S_PER_MB = 1.0
_SCAN_FLOOR_S = 300
_SCAN_CEILING_S = 900

_AFD = "microsoft-windows-winsock-afd"
_TCPIP = "microsoft-windows-tcpip"
_WINNAT = "microsoft-windows-winnat"
_HNS = "microsoft-windows-host-network-service"
_PROVIDER_GUIDS = {"{e53c6823-7bb8-44bb-90dc-3f86090d48a6}": _AFD,
                   "{2f07e2ee-15db-40f1-90ef-9d7ba282188a}": _TCPIP,
                   "{66c07ecd-6667-43fc-93f8-05cf07f446ec}": _WINNAT,
                   "{0c885e0d-6eb6-476c-a048-2457eed3a5c1}": _HNS}
# NAT events fire in whatever context the packet arrived in, so their process id names nobody: they
# count against the component.
COMPONENTS = {_WINNAT: "WinNAT", _HNS: "HNS"}
# (provider, event id) -> what the event counts as. AFD sees user-mode TCP and UDP sockets alike. The
# TCPIP transport's own port events cover every caller, kernel included: 1191 acquires a TCP port and
# 1396 binds a UDP one; 1193, 1397 and 1398 release them; the failures are a bind or connect that
# could not acquire a port and the pool handing out weak references on exhaustion (1195).
KINDS: Dict[Tuple[str, int], str] = {
    (_AFD, 1000): "create",
    (_AFD, 1001): "close",
    (_AFD, 1029): "bind",
    (_AFD, 1030): "bind",
    (_TCPIP, 1052): "reserve",
    (_TCPIP, 1053): "reserve_failed",
    (_TCPIP, 1054): "reserve",
    (_TCPIP, 1191): "acquire",
    (_TCPIP, 1396): "acquire",
    (_TCPIP, 1193): "release",
    (_TCPIP, 1397): "release",
    (_TCPIP, 1398): "release",
    (_TCPIP, 1006): "acquire_failed",
    (_TCPIP, 1050): "acquire_failed",
    (_TCPIP, 1121): "acquire_failed",
    (_TCPIP, 1394): "acquire_failed",
    (_TCPIP, 1195): "acquire_failed",
    (_WINNAT, 1006): "nat_bind",
    (_WINNAT, 1033): "nat_failed",
    (_HNS, 1026): "nat_failed",
}
COUNTS = ("create", "bind", "close", "reserve", "reserve_failed",
          "acquire", "release", "acquire_failed", "nat_bind", "nat_failed")
FAILURES = ("reserve_failed", "acquire_failed", "nat_failed")
# The sidecar's capture value from a session started with the kernel providers.
KERNEL_CAPTURE = "kernel"
_RANGE_ROW = re.compile(r"^\s*(\d+)\s+(\d+)\b")



class TraceState(str, Enum):
    """What the trace could tell about one event; the value is what the stored event keeps.
    Only ``PENDING`` moves on: each event-log read re-reads it until the save lands (``OK``,
    ``FAILED``, ``TIMED_OUT``) or ``trace_wait_s`` passes (``NOT_SAVED``). The rest are final."""

    OK = "ok"
    NOT_ARMED = "not_armed"
    UNSUPPORTED = "unsupported"
    PENDING = "pending"
    NOT_SAVED = "not_saved"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


class Finding(str, Enum):
    """What an ``ok`` read says about the burst. ``UNKNOWN`` is its own answer, never "no burst"."""

    HOLDER = "holder"
    NO_BURST = "no_burst"
    UNKNOWN = "unknown"


class TraceReadTimeout(Exception):
    """The read of a saved trace outlasted its budget; ``seconds`` is that budget."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"read timed out after {seconds:g} s")
        self.seconds = seconds


# What a query returns: the XML wevtutil printed, or None when the read failed. A read that ran out of
# its budget raises ``TraceReadTimeout``, so the stored state tells "too slow" from "broken".
Query = Callable[[Path, float, float, int], Optional[str]]
NameOf = Callable[[int], str]
LabelOf = Callable[[int], Optional[str]]


def default_dir(store: Optional[PortStore] = None) -> Path:
    """Beside the port watch's own database, so a test's temp store gets a temp trace folder."""
    return (store or PortStore()).path.parent / "port_trace"


def read_budget_s(path: Path) -> float:
    """Seconds one ``wevtutil`` read of ``path`` may take: its size at ``_SCAN_S_PER_MB``, clamped."""
    try:
        size_mb = path.stat().st_size / (1024 * 1024)
    except OSError:
        size_mb = 0.0
    return float(min(_SCAN_CEILING_S, max(_SCAN_FLOOR_S, size_mb * _SCAN_S_PER_MB)))


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int((ts % 1) * 1000):03d}Z"


def query_etl(path: Path, start: float, end: float, max_events: int) -> Optional[str]:
    """The counted events in ``path`` between ``start`` and ``end`` (UTC epoch), as wevtutil XML.
    The provider is checked by the parser, so the query filters on event id and time only."""
    ids = " or ".join(f"EventID={i}" for i in sorted({event_id for _, event_id in KINDS}))
    query = f"*[System[({ids}) and TimeCreated[@SystemTime>='{_iso(start)}' and @SystemTime<='{_iso(end)}']]]"
    budget = read_budget_s(path)
    try:
        result = subprocess.run(
            ["wevtutil", "qe", str(path), "/lf:true", f"/q:{query}", "/f:xml", f"/c:{max_events}"],
            capture_output=True, text=True, encoding="oem", errors="replace",
            timeout=budget, creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        logger.info("ℹ️ port trace: reading %s timed out after %g s", path.name, budget)
        raise TraceReadTimeout(budget) from None
    except OSError as exc:
        logger.info("ℹ️ port trace: reading %s failed to start: %s", path.name, exc)
        return None
    if result.returncode != 0:
        logger.info("ℹ️ port trace: reading %s exited %s: %s", path.name, result.returncode,
                    result.stderr.strip()[:200])
        return None
    return result.stdout


HolderKey = Union[int, str]


def parse_counts(xml_text: str) -> Tuple[Dict[HolderKey, Dict[str, int]], int]:
    """Counts of each kind per process id (an int, 0 for a kernel call with no process) or per NAT
    component (its name), and how many events were counted in all."""
    per_pid: Dict[HolderKey, Dict[str, int]] = {}
    total = 0
    root = ET.fromstring(f"<Events>{xml_text}</Events>")
    for node in root.iter(f"{EVENT_NS}Event"):
        system = node.find(f"{EVENT_NS}System")
        if system is None:
            continue
        provider = system.find(f"{EVENT_NS}Provider")
        execution = system.find(f"{EVENT_NS}Execution")
        if provider is None or execution is None:
            continue
        name = (provider.get("Name") or "").lower() or _PROVIDER_GUIDS.get((provider.get("Guid") or "").lower(), "")
        kind = KINDS.get((name, int(system.findtext(f"{EVENT_NS}EventID") or 0)))
        if kind is None:
            continue
        key: HolderKey = COMPONENTS.get(name) or int(execution.get("ProcessID") or 0)
        per_pid.setdefault(key, dict.fromkeys(COUNTS, 0))[kind] += 1
        total += 1
    return per_pid, total


def allocations(counts: Dict[str, int]) -> int:
    """Ports one holder took from the range. A user-mode bind shows up both as an AFD bind and as a
    transport acquire when the kernel providers run, so the larger of the two counts, never both; a
    reservation counts once per block, and each NAT binding takes one port."""
    return max(counts["bind"], counts["acquire"]) + counts["reserve"] + counts["nat_bind"]


def excluded_ports(text: str) -> int:
    """Ports in the excluded ranges ``netsh int ipv4 show excludedportrange`` printed."""
    return sum(int(m.group(2)) - int(m.group(1)) + 1
               for m in map(_RANGE_ROW.match, text.splitlines()) if m and int(m.group(2)) >= int(m.group(1)))


def read_sidecar(path: Path) -> Dict[str, Any]:
    """What the session that wrote ``path`` captured and the excluded ports at save time; empty when
    the save left no readable sidecar (a session started before the sidecar existed)."""
    try:
        data = json.loads(path.with_suffix(".json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.info("ℹ️ port trace: sidecar of %s unreadable: %s", path.name, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {"capture": data.get("capture")}
    excluded = data.get("excluded")
    if isinstance(excluded, dict):
        out["excluded"] = {proto: excluded_ports(text) for proto, text in excluded.items() if isinstance(text, str)}
    return out


def burst_finding(holders: List[Dict[str, Any]], per_pid: Dict[HolderKey, Dict[str, int]], *,
          kernel: bool, burst_ports: int) -> Tuple[Finding, Dict[str, int]]:
    """The finding and the window's readings. Without the kernel providers the trace speaks only for
    user-mode sockets, so it can name a holder but never say there was no burst."""
    readings = {"allocations": sum(allocations(c) for c in per_pid.values()),
                "failures": sum(c[k] for c in per_pid.values() for k in FAILURES)}
    if not per_pid:
        return Finding.UNKNOWN, readings  # an armed session always logs something: the file wrapped past it
    if holders and max(h["allocations"] for h in holders) >= burst_ports:
        return Finding.HOLDER, readings
    if kernel and readings["allocations"] < burst_ports:
        return Finding.NO_BURST, readings
    return Finding.UNKNOWN, readings


class PortTrace:
    """Attributes an exhaustion event from the saved trace. The folder and the query are
    injectable so a test drives every state without a trace session."""

    def __init__(self, trace_dir: Optional[Path] = None, query: Optional[Query] = None) -> None:
        self._dir = trace_dir
        self._query = query or (query_etl if sys.platform == "win32" else None)

    @property
    def folder(self) -> Path:
        return self._dir or default_dir()

    def _armed_at(self) -> Optional[float]:
        """When the owner armed the trace, or ``None`` when no readable marker says it is armed."""
        try:
            data = json.loads((self.folder / MARKER).read_text(encoding="utf-8-sig"))
            return float(data["armed_at"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.info("ℹ️ port trace: marker unreadable, treated as not armed: %s", exc)
            return None

    def _saved_after(self, ts: float) -> Optional[Path]:
        """The first saved trace stamped at or after ``ts``: the save the event itself triggered."""
        found: List[Tuple[float, Path]] = []
        for path in self.folder.glob(SAVED_GLOB):
            try:
                stamp = time.strptime(path.stem[len("trace-"):], _STAMP_FORMAT)
            except ValueError:
                continue
            saved = float(timegm(stamp))
            if saved >= ts:
                found.append((saved, path))
        return min(found)[1] if found else None

    def attribute(self, event: Dict[str, Any], *, now: float, ports: Dict[str, Any],
                  name_of: NameOf, label_of: LabelOf) -> Dict[str, Any]:
        """The ``trace`` block for ``event``. Blocking: call it off the event loop."""
        window = float(ports["trace_window_s"])
        out: Dict[str, Any] = {"from": event["ts"] - window, "to": event["ts"], "checked_at": now}
        armed_at = self._armed_at()
        if armed_at is None or armed_at > event["ts"]:
            return {**out, "state": TraceState.NOT_ARMED.value}
        if self._query is None:
            return {**out, "state": TraceState.UNSUPPORTED.value}
        path = self._saved_after(event["ts"])
        if path is None:
            waited = now - event["ts"]
            state = TraceState.PENDING if waited < float(ports["trace_wait_s"]) else TraceState.NOT_SAVED
            return {**out, "state": state.value}
        try:
            xml_text = self._query(path, out["from"], out["to"], int(ports["trace_max_events"]))
        except TraceReadTimeout as exc:
            return {**out, "state": TraceState.TIMED_OUT.value, "file": path.name, "timeout_s": exc.seconds}
        if xml_text is None:
            return {**out, "state": TraceState.FAILED.value, "file": path.name}
        try:
            per_pid, total = parse_counts(xml_text)
        except (ET.ParseError, ValueError) as exc:
            logger.info("ℹ️ port trace: %s output unreadable: %s", path.name, exc)
            return {**out, "state": TraceState.FAILED.value, "file": path.name}
        ranked = sorted(per_pid.items(), key=lambda kv: (allocations(kv[1]), sum(kv[1].values())), reverse=True)
        holders = [{**self._who(key, name_of, label_of), **counts, "allocations": allocations(counts),
                    "total": sum(counts.values())} for key, counts in ranked[:int(ports["top_n"])]]
        sidecar = read_sidecar(path)
        truncated = total >= int(ports["trace_max_events"])
        finding, readings = burst_finding(holders, per_pid, kernel=sidecar.get("capture") == KERNEL_CAPTURE,
                                  burst_ports=int(ports["trace_burst_ports"]))
        if truncated and finding is Finding.NO_BURST:
            finding = Finding.UNKNOWN  # a capped read cannot rule a burst out
        return {**out, "state": TraceState.OK.value, "file": path.name, "events": total, "truncated": truncated,
                "holders": holders, "finding": finding.value, "capture": sidecar.get("capture"),
                "burst_ports": int(ports["trace_burst_ports"]),
                **readings, **({"excluded": sidecar["excluded"]} if "excluded" in sidecar else {})}

    @staticmethod
    def _who(key: HolderKey, name_of: NameOf, label_of: LabelOf) -> Dict[str, Any]:
        """A process holder's pid, name and label; a NAT component's name with no pid; pid 0 is a
        kernel call made outside any process."""
        if isinstance(key, str):
            return {"pid": None, "name": key, "label": None, "component": True}
        if key == 0:
            return {"pid": 0, "name": "kernel", "label": None, "component": True}
        return {"pid": key, "name": name_of(key), "label": label_of(key), "component": False}


if __name__ == "__main__":
    # scripts/port_trace.ps1 -Arm asks where to save traces, so the task and the hub agree on one folder.
    sys.stdout.write(f"{default_dir()}\n")
