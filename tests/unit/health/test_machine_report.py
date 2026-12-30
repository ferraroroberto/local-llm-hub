"""The resource report's sections (src/health/processes/machine_report.py)."""

from __future__ import annotations

import copy

import pytest

from src.health.processes import machine_report

HEALTH = {
    "fresh": True, "verdict": "ok", "reason": "No leak or pressure found", "sampled_at": 1.0,
    "coverage": {"performance": "ok", "processes": "ok"},
    "system": {"commit_gb": 40.0, "commit_limit_gb": 100.0, "commit_percent": 40.0, "paged_pool_mb": 900,
               "paged_pool_percent": 1.0, "nonpaged_pool_mb": 800, "nonpaged_pool_percent": 0.9},
    "offenders": {"handles": [{"name": "a.exe", "pid": 7, "value": 9, "rate_per_hour": None}]},
}
RESOURCES = {
    "fresh": True, "sampled_at": 2.0, "drives_state": "ok",
    "ram": {"state": "ok", "free_percent": 40.0, "free_gb": 25.0}, "cpu": {"state": "ok", "percent": 12.0},
    "drives": [{"drive": "C:", "free_state": "ok", "free_gb": 300.0, "total_gb": 900.0}],
}
SECTIONS = ("ram", "cpu", "commit", "kernel_pools", "drives", "offenders")


def _build(health=(), resources=()):
    return machine_report.build({**copy.deepcopy(HEALTH), **dict(health)}, {**copy.deepcopy(RESOURCES), **dict(resources)})


def test_a_full_reading_is_ok_in_every_section():
    out = _build()
    assert {out[s]["state"] for s in SECTIONS} == {"ok"}
    assert out["cpu"]["percent"] == 12.0 and out["commit"]["commit_percent"] == 40.0
    assert out["drives"]["volumes"][0]["free_gb"] == 300.0


@pytest.mark.parametrize("health,resources,blind", [
    ({"fresh": False}, {}, ("commit", "kernel_pools", "offenders")),
    ({"coverage": {"performance": "failed", "processes": "failed"}}, {}, ("commit", "kernel_pools", "offenders")),
    ({}, {"fresh": False}, ("ram", "cpu", "drives")),
    ({}, {"ram": {"state": "unknown"}, "cpu": None, "drives_state": "unknown", "drives": []}, ("ram", "cpu", "drives")),
])
def test_a_stale_or_failed_reading_is_unknown_and_gives_no_value(health, resources, blind):
    out = _build(health, resources)
    for section in SECTIONS:
        assert out[section]["state"] == ("unknown" if section in blind else "ok")
    for section in blind:
        assert not any(v for k, v in out[section].items() if k != "state")


def test_one_unread_drive_makes_the_drives_unknown_and_keeps_the_others():
    drives = [*RESOURCES["drives"], {"drive": "E:", "free_state": "unknown", "free_gb": None, "total_gb": None}]
    out = _build(resources={"drives": drives})["drives"]
    assert out["state"] == "unknown" and [v["state"] for v in out["volumes"]] == ["ok", "unknown"]


def test_a_counter_the_platform_does_not_have_says_so():
    assert _build({"coverage": {"performance": "unsupported", "processes": "ok"}})["commit"] == {"state": "unsupported"}
