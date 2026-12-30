"""The stuck, runaway and orphaned flags: what raises each one and the near miss that must not."""

from __future__ import annotations

import copy

import pytest

from src.health import settings
from src.health.processes import process_flags, process_history
from src.health.processes.process_flags import Context
from src.health.processes.process_history import Reading, View

NOW = 1_000_000.0
STEP = 600.0
STARTED = NOW - 86_400.0
WINDOWS = Context(True, services=frozenset(), responding={}, listening=frozenset())


def _row(pid=7, *, memory=2000.0, parent="running", owner="non-fleet", started=STARTED, name="tool.exe", ppid=4, handles=50):
    return {"pid": pid, "ppid": ppid, "name": name, "entry": None, "started_at": started, "memory_mb": memory,
            "handles": handles, "owner": {"class": owner, "parent": parent}}


def _series(*, cpu_per_step=0.0, mb_per_step=0.0, memory=2000.0, responding=None, count=8):
    return [Reading(NOW - (count - 1 - i) * STEP, 10.0 + i * cpu_per_step, memory + i * mb_per_step, responding)
            for i in range(count)]


def _judge(rows, series=None, ctx=WINDOWS, *, view=None, now=NOW):
    listing = {"state": "ok", "reason": None, "processes": rows}
    readings = {(rows[0]["pid"], rows[0]["started_at"]): series if series is not None else _series(cpu_per_step=5.0)}
    view = view or View(NOW - 7 * STEP, NOW, readings)
    return process_flags.evaluate(listing, view, ctx, copy.deepcopy(settings.DEFAULTS), now)


def _raised(out):
    return {flag["check"]: flag for row in out["flagged"] for flag in row["flags"]}


# ------------------------------------------------------------------ stuck


def test_a_window_hung_at_every_reading_is_stuck_and_a_moment_of_it_is_not():
    hung = Context(True, frozenset(), {7: False}, frozenset())
    flag = _raised(_judge([_row()], _series(cpu_per_step=5.0, responding=False), hung))["not_responding"]
    assert flag["kind"] == "stuck" and flag["readings"] == {"minutes": 70} and "70 min" in flag["reason"]
    assert not _raised(_judge([_row()], _series(cpu_per_step=5.0, responding=True), hung))
    answers_again = Context(True, frozenset(), {7: True}, frozenset())
    assert not _raised(_judge([_row()], _series(cpu_per_step=5.0, responding=False), answers_again))


def test_no_cpu_while_holding_memory_with_nothing_to_wait_for_is_stuck():
    flag = _raised(_judge([_row()], _series()))["no_progress"]
    assert flag["kind"] == "stuck"
    assert flag["readings"] == {"minutes": 60, "cpu_s": 0.0, "memory_mb": 2000.0, "handles": 50}
    assert "2,000 MB" in flag["reason"] and "60 min" in flag["reason"]


@pytest.mark.parametrize("case", ["listens", "service", "window", "child", "small", "os", "ticks", "young"])
def test_an_idle_but_healthy_process_is_not_stuck(case):
    rows, series, services, responding, listening = [_row()], _series(), (), {}, ()
    if case == "listens":
        listening = (7,)
    elif case == "service":
        services = (7,)
    elif case == "window":
        responding = {7: True}
    elif case == "child":
        rows.append(_row(8, ppid=7, memory=1.0))
    elif case == "small":
        rows = [_row(memory=100.0)]
    elif case == "os":
        rows = [_row(name="explorer.exe")]
    elif case == "ticks":
        series = _series(cpu_per_step=0.05)
    else:
        series = _series(count=3)
    view = View(NOW - 7 * STEP, NOW, {(7, STARTED): series})
    out = _judge(rows, ctx=Context(True, services, responding, listening), view=view)
    assert out["checks"]["no_progress"]["state"] == "ok" and not out["flagged"]


# ------------------------------------------------------------------ runaway


def test_a_core_kept_busy_at_every_reading_is_runaway_and_one_pause_is_not():
    flag = _raised(_judge([_row()], _series(cpu_per_step=STEP)))["runaway_cpu"]
    assert flag["kind"] == "runaway"
    assert flag["readings"] == {"minutes": 60, "core_percent": 100.0, "lowest_core_percent": 100.0}
    paused = _series(cpu_per_step=STEP)
    paused[4:] = [r._replace(cpu_time_s=r.cpu_time_s - 0.5 * STEP) for r in paused[4:]]
    assert not _raised(_judge([_row()], paused))


def test_steady_memory_growth_is_runaway_and_one_model_load_is_not():
    flag = _raised(_judge([_row()], _series(cpu_per_step=5.0, mb_per_step=100.0)))["runaway_memory"]
    assert flag["readings"]["mb_per_hour"] == 600.0 and flag["readings"]["memory_mb"] == 2700.0
    loaded = [r._replace(memory_mb=r.memory_mb + (20_000.0 if i > 3 else 0.0))
              for i, r in enumerate(_series(cpu_per_step=5.0))]
    assert not _raised(_judge([_row()], loaded))
    assert not _raised(_judge([_row()], _series(cpu_per_step=5.0, mb_per_step=20.0)))


# ------------------------------------------------------------------ orphaned


def test_a_leftover_whose_parent_is_gone_is_orphaned():
    out = _judge([_row(parent="gone", owner="unknown", ppid=99)])
    flag = _raised(out)["orphaned"]
    assert flag["readings"] == {"parent": "gone", "ppid": 99, "service": False, "age_minutes": 1440}
    assert out["flagged"][0]["report_only"] is False


@pytest.mark.parametrize("row,ctx", [
    (_row(parent="gone"), Context(True, frozenset({7}), {}, frozenset())),  # a Windows service
    (_row(parent="gone"), Context(True, frozenset(), {7: True}, frozenset())),  # an app someone has open
    (_row(parent="gone", name="winlogon.exe"), WINDOWS),
    (_row(parent="gone", started=NOW - 60.0), WINDOWS),
    (_row(parent="running"), WINDOWS),
])
def test_a_service_an_open_app_and_a_fresh_process_are_not_orphaned(row, ctx):
    out = _judge([row], ctx=ctx)
    assert out["checks"]["orphaned"]["state"] == "ok" and not out["flagged"]


def test_a_parent_that_could_not_be_read_is_counted_not_flagged():
    out = _judge([_row(parent="unknown")])
    assert not out["flagged"] and out["checks"]["orphaned"]["not_judged"] == 1


def test_a_fleet_process_is_flagged_for_the_report_only():
    assert _judge([_row(parent="gone", owner="fleet")])["flagged"][0]["report_only"] is True


# ------------------------------------------------------------------ what could not be checked


@pytest.mark.parametrize("ctx,blind", [
    (Context(True, None, {}, frozenset()), {"no_progress", "orphaned"}),
    (Context(True, frozenset(), None, frozenset()), {"not_responding", "no_progress", "orphaned"}),
    (Context(True, frozenset(), {}, None), {"no_progress"}),
])
def test_a_context_read_that_failed_makes_its_checks_unknown_and_flags_nothing_from_them(ctx, blind):
    out = _judge([_row(parent="gone")], _series(), ctx)
    assert {n for n, c in out["checks"].items() if c["state"] == "unknown"} == blind
    assert out["state"] == "unknown" and not blind & set(_raised(out))
    assert "could not be read" in out["checks"]["no_progress"]["reason"]


@pytest.mark.parametrize("view,now,reason", [
    (View(None, None, {}), NOW, "no process reading yet"),
    (View(NOW - STEP, NOW, {}), NOW, "watched for 10 of the 60 min"),
    (View(NOW - 7 * STEP, NOW, {}), NOW + 7200.0, "the last process reading is 120 min old"),
])
def test_a_history_too_short_or_too_old_is_unknown_not_clear(view, now, reason):
    out = _judge([_row()], view=view, now=now)
    assert out["checks"]["runaway_cpu"]["state"] == "unknown" and reason in out["checks"]["runaway_cpu"]["reason"]
    assert out["checks"]["orphaned"]["state"] == "ok"


def test_an_unreadable_process_table_flags_nothing_and_says_so():
    listing = {"processes": None, "reason": "the process table could not be read: OSError"}
    out = process_flags.evaluate(listing, View(None, None, {}), WINDOWS, settings.DEFAULTS, NOW)
    assert out["state"] == "unknown" and out["flagged"] is None
    assert {c["state"] for c in out["checks"].values()} == {"unknown"}


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_off_windows_only_the_runaway_checks_answer(monkeypatch, platform):
    monkeypatch.setattr("src.health.probes.win_context.sys.platform", platform)
    out = _judge([_row(parent="gone")], _series(cpu_per_step=STEP), process_flags.read_context())
    assert {n for n, c in out["checks"].items() if c["state"] == "unsupported"} == {
        "not_responding", "no_progress", "orphaned"}
    assert set(_raised(out)) == {"runaway_cpu"} and out["state"] == "ok"


# ------------------------------------------------------------------ the history


class _Feed:
    def __init__(self):
        self.now, self.rows, self.windows = 0.0, [], {}
        self.history = process_history.ProcessHistory(self.read, lambda: self.windows, lambda: self.now)

    def read(self, commands):
        assert commands is False
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows

    def tick(self, after=STEP):
        self.now += after
        self.history.record(settings.DEFAULTS)
        return self.history.view()


def _table_row(pid, started, cpu):
    return {"pid": pid, "started_at": started, "cpu_time_s": cpu, "memory_mb": 5.0}


def test_a_reused_pid_starts_a_new_series_and_an_exited_process_drops_out():
    feed = _Feed()
    feed.rows, feed.windows = [_table_row(7, 1.0, 1.0), _table_row(8, 1.0, 1.0)], {7: False}
    assert feed.tick().readings[(7, 1.0)][0].responding is False
    feed.rows = [_table_row(7, 500.0, 0.1)]
    view = feed.tick()
    assert list(view.readings) == [(7, 500.0)] and len(view.readings[(7, 500.0)]) == 1
    assert view.since == STEP and view.latest == 2 * STEP


def test_the_history_is_bounded_by_the_longest_window_and_restarts_after_a_gap():
    feed = _Feed()
    feed.rows = [_table_row(7, 1.0, 1.0)]
    for _ in range(60):
        view = feed.tick()
    kept = view.readings[(7, 1.0)]
    assert 6 * 3600 <= kept[-1].ts - kept[0].ts <= 6 * 3600 + 2 * STEP
    view = feed.tick(after=4 * STEP)
    assert view.since == view.latest and len(view.readings[(7, 1.0)]) == 1


def test_a_table_that_cannot_be_read_leaves_the_history_to_go_stale():
    feed = _Feed()
    feed.rows = [_table_row(7, 1.0, 1.0)]
    feed.tick()
    feed.rows = OSError("0xC0000001")
    view = feed.tick()
    assert view.latest == STEP and len(view.readings[(7, 1.0)]) == 1
