"""Peer stats are answered from memory with their age, never behind SSH."""

from __future__ import annotations

import asyncio
import threading

import pytest

from src.fleet import remote_stats
from src.host_profile import HostProfile

_PEER = HostProfile(
    id="peer", platform="linux", enabled=[], address="10.0.0.9", ssh_user="pilot",
)


@pytest.fixture
def ssh(monkeypatch):
    """A stand-in for the SSH read: ``out`` is what it returns, and it blocks
    while ``gate`` is cleared."""

    class _Ssh:
        out = "uptime 1\n"
        calls = 0
        gate = threading.Event()

    _Ssh.gate.set()

    def run(host, command):
        _Ssh.calls += 1
        _Ssh.gate.wait(5)
        return _Ssh.out

    monkeypatch.setattr(remote_stats, "_run_ssh", run)
    return _Ssh


async def _settle():
    """Wait for the refresh running behind the last reply."""
    await remote_stats._stats_snapshots[_PEER.id]._background


def test_first_read_answers_unknown_without_waiting_for_ssh(ssh):
    async def scenario():
        ssh.gate.clear()
        first = await asyncio.wait_for(remote_stats.collect(_PEER), 1)
        ssh.gate.set()
        await _settle()
        return first, await remote_stats.collect(_PEER)

    first, later = asyncio.run(scenario())
    assert (first.state, first.value) == ("unknown", None)
    assert later.state == "current"
    assert later.value["uptime_seconds"] == 1
    assert ssh.calls == 1


def test_expired_reading_is_answered_with_its_age_and_refreshed_behind(ssh):
    async def scenario():
        await remote_stats.collect(_PEER)
        await _settle()
        snapshot = remote_stats._stats_snapshots[_PEER.id]
        snapshot._built -= 600
        snapshot._attempted -= 600
        ssh.out = "uptime 2\n"
        old = await remote_stats.collect(_PEER)
        await _settle()
        return old, await remote_stats.collect(_PEER)

    old, new = asyncio.run(scenario())
    assert (old.state, old.value["uptime_seconds"]) == ("stale", 1)
    assert old.age_seconds >= 600
    assert (new.state, new.value["uptime_seconds"]) == ("current", 2)


def test_peer_that_never_answered_stays_unknown(ssh):
    ssh.out = None

    async def scenario():
        await remote_stats.collect(_PEER)
        await _settle()
        return await remote_stats.collect(_PEER)

    reading = asyncio.run(scenario())
    assert (reading.state, reading.value) == ("unknown", None)
    assert reading.error


def test_startup_fill_reads_every_probed_peer(ssh, monkeypatch):
    off = HostProfile(
        id="off", platform="linux", enabled=[], address="10.0.0.8", ssh_user="pilot",
        dormant=True,
    )
    monkeypatch.setattr(remote_stats, "all_hosts", lambda: [_PEER, off])
    monkeypatch.setattr(remote_stats, "_prewarm_enabled", True)

    async def scenario():
        await remote_stats.prewarm_stats()
        return await remote_stats.collect(_PEER)

    assert asyncio.run(scenario()).state == "current"
    assert list(remote_stats._stats_snapshots) == [_PEER.id]
