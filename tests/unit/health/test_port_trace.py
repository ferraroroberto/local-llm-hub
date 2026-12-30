"""The owner-armed socket trace, read for the seconds before a 4231 / 4266.

Each test fakes the trace folder the SYSTEM save task fills and the wevtutil
query over a saved file, so no ETW session is ever started.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

import psutil
import pytest

from src.health import watch
from src.health.ports import port_probe, port_rules, port_trace, port_watch
from tests.unit.health import test_port_watch as watch_tests
from tests.unit.health.test_port_watch import (
    NAMES,
    RANGES,
    T0,
    _cfg,
    _endpoints,
    _event,
)

# The port watch's own rig: a fake endpoint table, a temp store and the event list a test fills.
rig = watch_tests.rig

AFD_GUID = "{E53C6823-7BB8-44BB-90DC-3F86090D48A6}"
TCPIP_GUID = "{2F07E2EE-15DB-40F1-90EF-9D7BA282188A}"
WINNAT_GUID = "{66C07ECD-6667-43FC-93F8-05CF07F446EC}"
HNS_GUID = "{0C885E0D-6EB6-476C-A048-2457EED3A5C1}"
# What ``netsh int ipv4 show excludedportrange`` prints: 100 + 100 + 60 = 260 ports, the * row too.
NETSH_EXCLUDED = """Protocol tcp Port Exclusion Ranges

Start Port    End Port
----------    --------
     49152       49251
     49252       49351
     50000       50059     *

* - Administered port exclusions.
"""


def _etw(provider: str, guid: str, event_id: int, pid: int, data: Optional[Dict[str, object]] = None,
         at: float = T0 - 5) -> str:
    """One event as ``wevtutil qe <file>.etl /lf:true /f:xml`` prints it, with its ``EventData`` fields;
    by default stamped inside the 5 s before the tests' events at ``T0 - 4``."""
    fields = "".join(f"<Data Name='{k}'>{v}</Data>" for k, v in (data or {}).items())
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at))
    return (f"<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System>"
            f"<Provider Name='{provider}' Guid='{guid}'/><EventID>{event_id}</EventID><Version>0</Version>"
            f"<Level>4</Level><TimeCreated SystemTime='{stamp}.0000000Z'/><EventRecordID>0</EventRecordID>"
            f"<Execution ProcessID='{pid}' ThreadID='1'/><Channel/><Computer>box</Computer></System>"
            f"<EventData>{fields}</EventData></Event>")


def _reserve_failed(pid: int, protocol: int, at: float = T0 - 2) -> str:
    """A TCPIP 1519 as a saved trace holds it: one port, start 0, type 16, STATUS_INVALID_PARAMETER,
    stamped about 2 s after the event as the real ones are."""
    return _etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1519, pid,
                {"ProcessId": pid, "Status": 3221225485, "ReservationType": 16, "IPTransportProtocol": protocol,
                 "StartPort": 0, "NumberOfPorts": 1, "ProcessSequenceNumber": 1}, at=at)


BURST_XML = "".join(
    [_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1029, 101)] * 40
    + [_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1001, 101)] * 38
    + [_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1000, 202)] * 2
    + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1052, 303)]
    + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1001, 202)] * 5  # TCPIP endpoint create: not counted
)


def _stamp(ts: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))


class FakeTrace:
    """The trace folder the owner's SYSTEM task fills, and the wevtutil query over a saved file."""

    def __init__(self, tmp_path, xml=BURST_XML) -> None:
        self.dir = tmp_path / "port_trace"
        self.dir.mkdir()
        self.xml = xml
        self.queries: List[tuple] = []

    def arm(self, at: float) -> None:
        (self.dir / port_trace.MARKER).write_text(json.dumps({"armed_at": at}), encoding="utf-8")

    def save(self, at: float, capture: Optional[str] = None, sidecar: Optional[bool] = None) -> None:
        """A saved file; ``capture`` writes the sidecar the save task leaves beside it, and ``sidecar``
        writes one with that capture even when it is null (a session restarted without its kernel providers)."""
        (self.dir / f"trace-{_stamp(at)}.etl").write_bytes(b"")
        if capture is not None if sidecar is None else sidecar:
            (self.dir / f"trace-{_stamp(at)}.json").write_text(json.dumps(
                {"capture": capture, "excluded": {"tcp": NETSH_EXCLUDED, "udp": ""}}), encoding="utf-8-sig")

    def query(self, path, start, end, max_events):
        self.queries.append((path.name, start, end))
        return self.xml


def _traced(rig, fake: FakeTrace) -> port_watch.PortWatch:
    return port_watch.PortWatch(port_probe.PortProbe(rig.table, NAMES.get, RANGES), rig.store,
                                read_events=lambda lookback: list(rig.events),
                                trace=port_trace.PortTrace(fake.dir, query=fake.query))


def _finding(pw, now: float, event_id: int = 4231) -> Dict:
    (found,) = [f for f in pw.current(now=now)["findings"] if f["metric"] == f"tcpip_{event_id}"]
    return found


def test_with_no_trace_armed_the_event_says_trace_not_armed_never_no_holder(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    pw = _traced(rig, fake)
    rig.events.append(_event(60, T0 - 5, 4266))
    pw.tick(_cfg(), now=T0)
    (stored,) = rig.store.events_since(T0 - 60)
    assert stored["trace"]["state"] == "not_armed"
    reason = _finding(pw, T0, 4266)["reason"]
    assert "trace not armed, so the sub-second holder is not confirmed" in reason
    assert "holders" not in stored["trace"]  # an empty holder list would read as "nobody"
    assert fake.queries == []


def test_a_trace_armed_only_after_the_event_does_not_cover_it(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    fake.arm(T0 - 1)
    fake.save(T0)
    pw = _traced(rig, fake)
    rig.events.append(_event(61, T0 - 5, 4231))
    pw.tick(_cfg(), now=T0 + 10)
    assert rig.store.events_since(T0 - 60)[0]["trace"]["state"] == "not_armed"


def test_an_armed_trace_names_the_process_that_bound_and_closed_in_the_5s_before_the_event(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    fake.arm(T0 - 3600)
    fake.save(T0 - 7200)  # an older save does not cover the event
    fake.save(T0 - 2)  # the save the event triggered
    fake.save(T0 + 600)  # a later save is not the first one after the event
    pw = _traced(rig, fake)
    rig.events.append(_event(62, T0 - 4, 4231))
    pw.tick(_cfg(), now=T0 + 30)
    assert fake.queries == [(f"trace-{_stamp(T0 - 2)}.etl", T0 - 9, T0 + 1)]  # 5 s before, 5 s after
    (stored,) = rig.store.events_since(T0 - 60)
    trace = stored["trace"]
    assert trace["state"] == "ok" and trace["events"] == 81 and not trace["truncated"]
    top = trace["holders"][0]
    assert (top["name"], top["bind"], top["close"], top["create"]) == ("burst.exe", 40, 38, 0)
    assert {h["name"]: h["total"] for h in trace["holders"]} == {"burst.exe": 78, "steady.exe": 2, "dns.exe": 1}
    found = _finding(pw, T0 + 30)
    assert "trace, 5 s before the event: burst.exe (40 binds, 38 closes)" in found["reason"]
    assert "dns.exe (1 reservations)" in found["reason"]
    assert found["trace"]["state"] == "ok"
    assert "burst.exe" in pw.current(now=T0 + 30)["block"]["last_event"]["trace_summary"]


def test_a_save_that_lands_after_the_first_read_is_read_on_the_next_and_survives_a_restart(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    fake.arm(T0 - 3600)
    pw = _traced(rig, fake)
    cfg = _cfg()
    rig.events.append(_event(63, T0 - 4, 4231))
    pw.tick(cfg, now=T0)
    assert rig.store.events_since(T0 - 60)[0]["trace"]["state"] == "pending"
    assert "save after the event not read yet" in _finding(pw, T0)["reason"]
    fake.save(T0 - 1)
    pw.tick(cfg, now=T0 + 60)
    assert rig.store.events_since(T0 - 60)[0]["trace"]["state"] == "ok"
    assert "burst.exe (40 binds" in _finding(pw, T0 + 60)["reason"]

    reborn = _traced(rig, fake)
    reborn.load(cfg, now=T0 + 120)
    reborn.tick(cfg, now=T0 + 120)
    assert reborn.current(now=T0 + 120)["block"]["last_event"]["trace"]["state"] == "ok"
    assert len(fake.queries) == 1  # a trace already read is not read again


def test_a_save_that_never_lands_reads_not_saved_after_the_wait(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    fake.arm(T0 - 3600)
    pw = _traced(rig, fake)
    cfg = _cfg(trace_wait_s=120)
    rig.events.append(_event(64, T0 - 4, 4231))
    pw.tick(cfg, now=T0)
    pw.tick(cfg, now=T0 + 60)
    assert rig.store.events_since(T0 - 60)[0]["trace"]["state"] == "pending"
    pw.tick(cfg, now=T0 + 120)
    assert rig.store.events_since(T0 - 60)[0]["trace"]["state"] == "not_saved"
    assert ("no saved trace covers the event, so the sub-second holder is not confirmed"
            in _finding(pw, T0 + 120)["reason"])


@pytest.mark.parametrize("xml,state,text", [
    (None, "failed", "could not be read, so the sub-second holder is not confirmed"),
    ("<Event", "failed", "could not be read, so the sub-second holder is not confirmed"),
    ("", "ok", "trace held no socket events in the 5 s before the event: not confirmed"),
])
def test_an_unreadable_or_empty_trace_is_not_confirmed(rig, tmp_path, xml, state, text):
    fake = FakeTrace(tmp_path, xml=xml)
    fake.arm(T0 - 3600)
    fake.save(T0)
    pw = _traced(rig, fake)
    rig.events.append(_event(65, T0 - 4, 4231))
    pw.tick(_cfg(), now=T0 + 30)
    assert rig.store.events_since(T0 - 60)[0]["trace"]["state"] == state
    assert text in _finding(pw, T0 + 30)["reason"]


def test_a_read_that_runs_out_of_time_is_timed_out_not_failed(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    fake.arm(T0 - 3600)
    fake.save(T0)

    def slow(path, start, end, max_events):
        raise port_trace.TraceReadTimeout(512)

    fake.query = slow
    pw = _traced(rig, fake)
    rig.events.append(_event(67, T0 - 4, 4231))
    pw.tick(_cfg(), now=T0 + 30)
    (stored,) = rig.store.events_since(T0 - 60)
    assert stored["trace"]["state"] == "timed_out" and stored["trace"]["timeout_s"] == 512
    assert "holders" not in stored["trace"]
    assert "reading the saved trace timed out after 512 s, so the sub-second holder is not confirmed" \
        in _finding(pw, T0 + 30)["reason"]


def test_the_read_budget_follows_the_file_size_within_its_floor_and_ceiling(tmp_path):
    def budget(size_mb: int) -> float:
        path = tmp_path / f"trace-{size_mb}.etl"
        with path.open("wb") as fh:
            fh.truncate(size_mb * 1024 * 1024)
        return port_trace.read_budget_s(path)

    assert budget(1) == 300
    assert budget(512) == 512
    assert budget(4096) == 900
    assert port_trace.read_budget_s(tmp_path / "gone.etl") == 300


def test_wevtutil_running_past_the_budget_raises_a_timeout_carrying_the_budget(tmp_path, monkeypatch):
    saved = tmp_path / "trace-20270115T080000Z.etl"
    saved.write_bytes(b"")

    def hang(cmd, **kwargs):
        assert kwargs["timeout"] == 300
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(port_trace.subprocess, "run", hang)
    with pytest.raises(port_trace.TraceReadTimeout) as caught:
        port_trace.query_etl(saved, T0 - 9, T0 - 4, 10)
    assert caught.value.seconds == 300


def test_a_trace_read_capped_at_max_events_says_so(rig, tmp_path):
    fake = FakeTrace(tmp_path)
    fake.arm(T0 - 3600)
    fake.save(T0)
    pw = _traced(rig, fake)
    rig.events.append(_event(66, T0 - 4, 4231))
    pw.tick(_cfg(trace_max_events=81), now=T0 + 30)
    assert "(first 81 events only)" in _finding(pw, T0 + 30)["reason"]


def test_trace_events_are_told_apart_by_provider_name_or_guid():
    nameless = _etw("", AFD_GUID.lower(), 1029, 7) + _etw("", TCPIP_GUID, 1001, 7)
    per_pid, total = port_trace.parse_counts(nameless)
    assert total == 1 and per_pid[7]["bind"] == 1 and per_pid[7]["close"] == 0


def test_nothing_in_the_hub_arms_the_trace_or_changes_a_machine_port_setting():
    """Arming the trace and the port settings are the owner's machine-level calls: the hub only reads."""
    forbidden = re.compile(r"logman|schtasks|ScheduledTask|\bwpr\b|xperf|tracelog|TcpTimedWaitDelay"
                           r"|set\s+dynamicport", re.IGNORECASE)
    root = Path(port_trace.__file__).resolve().parents[2]
    hits = [f"{path.relative_to(root)}:{n}" for folder in ("src/health", "app_web", "tray")
            for path in (root / folder).rglob("*.py")
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if forbidden.search(line)]
    assert hits == []


def _kernel_trace(rig, tmp_path, xml: str, capture: Optional[str] = "kernel", event_id: int = 4231,
                  sidecar: Optional[bool] = None, **cfg) -> Dict:
    fake = FakeTrace(tmp_path, xml=xml)
    fake.arm(T0 - 3600)
    fake.save(T0, capture=capture, sidecar=sidecar)
    pw = _traced(rig, fake)
    rig.events.append(_event(70, T0 - 4, event_id))
    pw.tick(_cfg(**{"trace_burst_ports": 50, **cfg}), now=T0 + 30)
    (stored,) = rig.store.events_since(T0 - 60)
    return {"trace": stored["trace"], "snapshot": stored.get("snapshot"),
            "reason": _finding(pw, T0 + 30, event_id)["reason"]}


def test_a_kernel_burst_with_no_user_mode_socket_is_attributed_to_the_nat_component(rig, tmp_path):
    xml = "".join([_etw("Microsoft-Windows-WinNat", WINNAT_GUID, 1006, 0)] * 60
                  + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1195, 0)] * 3
                  + [_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1029, 101)] * 5)
    seen = _kernel_trace(rig, tmp_path, xml)
    trace = seen["trace"]
    assert trace["finding"] == "holder" and trace["capture"] == "kernel"
    assert trace["holders"][0] == {**trace["holders"][0], "pid": None, "name": "WinNAT", "component": True,
                                   "nat_bind": 60, "allocations": 60}
    kernel = next(h for h in trace["holders"] if h["name"] == "kernel")
    assert kernel["pid"] == 0 and kernel["acquire_failed"] == 3
    assert "burst holder: WinNAT, 60 port allocations" in seen["reason"]


def test_a_user_mode_bind_seen_by_afd_and_by_the_transport_counts_once(rig, tmp_path):
    xml = "".join([_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1029, 101)] * 30
                  + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1396, 101)] * 30
                  + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 10)
    trace = _kernel_trace(rig, tmp_path, xml)["trace"]
    burst = next(h for h in trace["holders"] if h["pid"] == 101)
    assert (burst["bind"], burst["acquire"], burst["allocations"]) == (30, 30, 30)
    assert trace["allocations"] == 40 and trace["finding"] == "no_burst"


def test_a_kernel_capture_with_no_burst_says_so_with_its_readings(rig, tmp_path):
    xml = "".join([_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 12
                  + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1050, 4)] * 2
                  + [_etw("Microsoft-Windows-Host-Network-Service", HNS_GUID, 1026, 3280)])
    seen = _kernel_trace(rig, tmp_path, xml)
    assert seen["trace"]["finding"] == "no_burst" and seen["trace"]["excluded"] == {"tcp": 260, "udp": 0}
    assert ("no port allocation burst: 12 port allocations and 3 failures in all, 260 TCP ports excluded, "
            "0 UDP ports excluded, under the 50 a burst needs") in seen["reason"]
    assert next(h for h in seen["trace"]["holders"] if h["name"] == "HNS")["nat_failed"] == 1


@pytest.mark.parametrize("capture,cfg,why", [
    (None, {}, "this save captured user-mode sockets only"),
    ("kernel", {"trace_max_events": 3}, "the read was capped"),
])
def test_a_quiet_trace_that_cannot_speak_for_the_kernel_is_unknown_never_no_burst(rig, tmp_path, capture, cfg, why):
    xml = "".join([_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1029, 101)] * 3)
    seen = _kernel_trace(rig, tmp_path, xml, capture=capture, **cfg)
    assert seen["trace"]["finding"] == "unknown"
    assert f"burst holder not confirmed: {why} (3 port allocations and 0 failures in all" in seen["reason"]
    if capture is None:
        assert "excluded" not in seen["trace"] and seen["trace"]["capture"] is None


def test_allocations_spread_with_no_single_holder_are_unknown(rig, tmp_path):
    xml = "".join(_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, pid) * 30 for pid in (101, 202, 303))
    seen = _kernel_trace(rig, tmp_path, xml)
    assert seen["trace"]["finding"] == "unknown"
    assert "burst holder not confirmed: no single holder reached 50 allocations (90 port allocations" in seen["reason"]


def test_excluded_port_ranges_are_summed_from_netsh_output():
    assert port_trace.excluded_ports(NETSH_EXCLUDED) == 260
    assert port_trace.excluded_ports("The system cannot find the file specified.") == 0


@pytest.mark.parametrize("event_id,protocol,reported", [
    (4231, "tcp", "failed reservation after the event (not the trigger): dns.exe (TCP), 2 s after the event; "
                  "trigger unknown; ports in use 25 of an effective 40"),
    (4266, "udp", "failed reservation after the event (not the trigger): steady.exe (UDP), 2 times, "
                  "2 s after the event; trigger unknown; ports in use 7 of an effective 100"),
])
def test_a_failed_reservation_with_no_burst_names_its_process_protocol_and_the_ports_in_use(
        rig, tmp_path, event_id, protocol, reported):
    # The range is 50,000-50,099 and the TCP sidecar excludes 50,000-50,059 inside it: 40 usable.
    rig.table.set(tcp=_endpoints(101, 25), udp=_endpoints(101, 7))
    # Acquires after the event are read for the reservation but never counted toward a burst.
    xml = "".join([_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 12
                  + [_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4, at=T0 - 1)] * 60
                  + [_reserve_failed(303, 6)] + [_reserve_failed(202, 17)] * 2)
    seen = _kernel_trace(rig, tmp_path, xml, event_id=event_id)
    trace = seen["trace"]
    assert trace["finding"] == "no_burst" and trace["allocations"] == 12 and trace["failures"] == 0
    assert trace["reserve_failures"] == [
        {"pid": 202, "name": "steady.exe", "label": None, "component": False, "protocol": "udp", "count": 2,
         "offset_s": 2.0},
        {"pid": 303, "name": "dns.exe", "label": None, "component": False, "protocol": "tcp", "count": 1,
         "offset_s": 2.0}]
    assert seen["snapshot"][protocol]["used"] == (25 if protocol == "tcp" else 7)
    assert reported in seen["reason"]
    assert "trigger: failed port reservation" not in seen["reason"]


def test_a_failed_reservation_before_the_event_is_the_trigger_over_a_later_one(rig, tmp_path):
    # The event is at T0 - 4. The later reservation has the event's protocol and more calls.
    xml = "".join([_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 12
                  + [_reserve_failed(303, 6, at=T0 - 6)] + [_reserve_failed(202, 17)] * 2)
    seen = _kernel_trace(rig, tmp_path, xml, event_id=4266)
    assert "trigger: failed port reservation by dns.exe (TCP), 2 s before the event" in seen["reason"]
    assert "not the trigger" not in seen["reason"]


@pytest.mark.parametrize("offset_s", [0.0, -0.0, None], ids=["at-the-stamp", "rounded-to-zero", "unstamped"])
def test_a_failed_reservation_whose_order_is_not_read_is_never_the_trigger(offset_s):
    trace = {"reserve_failures": [{"name": "dns.exe", "protocol": "tcp", "count": 1, "offset_s": offset_s}]}
    text = port_rules._reservation_text(trace, "tcp")
    assert "order against the event not confirmed" in text and text.endswith("trigger unknown")
    assert "trigger: failed" not in text


def test_a_save_whose_session_restarted_without_its_kernel_providers_says_the_kernel_trace_was_lost(rig, tmp_path):
    xml = "".join([_etw("Microsoft-Windows-Winsock-AFD", AFD_GUID, 1029, 101)] * 3)
    seen = _kernel_trace(rig, tmp_path, xml, capture=None, sidecar=True)
    assert seen["trace"]["finding"] == "unknown" and seen["trace"]["kernel_lost"] is True
    assert ("burst holder not confirmed: the kernel trace was lost (the trace session restarted without its "
            "kernel providers), so this save captured user-mode sockets only") in seen["reason"]


def test_excluded_ranges_are_read_from_netsh_output_with_their_bounds():
    assert port_trace.excluded_ranges(NETSH_EXCLUDED) == [[49152, 49251], [49252, 49351], [50000, 50059]]
    assert port_trace.excluded_ranges("The system cannot find the file specified.") == []


def test_a_refused_port_reservation_is_counted_as_a_failed_reservation():
    per_pid, total = port_trace.parse_counts(_reserve_failed(303, 17))
    assert total == 1 and per_pid[303]["reserve_failed"] == 1


# --- a refused call with no burst is watch; anything unread or high stays act ---

QUIET_XML = "".join([_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 12 + [_reserve_failed(202, 17)])


def _graded(rig, monkeypatch, tmp_path, *, xml: str = QUIET_XML, udp: int = 7, capture: Optional[str] = "kernel",
            connections=None, window_udp: int = 0, later_udp: int = 0) -> Dict:
    """The health verdict after a 4266 read with a saved trace. The UDP range holds 100 ports, none excluded."""
    fake = FakeTrace(tmp_path, xml=xml)
    fake.arm(T0 - 3600)
    fake.save(T0, capture=capture)
    pw = port_watch.PortWatch(port_probe.PortProbe(connections or rig.table, NAMES.get, RANGES), rig.store,
                              read_events=lambda lookback: list(rig.events),
                              trace=port_trace.PortTrace(fake.dir, query=fake.query))
    monkeypatch.setattr(port_watch, "WATCH", pw)
    cfg = _cfg(trace_burst_ports=50)
    if window_udp:
        for at, count in ((T0 - 30, 0), (T0 - 20, window_udp)):
            rig.table.set(udp=_endpoints(101, count))
            pw.record_window(cfg["ports"], now=at)
    rig.table.set(udp=_endpoints(101, udp))
    rig.events.append(_event(90, T0 - 4, 4266))
    pw.tick(cfg, now=T0 + 30)
    if later_udp:
        rig.table.set(udp=_endpoints(101, later_udp))
        pw.tick(cfg, now=T0 + 90)
    verdict = watch.WATCH.refresh_alerts(now=T0 + 90)
    (found,) = [f for f in verdict["findings"] if f["metric"] == "tcpip_4266"]
    return {"verdict": verdict, "finding": found}


def test_a_4266_with_no_burst_and_low_usage_is_watch_and_names_the_trigger(rig, monkeypatch, tmp_path):
    before = "".join([_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 12
                     + [_reserve_failed(202, 17, at=T0 - 6)])
    seen = _graded(rig, monkeypatch, tmp_path, xml=before)
    assert seen["finding"]["level"] == "watch" and seen["finding"]["process"] == "steady.exe"
    assert seen["finding"]["fix"] is None
    assert "trigger: failed port reservation by steady.exe (UDP)" in seen["finding"]["reason"]
    assert seen["verdict"]["verdict"] == "watch"
    assert watch.WATCH.current(now=T0 + 90)["alerts"] == []  # no act alert is raised


def test_a_quiet_4266_with_only_a_later_reservation_names_no_process(rig, monkeypatch, tmp_path):
    seen = _graded(rig, monkeypatch, tmp_path)
    assert seen["finding"]["level"] == "watch" and seen["finding"]["process"] is None
    reason = seen["finding"]["reason"]
    assert reason.startswith("a port allocation was refused (trigger unknown), range not full")
    assert "failed reservation after the event (not the trigger): steady.exe (UDP)" in reason


@pytest.mark.parametrize("case", [
    {"udp": 10},  # usage at the quiet line
    {"later_udp": 30},  # usage rising after the event
    {"window_udp": 15},  # a short peak over the line that had drained by the snapshot
    {"window_udp": 40},  # a burst the window confirmed
    {"xml": "".join([_etw("Microsoft-Windows-TCPIP", TCPIP_GUID, 1191, 4)] * 60)},  # a traced burst holder
    {"capture": None},  # no kernel capture, so no burst was not shown
], ids=["high", "rising", "window-peak", "window-burst", "trace-burst", "no-kernel"])
def test_a_4266_with_a_burst_high_usage_or_an_unread_reading_stays_act(rig, monkeypatch, tmp_path, case):
    seen = _graded(rig, monkeypatch, tmp_path, **case)
    assert seen["finding"]["level"] == "act" and seen["verdict"]["verdict"] == "act"


def test_a_4266_whose_snapshot_could_not_read_its_table_stays_act(rig, monkeypatch, tmp_path):
    def udp_denied(protocol):
        if protocol == "udp":
            raise psutil.AccessDenied()
        return rig.table(protocol)

    seen = _graded(rig, monkeypatch, tmp_path, connections=udp_denied)
    assert seen["finding"]["level"] == "act" and seen["verdict"]["verdict"] == "act"


# --- the grade is held while the trace is read ---


def _held_rig(rig, monkeypatch, tmp_path, *, udp: int = 7, xml: Optional[str] = QUIET_XML, saved: bool = False):
    """A 4266 at ``T0 - 4`` to be read with the trace armed; unless ``saved``, the save lands when the test says."""
    fake = FakeTrace(tmp_path, xml=xml)
    fake.arm(T0 - 3600)
    if saved:
        fake.save(T0, capture="kernel")
    pw = _traced(rig, fake)
    monkeypatch.setattr(port_watch, "WATCH", pw)
    rig.table.set(udp=_endpoints(101, udp))
    rig.events.append(_event(95, T0 - 4, 4266))
    return fake, pw, _cfg(trace_burst_ports=50)


def test_a_pending_trace_holds_the_alert_then_a_no_burst_read_keeps_it_watch(rig, monkeypatch, tmp_path):
    fake, pw, cfg = _held_rig(rig, monkeypatch, tmp_path)
    pw.tick(cfg, now=T0 + 30)
    held = watch.WATCH.refresh_alerts(now=T0 + 30)
    assert held["verdict"] == "watch" and watch.WATCH.current(now=T0 + 30)["alerts"] == []
    assert "not graded yet, waiting for the trace read" in _finding(pw, T0 + 30, 4266)["reason"]

    fake.save(T0, capture="kernel")
    pw.tick(cfg, now=T0 + 100)
    read = watch.WATCH.refresh_alerts(now=T0 + 100)
    assert read["verdict"] == "watch" and watch.WATCH.current(now=T0 + 100)["alerts"] == []
    assert _finding(pw, T0 + 100, 4266)["reason"].startswith(
        "a port allocation was refused (trigger unknown), range not full (Windows logged ")


def test_the_grade_holds_while_the_scan_runs_and_not_past_the_bound(rig, monkeypatch, tmp_path):
    fake, pw, cfg = _held_rig(rig, monkeypatch, tmp_path, saved=True)
    seen = {}

    def slow_scan(path, start, end, max_events):
        seen["during"] = _finding(pw, T0 + 200, 4266)["level"]
        seen["past_bound"] = _finding(pw, T0 - 4 + cfg["ports"]["trace_hold_s"], 4266)["level"]
        return fake.xml

    fake.query = slow_scan
    pw = _traced(rig, fake)
    pw.tick(cfg, now=T0 + 30)
    assert seen == {"during": "watch", "past_bound": "act"}


def test_a_save_that_never_lands_alerts_once_the_hold_ends(rig, monkeypatch, tmp_path):
    _, pw, cfg = _held_rig(rig, monkeypatch, tmp_path)
    pw.tick(cfg, now=T0 + 30)
    pw.tick(cfg, now=T0 + 420)
    verdict = watch.WATCH.refresh_alerts(now=T0 + 420)
    assert verdict["verdict"] == "act" and [a["kind"] for a in watch.WATCH.current(now=T0 + 420)["alerts"]] == ["act"]


@pytest.mark.parametrize("udp", [10, 90], ids=["at-quiet-line", "high"])
def test_a_pending_trace_never_holds_high_usage(rig, monkeypatch, tmp_path, udp):
    _, pw, cfg = _held_rig(rig, monkeypatch, tmp_path, udp=udp)
    pw.tick(cfg, now=T0 + 30)
    assert _finding(pw, T0 + 30, 4266)["level"] == "act"


def test_a_saved_trace_that_could_not_be_read_alerts(rig, monkeypatch, tmp_path):
    _, pw, cfg = _held_rig(rig, monkeypatch, tmp_path, xml=None, saved=True)
    pw.tick(cfg, now=T0 + 30)
    found = _finding(pw, T0 + 30, 4266)
    assert found["level"] == "act" and found["trace"]["state"] == "failed"
