"""Port findings, offenders and the endpoint's ``ports`` block: pure functions of
the port history, the exhaustion events and the config.

A level is judged on the worst sample inside ``hold_minutes``, not only the
newest one: a burst that drains in two minutes must still read ``act`` for
whoever looks a few minutes later, and the reason says when it peaked. A
logged exhaustion event holds the verdict for ``event_hold_hours`` after it, even
when no sample caught the burst. 4231 and 4266 (the dynamic range ran out) are
``act`` unless the event's own readings show a failed call and no drained range
(``_quiet``), which is ``watch``. While the event's trace is still pending and its
port readings are low, the grade is held at ``watch`` for ``trace_hold_s`` (``_held``).
A 4227 (a port still in TIME_WAIT could not be reused) is connection
churn, so it is ``watch`` unless the samples around it were at the ``act`` line.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.health.classifier import fmt_count, restart_fix
from src.health.ports.port_probe import SNAPSHOT_EVENTS
from src.health.ports.port_trace import KERNEL_CAPTURE, TraceState
from src.health.ports.port_trace import Finding as TraceFinding

LABELS = {"tcp": "TCP", "udp": "UDP"}
RUNBOOK_FIX = ("No reboot: ports drain in minutes once the burst stops; find the client opening "
               "sockets in a burst (fleet-config's port-exhaustion runbook)")
_HOUR = 3600.0
# Growth per hour needs at least this much history to mean anything.
_MIN_GROWTH_SPAN_S = 300.0


def _clock(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def _level(value: float, rule: Dict[str, Any]) -> str:
    if rule.get("act") is not None and value >= rule["act"]:
        return "act"
    if rule.get("watch") is not None and value >= rule["watch"]:
        return "watch"
    return "ok"


def _peak(history: Sequence[Dict[str, Any]], read, since: float) -> Optional[Tuple[float, Dict[str, Any]]]:
    best: Optional[Tuple[float, Dict[str, Any]]] = None
    for sample in history:
        if sample["ts"] < since:
            continue
        value = read(sample)
        if value is not None and (best is None or value > best[0]):
            best = (float(value), sample)
    return best


def _percent(protocol: str):
    return lambda s: (s.get(protocol) or {}).get("percent")


def _time_wait(sample: Dict[str, Any]) -> Optional[int]:
    return (sample.get("tcp") or {}).get("time_wait")


def who(holder: Dict[str, Any]) -> str:
    """A holder's name, with its repo and entry point in brackets when the watch could read them."""
    label = holder.get("label")
    return f"{holder['name']} ({label})" if label else holder["name"]


def _top_holder(sample: Dict[str, Any], protocol: str) -> Optional[Dict[str, Any]]:
    holders = [h for h in sample.get("holders", []) if h.get(protocol)]
    return max(holders, key=lambda h: h[protocol]) if holders else None


def _pressure_finding(history, cfg, now, metric, read, label, unit, protocol) -> Optional[Dict[str, Any]]:
    """One threshold finding on the worst sample in the hold window."""
    peak = _peak(history, read, now - float(cfg["hold_minutes"]) * 60)
    if peak is None:
        return None
    value, at = peak
    level = _level(value, cfg[metric])
    if level == "ok":
        return None
    current = read(history[-1])
    reason = f"{label} {fmt_count(value)}{unit}"
    if at is not history[-1]:
        reason = f"{label} peaked at {fmt_count(value)}{unit} at {_clock(at['ts'])} (now {fmt_count(current or 0)}{unit})"
    fix, process = RUNBOOK_FIX, None
    if not protocol and at.get("time_wait_groups"):
        # A TIME_WAIT wave has no owning process; the port it hit and that port's listener name it.
        reason += ", " + groups_text(at["time_wait_groups"])
    holder = _top_holder(at, protocol) if protocol else None
    used = (at.get(protocol) or {}).get("used") if protocol else None
    if holder:
        process = holder["name"]
        reason += f", mostly {who(holder)} ({fmt_count(holder[protocol])} ports)"
        if used and holder[protocol] / used >= float(cfg.get("attribution_share", 0.5)):
            fix = restart_fix(process, cfg)
    return {"level": level, "kind": "system", "metric": metric, "value": value, "process": process,
            "ts": at["ts"], "reason": reason, "fix": fix}


_CHURN_EVENT = 4227


def _churn_at_act_line(history: Sequence[Dict[str, Any]], cfg: Dict[str, Any], ts: float) -> bool:
    """Whether TCP ports or TIME_WAIT reached their ``act`` line within ``hold_minutes`` of ``ts``."""
    span = float(cfg["hold_minutes"]) * 60
    near = [s for s in history if abs(s["ts"] - ts) <= span]
    for metric, read in (("tcp_percent", _percent("tcp")), ("tcp_time_wait", _time_wait)):
        peak = _peak(near, read, float("-inf"))
        if peak is not None and _level(peak[0], cfg[metric]) == "act":
            return True
    return False


def groups_text(groups: Sequence[Dict[str, Any]]) -> str:
    """The top three TIME_WAIT groups: the server port each socket points at, and its listener."""
    return "time wait mostly on " + ", ".join(
        f"port {g['port']} ({g['listener'] or 'not a local listener'}, {fmt_count(g['count'])} sockets)"
        for g in groups[:3])


def snapshot_text(event: Dict[str, Any]) -> str:
    """What the immediate snapshot of an exhaustion event found, with its delay after the event.
    A snapshot that held nothing, or could not read a table, is "not confirmed": a drained
    burst is not proof that nothing held the ports."""
    snap = event.get("snapshot")
    if not snap:
        return "no holder snapshot, so the holder is not confirmed"
    delay = f"{fmt_count(snap['delay_s'])} s after the event"
    parts = []
    groups = snap.get("time_wait_groups") or []
    if groups:
        parts.append(groups_text(groups))
    holders = snap.get("holders") or []
    protocol = event.get("protocol")
    if holders:
        # Ranked by the event's own protocol, so the count shown is that protocol's, not tcp + udp.
        label = f"{LABELS[protocol]} ports" if protocol in LABELS else "ports"
        parts.append("top holders " + ", ".join(
            f"{who(h)} ({fmt_count(h.get(protocol, h['ports']))} {label})" for h in holders[:3]))
    unread = sorted(p for p, state in (snap.get("probes") or {}).items() if state != "ok")
    if not parts:
        return f"snapshot {delay} found no holders: not confirmed (the burst may have drained)"
    text = f"snapshot {delay}: " + "; ".join(parts)
    if unread:
        text += f"; {'/'.join(unread)} table not read, not confirmed for it"
    return text


def peak_text(event: Dict[str, Any]) -> str:
    """Who peaked in the in-memory window before the event was read. A window that reached back to
    the event and saw a process rise by a quarter of the range (``window_confirm_percent``) names
    it; anything else says the holder is not confirmed and how little moved, never that the ports were fine, because a burst shorter than the window's tally can escape it."""
    peak = event.get("peak")
    if not peak:
        return "no peak window recorded, so the peak holder is not confirmed"
    label = LABELS.get(peak["protocol"], peak["protocol"])
    span = f"{fmt_count(round((peak['to'] or 0) - (peak['from'] or 0)))} s window"
    holders = peak.get("holders") or []
    if peak["confirmed"]:
        return f"peak {label} holders in the {span}: " + ", ".join(
            f"{who(h)} {fmt_count(h['peak'])} at {time.strftime('%H:%M:%S', time.localtime(h['at']))}"
            f" (from {fmt_count(h['low'])})" for h in [h for h in holders if h["peak"] - h["low"] >= peak["min_rise"]][:3])
    if not peak["samples"]:
        return f"the {span} held no readable {label} tally, so the peak holder is not confirmed"
    if not peak.get("covers_event"):
        return (f"peak holder not confirmed: the window starts after the event in the {span}; "
                "a burst shorter than the tally interval can fall between two tallies")
    # Events stored before largest_rise existed carry only the rows.
    rise = peak.get("largest_rise", max((h["peak"] - h["low"] for h in holders), default=0))
    return (f"peak holder not confirmed: largest rise {fmt_count(rise)} ports, too small to exhaust the range "
            f"in the {span}; a burst shorter than the tally interval can fall between two tallies")


_TRACE_STATES = {
    TraceState.NOT_ARMED: "trace not armed, so the sub-second holder is not confirmed",
    TraceState.UNSUPPORTED: "no trace reader on this platform, so the sub-second holder is not confirmed",
    TraceState.PENDING: "trace armed, its save after the event not read yet, so the sub-second holder is not confirmed",
    TraceState.NOT_SAVED: "trace armed but no saved trace covers the event, so the sub-second holder is not confirmed",
    TraceState.FAILED: "the saved trace could not be read, so the sub-second holder is not confirmed",
}


def trace_text(event: Dict[str, Any]) -> str:
    """What the owner-armed socket trace says about the seconds before the event. Only an ``ok``
    read with events names anyone; every other state says the holder is not confirmed."""
    trace = event.get("trace")
    if not trace:
        return "no trace reading, so the sub-second holder is not confirmed"
    if trace["state"] == TraceState.TIMED_OUT:
        return (f"reading the saved trace timed out after {fmt_count(round(trace.get('timeout_s') or 0))} s, "
                "so the sub-second holder is not confirmed")
    if trace["state"] != TraceState.OK:
        return _TRACE_STATES.get(trace["state"], f"trace {trace['state']}, so the sub-second holder is not confirmed")
    span = f"{fmt_count(round(trace['to'] - trace['from']))} s before the event"
    holders = trace.get("holders") or []
    if not holders:
        return (f"trace held no socket events in the {span}: not confirmed "
                "(the circular trace may have wrapped past it)")
    rows = []
    for h in holders[:3]:
        counts = ", ".join(f"{fmt_count(h[k])} {label}" for k, label in _TRACE_COUNTS if h.get(k))
        rows.append(f"{who(h)} ({counts})")
    text = f"trace, {span}: " + "; ".join(rows)
    if trace.get("truncated"):
        text += f" (first {fmt_count(trace['events'])} events only)"
    finding = _trace_finding(trace, holders, event)
    return f"{text}; {finding}" if finding else text


_TRACE_COUNTS = (("bind", "binds"), ("close", "closes"), ("create", "creates"),
                 ("reserve", "reservations"), ("reserve_failed", "failed reservations"),
                 ("acquire", "port acquires"), ("release", "port releases"),
                 ("acquire_failed", "failed acquires"), ("nat_bind", "NAT bindings"),
                 ("nat_failed", "NAT port failures"))


def _excluded_text(trace: Dict[str, Any]) -> str:
    excluded = trace.get("excluded") or {}
    return "".join(f", {fmt_count(excluded[p])} {p.upper()} ports excluded" for p in ("tcp", "udp") if p in excluded)


def _precedes(failure: Dict[str, Any]) -> bool:
    """Whether the refused reservation is stamped before the event. Only such a call can have triggered
    it; an unstamped one, or one at the event's own stamp, is not shown to."""
    offset = failure.get("offset_s")
    return offset is not None and offset < 0


def _failed_reservation(trace: Dict[str, Any], protocol: Optional[str]) -> Optional[Dict[str, Any]]:
    """The failed port reservation to report: one from before the event first, then the event's own
    protocol, then the one refused most often."""
    failures = trace.get("reserve_failures") or []
    if not failures:
        return None
    return max(failures, key=lambda f: (_precedes(f), f["protocol"] == protocol))


def _reservation_text(trace: Dict[str, Any], protocol: Optional[str]) -> str:
    top = _failed_reservation(trace, protocol)
    if not top:
        return ""
    by = f"{who(top)} ({LABELS.get(top['protocol'] or '', 'protocol not logged')})"
    if top["count"] > 1:
        by += f", {fmt_count(top['count'])} times"
    offset = top.get("offset_s")
    if _precedes(top):
        return f"trigger: failed port reservation by {by}, {fmt_count(abs(offset))} s before the event"
    if offset:
        return (f"failed reservation after the event (not the trigger): {by}, {fmt_count(offset)} s after "
                "the event; trigger unknown")
    return f"failed reservation, order against the event not confirmed: {by}; trigger unknown"


def _effective_ports(trace: Dict[str, Any], protocol: str, bounds: Sequence[int]) -> Optional[int]:
    """The dynamic range less the excluded ports inside it; ``None`` when the exclusions were not read."""
    excluded = (trace.get("excluded_ranges") or {}).get(protocol)
    if excluded is None:
        return None
    lo, hi = bounds
    return hi - lo + 1 - sum(max(0, min(hi, end) - max(lo, start) + 1) for start, end in excluded)


def _in_use_text(trace: Dict[str, Any], event: Dict[str, Any]) -> str:
    """Ports in use at the event's snapshot against the dynamic range less the excluded ports inside
    it, so a low count reads as what it is: no run-out."""
    protocol = event.get("protocol")
    reading = ((event.get("snapshot") or {}).get(protocol) or {}) if protocol else {}
    used, bounds = reading.get("used"), reading.get("range")
    if used is None or not bounds:
        return ""
    effective = _effective_ports(trace, protocol, bounds)
    if effective is None:
        lo, hi = bounds
        return f"ports in use {fmt_count(used)} of {fmt_count(hi - lo + 1)} (excluded ports not read)"
    return f"ports in use {fmt_count(used)} of an effective {fmt_count(effective)}"


def _trace_finding(trace: Dict[str, Any], holders: Sequence[Dict[str, Any]], event: Dict[str, Any]) -> str:
    """The verdict on the burst, then with no burst the failed reservation read with the event, and
    the ports in use; a trace stored before findings existed has none to give."""
    finding = trace.get("finding")
    if finding is None:
        return ""
    burst = fmt_count(trace["burst_ports"])
    readings = (f"{fmt_count(trace['allocations'])} port allocations and {fmt_count(trace['failures'])} "
                f"failures in all{_excluded_text(trace)}")
    reservation = ""
    if finding == TraceFinding.HOLDER:
        top = max(holders, key=lambda h: h["allocations"])
        text = f"burst holder: {who(top)}, {fmt_count(top['allocations'])} port allocations"
    else:
        reservation = _reservation_text(trace, event.get("protocol"))
        if finding == TraceFinding.NO_BURST:
            text = f"no port allocation burst: {readings}, under the {burst} a burst needs"
        else:
            if trace.get("kernel_lost"):
                why = ("the kernel trace was lost (the trace session restarted without its kernel providers), "
                       "so this save captured user-mode sockets only")
            elif trace.get("capture") != KERNEL_CAPTURE:
                why = "this save captured user-mode sockets only"
            elif trace.get("truncated"):
                why = "the read was capped"
            else:
                why = f"no single holder reached {burst} allocations"
            text = f"burst holder not confirmed: {why} ({readings})"
    return "; ".join(part for part in (text, reservation, _in_use_text(trace, event)) if part)


def _ports_low(event: Dict[str, Any], history: Sequence[Dict[str, Any]], cfg: Dict[str, Any],
               trace: Dict[str, Any]) -> bool:
    """Whether no peak is confirmed and every reading of the protocol's ports (the snapshot, the
    samples from ``hold_minutes`` before the event on, the window's peaks) is under
    ``event_quiet_percent`` of the range less ``trace``'s excluded ports. Anything not read is not low."""
    peak = event.get("peak") or {}
    protocol = event.get("protocol")
    snap = event.get("snapshot") or {}
    reading = snap.get(protocol) or {}
    used, bounds = reading.get("used"), reading.get("range")
    if peak.get("confirmed") or (snap.get("probes") or {}).get(protocol) != "ok" or used is None or not bounds:
        return False
    effective = _effective_ports(trace, protocol, bounds)
    if effective is None or effective <= 0:
        return False
    since = event["ts"] - float(cfg["hold_minutes"]) * 60
    readings = [used]
    readings += [(s.get(protocol) or {}).get("used") or 0 for s in history if s["ts"] >= since]
    readings += [h["peak"] for h in peak.get("holders") or []]
    return 100.0 * max(readings) / effective < float(cfg["event_quiet_percent"])


def _quiet(event: Dict[str, Any], history: Sequence[Dict[str, Any]], cfg: Dict[str, Any]) -> bool:
    """Whether a 4231/4266 is positively shown to be a failed call and not a drained range: a kernel
    trace with no allocation burst and low port readings."""
    trace = event.get("trace") or {}
    if trace.get("state") != TraceState.OK or trace.get("finding") != TraceFinding.NO_BURST:
        return False
    return _ports_low(event, history, cfg, trace)


def _held(event: Dict[str, Any], history: Sequence[Dict[str, Any]], cfg: Dict[str, Any], now: float) -> bool:
    """Whether the grade waits for the trace: its read is pending, the event is younger than
    ``trace_hold_s`` and the port readings are low. The excluded ranges arrive with the save, so
    the whole range stands in for the effective one until then."""
    if (event.get("trace") or {}).get("state") != TraceState.PENDING:
        return False
    if now - event["ts"] >= float(cfg["trace_hold_s"]):
        return False
    return _ports_low(event, history, cfg, {"excluded_ranges": {event.get("protocol"): []}})


def _refused_text(failure: Optional[Dict[str, Any]], trigger: Optional[Dict[str, Any]]) -> str:
    """The headline of a refused call: it names a process only when its ``failure`` is the ``trigger``."""
    if not failure:
        return "a port allocation was refused (process not recorded), range not full"
    if not trigger:
        return "a port allocation was refused (trigger unknown), range not full"
    count = trigger["count"]
    binds = "one random-port bind" if count == 1 else f"{fmt_count(count)} random-port binds"
    return f"{binds} refused by {who(trigger)}, range not full"


def _event_finding(event: Dict[str, Any], history: Sequence[Dict[str, Any]],
                   cfg: Dict[str, Any], now: float) -> Dict[str, Any]:
    event_id = event["event_id"]
    level, process, fix = "act", None, RUNBOOK_FIX
    logged = f"Windows logged {event['reason']} (Tcpip {event_id}) at {_clock(event['ts'])}"
    reason = logged
    if event_id == _CHURN_EVENT and not _churn_at_act_line(history, cfg, event["ts"]):
        level = "watch"
    elif event_id in SNAPSHOT_EVENTS and _quiet(event, history, cfg):
        failure = _failed_reservation(event["trace"], event.get("protocol"))
        trigger = failure if failure and _precedes(failure) else None
        level, process, fix = "watch", trigger["name"] if trigger else None, None
        reason = f"{_refused_text(failure, trigger)} ({logged})"
    elif event_id in SNAPSHOT_EVENTS and _held(event, history, cfg, now):
        level, fix = "watch", None
        reason = f"not graded yet, waiting for the trace read: {logged}"
    if event_id in SNAPSHOT_EVENTS:
        reason += f"; {snapshot_text(event)}; {peak_text(event)}; {trace_text(event)}"
    return {"level": level, "kind": "system", "metric": f"tcpip_{event_id}", "value": event_id,
            "process": process, "ts": event["ts"], "reason": reason, "fix": fix,
            **{key: event[key] for key in ("snapshot", "peak", "trace") if event.get(key)}}


def _event_findings(events: Sequence[Dict[str, Any]], history: Sequence[Dict[str, Any]],
                    cfg: Dict[str, Any], now: float) -> List[Dict[str, Any]]:
    since = now - float(cfg["event_hold_hours"]) * _HOUR
    recent = sorted((e for e in events if e["ts"] >= since), key=lambda e: e["ts"], reverse=True)
    return [_event_finding(e, history, cfg, now) for e in recent]


def _probe_findings(latest: Dict[str, Any], events_probe: Optional[str]) -> List[Dict[str, Any]]:
    probes = dict(latest.get("probes", {}))
    if events_probe:
        probes["port_events"] = events_probe
    return [
        {"level": "unknown", "kind": "probe", "metric": probe,
         "reason": f"The {probe} port probe failed, so ports are not confirmed fine", "fix": None}
        for probe, state in sorted(probes.items()) if state == "failed"  # state-literal-exempt: one probe's reading (ok, failed, denied), re-read every sample, never a lifecycle
    ]


def is_stale(history: Sequence[Dict[str, Any]], cfg: Dict[str, Any], now: float) -> bool:
    return not history or now - history[-1]["ts"] > float(cfg["interval_s"]) * float(cfg["stale_after_intervals"])


def findings(history: Sequence[Dict[str, Any]], events: Sequence[Dict[str, Any]], cfg: Dict[str, Any],
             now: float, events_probe: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every port finding as of ``now``; ``cfg`` is the ``ports`` section plus ``attribution_share``
    and ``reboot_only_processes``."""
    out = _event_findings(events, history, cfg, now)
    if is_stale(history, cfg, now):
        age = "never" if not history else f"{fmt_count((now - history[-1]['ts']) / 60)} min ago"
        out.append({"level": "unknown", "kind": "probe", "metric": "ports",
                    "reason": f"Last port sample: {age}, so ports are not confirmed fine", "fix": None})
        return out
    out += _probe_findings(history[-1], events_probe)
    for protocol in ("tcp", "udp"):
        found = _pressure_finding(history, cfg, now, f"{protocol}_percent", _percent(protocol),
                                  f"{LABELS[protocol]} dynamic ports", "% in use", protocol)
        if found:
            out.append(found)
    found = _pressure_finding(history, cfg, now, "tcp_time_wait", _time_wait, "TCP time wait", " sockets", None)
    if found:
        out.append(found)
    return out


def _slope(points: List[Tuple[float, float]]) -> Optional[float]:
    if len(points) < 2 or points[-1][0] - points[0][0] < _MIN_GROWTH_SPAN_S:
        return None
    mx = sum(t for t, _ in points) / len(points)
    my = sum(v for _, v in points) / len(points)
    var = sum((t - mx) ** 2 for t, _ in points)
    return sum((t - mx) * (v - my) for t, v in points) / var * _HOUR


def offenders(history: Sequence[Dict[str, Any]], now: float, per_list: int = 5) -> List[Dict[str, Any]]:
    """The newest sample's top port holders, each with its growth per hour over the last hour."""
    if not history:
        return []
    series: Dict[Tuple[int, str], List[Tuple[float, float]]] = {}
    for sample in history:
        if sample["ts"] < now - _HOUR:
            continue
        for h in sample.get("holders", []):
            series.setdefault((h["pid"], h["name"]), []).append((sample["ts"], float(h["ports"])))
    out = []
    for h in history[-1].get("holders", [])[:per_list]:
        rate = _slope(series.get((h["pid"], h["name"]), []))
        out.append({"name": h["name"], "label": h.get("label"), "pid": h["pid"], "value": h["ports"], "tcp": h["tcp"], "udp": h["udp"],
                    "rate_per_hour": None if rate is None else round(rate, 1)})
    return out


def block(history: Sequence[Dict[str, Any]], events: Sequence[Dict[str, Any]], cfg: Dict[str, Any],
          now: float, events_probe: Optional[str] = None) -> Dict[str, Any]:
    """The ``ports`` block of the health endpoint."""
    latest = history[-1] if history else {}
    hour = [s for s in history if s["ts"] >= now - _HOUR]
    out: Dict[str, Any] = {
        "sampled_at": latest.get("ts"), "sample_ms": latest.get("sample_ms"), "cpu_ms": latest.get("cpu_ms"),
        "interval_s": cfg["interval_s"], "samples": len(history), "stale": is_stale(history, cfg, now),
        "coverage": {**latest.get("probes", {}), **({"port_events": events_probe} if events_probe else {})},
    }
    for protocol in ("tcp", "udp"):
        current = latest.get(protocol) or {}
        worst = _peak(hour, _percent(protocol), now - _HOUR)
        out[protocol] = {"percent": current.get("percent"), "used": current.get("used"),
                         "total": current.get("total"), "range": current.get("range"),
                         "worst_hour_percent": worst[0] if worst else None,
                         "worst_hour_at": worst[1]["ts"] if worst else None}
    worst_tw = _peak(hour, _time_wait, now - _HOUR)
    out["tcp"]["time_wait"] = (latest.get("tcp") or {}).get("time_wait")
    out["tcp"]["worst_hour_time_wait"] = worst_tw[0] if worst_tw else None
    out["top_holders"] = offenders(history, now)
    last = max(events, key=lambda e: e["ts"]) if events else None
    out["last_event"] = ({k: last[k] for k in ("ts", "event_id", "protocol", "reason")} if last else None)
    if last and last["event_id"] in SNAPSHOT_EVENTS:
        out["last_event"]["snapshot"] = last.get("snapshot")
        out["last_event"]["snapshot_summary"] = snapshot_text(last)
        out["last_event"]["peak"] = last.get("peak")
        out["last_event"]["peak_summary"] = peak_text(last)
        out["last_event"]["trace"] = last.get("trace")
        out["last_event"]["trace_summary"] = trace_text(last)
    return out
