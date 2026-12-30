"""The process list and its table reader (src/health/processes)."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from src.health.processes import process_list, process_table


def _row(pid, *, cpu=0.0, args=("tool",), exe="C:/tools/tool.exe", name="tool.exe", ppid=4, **over):
    return {"pid": pid, "ppid": ppid, "name": name, "started_at": 100.0, "memory_mb": 5.0, "handles": 9,
            "threads": 2, "cpu_time_s": cpu, "exe": exe, "args": list(args) if args else None, **over}


SYSTEM = _row(4, name="System", ppid=0, exe=None, args=None, started_at=0.0)


class _Table:
    """Successive readings of a fake process table, on a fake clock."""

    def __init__(self, *readings):
        self.readings, self.now, self.commands, self.slept = list(readings), 0.0, [], []

    def read(self, commands):
        self.commands.append(commands)
        reading = self.readings.pop(0)
        if isinstance(reading, Exception):
            raise reading
        return [dict(r) for r in reading]

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def build(self):
        return process_list.ProcessList(self.read, lambda _pid: None, lambda: self.now, self.sleep)


@pytest.fixture(autouse=True)
def _four_cores(monkeypatch):
    monkeypatch.setattr(process_list.os, "cpu_count", lambda: 4)


def _by_pid(out):
    return {p["pid"]: p for p in out["processes"]}


def test_cpu_is_the_share_of_the_whole_machine_between_two_readings():
    table = _Table([SYSTEM, _row(7, cpu=10.0)], [SYSTEM, _row(7, cpu=11.0)], [SYSTEM, _row(7, cpu=31.0)])
    listing = table.build()
    assert _by_pid(listing.build())[7]["cpu_percent"] == 25.0  # one of four cores for one second
    assert table.commands == [False, True] and table.slept == [1.0]
    table.now += 10.0
    assert _by_pid(listing.build())[7]["cpu_percent"] == 50.0  # 20 s of CPU in 10 s, no second reading needed
    assert table.commands == [False, True, True] and table.slept == [1.0]


def test_a_reading_too_old_for_a_window_is_taken_again():
    table = _Table(*([[SYSTEM]] * 4))
    listing = table.build()
    listing.build()
    table.now += 600.0
    listing.build()
    assert table.commands == [False, True, False, True]


def test_a_process_that_reuses_a_pid_has_no_cpu_reading_and_says_so():
    table = _Table([SYSTEM, _row(7, cpu=500.0)], [SYSTEM, _row(7, cpu=0.1, started_at=200.0)])
    row = _by_pid(table.build().build())[7]
    assert row["cpu_percent"] is None and row["unread"] == ["cpu_percent"]


def test_every_field_that_could_not_be_read_is_null_and_named():
    blind = _row(7, exe=None, args=None, handles=None, memory_mb=None, cpu=None)
    out = _Table([SYSTEM, blind], [SYSTEM, blind]).build().build()
    row = _by_pid(out)[7]
    assert row["unread"] == ["memory_mb", "handles", "cpu_percent", "path", "command_line", "owner"]
    assert row["handles"] is None and row["owner"]["class"] == "unknown"
    assert out["unread"]["owner"] == 1 and out["owners"] == {"non-fleet": 1, "unknown": 1}


def test_an_unreadable_table_is_unknown_never_an_empty_list():
    out = _Table(OSError("0xC0000001")).build().build()
    assert out["state"] == "unknown" and out["processes"] is None and out["count"] is None
    assert "OSError" in out["reason"]


def test_no_path_argument_or_command_line_leaves_the_hub():
    secret = _row(7, name="python.exe", exe="C:/private/python.exe",
                  args=["C:/private/python.exe", "C:/private/job.py", "--token=hunter2"])
    out = _Table([SYSTEM, secret], [SYSTEM, secret]).build().build()
    assert _by_pid(out)[7]["entry"] == "job.py"
    text = json.dumps(out)
    assert "hunter2" not in text and "private" not in text


# ------------------------------------------------------------------ the reader


def _native(*tables):
    left = list(tables)
    return SimpleNamespace(available=lambda: True, process_table=lambda: left.pop(0))


def _native_row(pid, start, name="python.exe"):
    return {"pid": pid, "ppid": 4, "name": name, "create_time": start, "threads": 3, "handles": 40,
            "private_bytes": 2 * 1024 ** 2, "cpu_time_s": 1.5, "read_bytes": 10, "write_bytes": 20}


def test_win32_drops_the_command_line_of_a_pid_that_changed_hands_during_the_read(monkeypatch):
    kept, reused = _native_row(7, 116_444_736_010_000_000), _native_row(8, 116_444_736_010_000_000)
    monkeypatch.setattr(process_table, "win_probe", _native(
        [_native_row(0, 0, "System Idle Process"), kept, reused], [kept, _native_row(8, 116_444_736_990_000_000)]))
    monkeypatch.setattr(process_table, "_path_and_command", lambda pid: ("C:/py.exe", ["py", str(pid)]))
    rows = {r["pid"]: r for r in process_table.read_rows()}
    assert set(rows) == {7, 8}
    assert rows[7]["args"] == ["py", "7"] and rows[7]["started_at"] == 1.0 and rows[7]["memory_mb"] == 2.0
    assert rows[8]["args"] is None and rows[8]["exe"] is None


def test_win32_keeps_the_path_of_a_process_whose_command_line_is_refused(monkeypatch):
    def refused():
        raise psutil.AccessDenied(7)

    monkeypatch.setattr(process_table.psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: "C:/svc/agent.exe", cmdline=refused))
    assert process_table._path_and_command(7) == ("C:/svc/agent.exe", None)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_posix_reads_through_psutil_and_keeps_refused_fields_none(monkeypatch, platform):
    info = {"pid": 7, "ppid": 1, "name": "daemon", "create_time": 5.0, "num_fds": None, "num_threads": 2,
            "memory_info": None, "cpu_times": SimpleNamespace(user=1.0, system=0.5),
            "exe": "/usr/libexec/daemon", "cmdline": [] if platform == "darwin" else ["daemon"]}
    asked = []
    monkeypatch.setattr(process_table, "win_probe", SimpleNamespace(available=lambda: False))
    monkeypatch.setattr(process_table.psutil, "process_iter", lambda fields, ad_value=None: (
        asked.append(fields) or [SimpleNamespace(info={k: info[k] for k in fields})]))
    (row,) = process_table.read_rows()
    assert (row["handles"], row["memory_mb"], row["cpu_time_s"]) == (None, None, 1.5)
    assert row["args"] == (None if platform == "darwin" else ["daemon"])
    process_table.read_rows(False)
    assert "cmdline" in asked[0] and "cmdline" not in asked[1]


def test_a_real_child_process_is_read_with_its_parent():
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        rows = {r["pid"]: r for r in process_table.read_rows()}
        row, seen = rows[child.pid], psutil.Process(child.pid)
        assert row["ppid"] == seen.ppid()
        assert row["started_at"] == pytest.approx(seen.create_time(), abs=0.1)
        assert "input()" in row["args"] and row["cpu_time_s"] >= 0
    finally:
        child.communicate(b"\n", timeout=30)


@pytest.mark.parametrize("off_by, same", [(process_table.SAME_START_S / 2, True), (process_table.SAME_START_S * 2, False)])
def test_a_process_is_the_same_one_only_within_the_rounding_of_its_start_time(monkeypatch, off_by, same):
    fake = SimpleNamespace(exe=lambda: "/apps/tool", cmdline=lambda: ["tool", "-x"], create_time=lambda: 100.0 + off_by)
    monkeypatch.setattr(process_table.psutil, "Process", lambda _pid: fake)
    assert process_table.identify(7, 100.0) == (("/apps/tool", ["tool", "-x"]) if same else (None, None))
