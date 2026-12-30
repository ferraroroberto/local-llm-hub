"""Sustained CPU and every drive's free space in the health verdict."""

from __future__ import annotations

from collections import namedtuple

import pytest

from src.health import settings, watch
from src.health.resources import resource_probe, resource_watch
from src.health.resources import resource_rules as rules
from src.health.resources.resource_store import ResourceStore
from tests.unit.health.test_resource_watch import T0, _cfg, _drive, _sample

CPU = settings.DEFAULTS["resource"]["cpu_load"]
WATCH_N, ACT_N = CPU["watch_sustain_samples"], CPU["act_sustain_samples"]


def _cpu_state(percents):
    history = [_sample(i, cpu=p) for i, p in enumerate(percents)]
    return {c["key"]: c["state"] for c in rules.evaluate(history, settings.DEFAULTS["resource"])}["cpu_load"]


def test_cpu_counts_only_when_it_is_sustained():
    assert _cpu_state([100.0] * (WATCH_N - 1)) == "ok"
    assert _cpu_state([100.0] * WATCH_N) == "watch"
    assert _cpu_state([100.0] * ACT_N) == "alert"
    assert _cpu_state([92.0] * ACT_N) == "watch"  # past the watch line, never past the act line
    assert _cpu_state([100.0] * (ACT_N - 1) + [20.0]) == "ok"


def test_unread_cpu_is_unknown_and_a_gap_breaks_the_run():
    assert _cpu_state([100.0] * ACT_N + [None]) == "unknown"
    assert _cpu_state([100.0] * 5 + [None] + [100.0] * (WATCH_N - 1)) == "ok"


class _Probe:
    """Plays back samples, one per tick."""

    def __init__(self):
        self.i, self.kw = 0, {}

    def prime(self):
        pass

    def sample(self):
        self.i += 1
        return _sample(self.i, **self.kw)


@pytest.fixture
def machine(tmp_path, monkeypatch):
    sent = []
    probe = _Probe()
    w = resource_watch.ResourceWatch(probe, ResourceStore(tmp_path / "r.sqlite3"),
                                     lambda text, cfg: (sent.append(text) or True, None))
    monkeypatch.setattr(resource_watch, "WATCH", w)
    health = watch.HealthWatch()

    def run(minutes, **kw):
        probe.kw = kw
        for _ in range(minutes):
            w.tick(_cfg())
            verdict = health.refresh_alerts(now=T0 + probe.i * 60.0)
        return verdict

    return run, sent


def test_pinned_cpu_alerts_once_per_episode_in_the_verdict_and_sends_no_message(machine):
    run, sent = machine
    verdict = run(ACT_N + 10, cpu=100.0)
    (finding,) = [f for f in verdict["findings"] if f["metric"] == "cpu_percent"]
    assert (finding["level"], finding["value"]) == ("act", 100.0)
    verdict = run(5, cpu=10.0)
    assert not any(f["metric"] == "cpu_percent" for f in verdict["findings"])
    assert [a["kind"] for a in verdict["alerts"]] == ["act", "cleared"]
    assert sent == []


def test_a_full_data_drive_is_an_act_finding_and_alerts_once_per_episode(machine):
    run, _sent = machine
    verdict = run(6, drives={"C:": _drive(), "E:": _drive(free_gb=3.0)})
    (finding,) = [f for f in verdict["findings"] if f["metric"] == "disk_free"]
    assert finding["level"] == "act" and finding["reason"].startswith("E:")
    verdict = run(2, drives={"C:": _drive(), "E:": _drive()})
    assert [a["kind"] for a in verdict["alerts"]] == ["act", "cleared"]


@pytest.mark.parametrize("sample", [
    {"drives": {"E:": _drive(free="unknown")}}, {"drives": {}, "drives_state": "unknown"}])
def test_an_unread_drive_is_an_unknown_finding(machine, sample):
    run, _sent = machine
    assert [f["level"] for f in run(3, **sample)["findings"] if f["metric"] == "disk_free"] == ["unknown"]


Times = namedtuple("Times", "user system idle iowait guest", defaults=(0.0, 0.0))


def test_the_probe_reads_cpu_between_two_samples(monkeypatch):
    readings = [Times(100, 0, 900), Times(160, 15, 925), Times(160, 15, 925), OSError("no counters"), Times(170, 15, 935)]

    def cpu_times():
        reading = readings.pop(0)
        if isinstance(reading, OSError):
            raise reading
        return reading

    monkeypatch.setattr(resource_probe.psutil, "cpu_times", cpu_times)
    probe = resource_probe.ResourceProbe()
    assert [probe._cpu() for _ in range(5)] == [
        {"state": "unknown"}, {"state": "ok", "percent": 75.0}, {"state": "unknown"}, {"state": "unknown"},
        {"state": "unknown"}]


def test_guest_time_is_not_counted_twice(monkeypatch):
    readings = [Times(0, 0, 0), Times(50, 0, 40, 10, 50)]
    monkeypatch.setattr(resource_probe.psutil, "cpu_times", lambda: readings.pop(0))
    probe = resource_probe.ResourceProbe()
    probe._cpu()
    assert probe._cpu() == {"state": "ok", "percent": 50.0}
