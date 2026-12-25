"""Unit tests for code_usage's built-summary snapshots.

A summary build walks every live usage record, so no read may wait for one. The
snapshot's own semantics (single flight, ageing) belong to the fleet-helpers
package; these pin how the hub keys and fills it.
"""

from __future__ import annotations

import asyncio

import pytest

from src.usage import code_usage


@pytest.fixture
def builds(monkeypatch):
    """Replace the real build with a counter; each build is distinguishable."""
    calls: list = []

    def fake_get_summary(period, vendor):
        calls.append((period, vendor))
        return {"period": period, "vendor": vendor, "build": len(calls)}

    monkeypatch.setattr(code_usage, "get_summary", fake_get_summary)
    return calls


async def _settled(snapshot):
    """Wait for the refresh a read left running behind it."""
    if snapshot._background is not None:
        await snapshot._background


def test_first_read_is_unknown_and_builds_behind(builds):
    async def scenario():
        snapshot = code_usage.summary_snapshot("today", "all")
        first = await snapshot.read()
        assert (first.value, first.state) == (None, "unknown")
        await _settled(snapshot)
        return await snapshot.read()

    second = asyncio.run(scenario())
    assert second.state == "current"
    assert second.value == {"period": "today", "vendor": "all", "build": 1}


def test_an_old_summary_is_answered_with_its_age_while_it_rebuilds(builds):
    async def scenario():
        snapshot = code_usage.summary_snapshot("today", "all")
        await snapshot.warm()
        snapshot._built -= 3600
        snapshot._attempted -= 3600
        old = await snapshot.read()
        await _settled(snapshot)
        return old, snapshot.peek()

    old, rebuilt = asyncio.run(scenario())
    assert old.state == "stale" and old.age_seconds >= 3600
    assert old.value["build"] == 1
    assert rebuilt.state == "current" and rebuilt.value["build"] == 2


def test_one_snapshot_per_normalised_key(builds):
    same = code_usage.summary_snapshot("bogus", "bogus")
    assert same is code_usage.summary_snapshot("today", "all")
    assert same is not code_usage.summary_snapshot("week", "all")
    assert same is not code_usage.summary_snapshot("today", "claude")


def test_prewarm_fills_the_key_the_tab_opens_with(builds, monkeypatch):
    monkeypatch.setattr(code_usage, "_prewarm_enabled", True)
    asyncio.run(code_usage.prewarm_default_summary())

    assert builds == [("today", "all")]
    assert code_usage.summary_snapshot("today", "all").peek().state == "current"


def test_prewarm_is_off_under_the_test_reset(builds):
    asyncio.run(code_usage.prewarm_default_summary())
    assert builds == []


def test_a_failed_build_stays_unknown_and_names_the_failure(monkeypatch):
    def boom(period, vendor):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(code_usage, "get_summary", boom)
    snapshot = code_usage.summary_snapshot("today", "all")
    asyncio.run(snapshot.warm())

    reading = snapshot.peek()
    assert (reading.value, reading.state, reading.error) == (None, "unknown", "RuntimeError")
