"""The lane sampler (src/diagnostics/lanes/) on synthetic process tables."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from src.diagnostics import attribution, settings, store
from src.diagnostics.lanes import history, jobs, markers, sampler
from src.diagnostics.lanes.book import ProcessBook

ROOT = json.loads(attribution.DEFAULT_RULES_PATH.read_text(encoding="utf-8"))["fleet_roots"][0]
CFG = {"interval_s": 5.0, "history_days": 30}
MB = 1024 ** 2
SESSION_PID, GATE_PID = 30, 50


@pytest.fixture(autouse=True)
def _world(monkeypatch, tmp_path):
    attribution.set_platform("windows")
    monkeypatch.setattr(sampler, "supported", lambda: True)
    store.set_db_path(tmp_path / "lanes.db")
    yield
    store.set_db_path(None)
    attribution.set_platform(None)


class World:
    """A machine of 16 cores whose processes and clock the test moves."""

    def __init__(self, **kwargs):
        # A whole minute, so four 5 s ticks stay inside one.
        self.now = float(int(time.time() // 60) * 60 - 3600)
        self.procs, self.args, self.busy = {}, {}, 0.0
        self.cwd = {}
        self.marks = markers.Markers()
        self.jobs = jobs.RunningJobs(jobs.OK, None)
        self.sampler = sampler.LaneSampler(
            read_rows=lambda _commands: [dict(r) for r in self.procs.values()],
            book=ProcessBook(lambda pid, _started: (None, self.args.get(pid)), self.cwd.get),
            read_markers=lambda: self.marks, read_jobs=lambda: self.jobs, busy_s=lambda: self.busy, cores=16,
            wall=lambda: self.now, steady=lambda: self.now, **kwargs)
        self.start(10, 5, "explorer.exe", "explorer.exe", age=900)
        self.start(SESSION_PID, 10, "claude.exe", "claude", age=800)

    def start(self, pid, ppid, name, cmdline=None, age=0.0):
        self.args[pid] = cmdline.split() if cmdline else None
        self.procs[pid] = {"pid": pid, "ppid": ppid, "name": name, "started_at": self.now - age, "memory_mb": 100.0,
                           "cpu_time_s": 0.0, "read_bytes": 0, "write_bytes": 0}

    def tick(self, seconds=5.0, **cpu):
        """Move the clock, burn ``p<pid>=<cpu seconds>`` and sample."""
        self.now += seconds
        for name, used in cpu.items():
            self.procs[int(name[1:])]["cpu_time_s"] += used
            self.busy += used
        self.sampler.tick(CFG)
        return self.sampler.current()

    def lane(self, issue, repo="sample-app"):
        self.marks = markers.Markers(claims={SESSION_PID: markers.Claim(repo, issue, self.now)}, gates=self.marks.gates)


def _gate(world, stage, issue=77):
    world.marks = markers.Markers(world.marks.claims, {GATE_PID: markers.Gate("sample-app", issue, stage, world.now)})


def test_a_tool_started_by_a_lanes_gate_counts_for_the_lane_and_the_stage():
    world = World()
    world.lane(77)
    world.start(40, SESSION_PID, "bash.exe", "bash -c gate")
    world.start(GATE_PID, 40, "python.exe", "python gate.py")
    _gate(world, "security")
    world.tick()
    world.start(60, GATE_PID, "semgrep.exe", "C:/tools/semgrep.exe scan")
    lane, = world.tick(p60=10.0, p40=10.0)["lanes"]
    assert (lane["key"], lane["cpu_percent"], lane["processes"]) == ("sample-app#77", 25.0, 4)
    stage, = lane["stages"]
    assert (stage["stage"], stage["cpu_percent"], stage["processes"]) == ("security", 12.5, 2)


def test_a_lane_using_4_of_16_cores_reads_25_percent_and_a_full_machine_never_passes_100():
    world = World()
    world.tick()
    lane, = world.tick(p30=20.0)["lanes"]
    assert (lane["cpu_percent"], lane["cores_used"], lane["cores"]) == (25.0, 4.0, 16)
    world.start(41, 10, "chrome.exe", "chrome.exe")
    over = world.tick(p30=60.0, p41=60.0)
    assert [r["cpu_percent"] for r in over["lanes"] + over["others"]][:2] == [50.0, 50.0]


def test_a_process_with_no_lane_is_its_app_or_unknown_and_never_a_lane():
    world = World()
    world.start(41, 999, "chrome.exe", "C:/x/chrome.exe")
    world.start(42, 999, "sleep.exe", "sleep 900")
    world.start(43, 10, "mystery.exe", "mystery.exe")
    world.start(44, 10, "python.exe", f"{ROOT}/sample-app/.venv/Scripts/python.exe -m app")
    world.tick()
    out = world.tick(p41=1.0, p42=1.0, p43=1.0, p44=1.0)
    assert {(r["kind"], r["key"]) for r in out["others"]} >= {
        ("app", "chrome"), ("unknown", "unknown"), ("other", "other"), ("app", "sample-app")}
    assert [r["processes"] for r in out["lanes"]] == [1]


def _job_world():
    """A Job (root 71) that runs an agent session, under the launcher's executor, beside a lane and an app."""
    world = World()
    world.start(70, 10, "pythonw.exe", f"{ROOT}/app-launcher/.venv/Scripts/pythonw.exe scripts/launcher.py run-job nightly")
    world.start(71, 70, "python.exe", f"{ROOT}/sample-app/.venv/Scripts/python.exe -m nightly")
    world.start(72, 71, "claude.exe", "claude -p x")
    world.start(44, 10, "python.exe", f"{ROOT}/sample-app/.venv/Scripts/python.exe -m app")
    world.jobs = jobs.RunningJobs(jobs.OK, None, {71: (world.procs[71]["started_at"], "nightly")})
    return world


def _owned(out):
    return {owner: reading["cpu_percent"] for owner, reading in out["owners"].items()}


def test_a_jobs_whole_tree_is_the_jobs_and_the_owners_add_up_to_the_machine():
    world = _job_world()
    world.tick()
    world.busy += 8.0
    out = world.tick(p71=8.0, p72=8.0, p30=16.0, p44=4.0, p70=4.0)
    job, = [r for r in out["others"] if r["kind"] == "job"]
    assert (job["job_id"], job["cpu_percent"], job["processes"]) == ("nightly", 20.0, 2)
    assert [r["processes"] for r in out["lanes"]] == [1], "the Job's agent session is no lane"
    assert _owned(out) == {"lane": 20.0, "job": 20.0, "app": 10.0, "other": 0.0, "unknown": 0.0, "unseen": 10.0, "idle": 40.0}
    assert out["jobs"] == {"state": "ok", "reason": None, "unconfirmed": 0}


def test_a_job_the_list_does_not_name_is_unknown_and_never_an_app_while_the_list_is_incomplete():
    world = _job_world()
    listed = world.jobs.roots
    world.jobs = jobs.RunningJobs()
    world.tick()
    out = world.tick(p71=8.0, p44=8.0)
    assert (out["jobs"]["state"], _owned(out)["unknown"], _owned(out)["app"]) == ("unknown", 10.0, 10.0)
    world.jobs = jobs.RunningJobs(jobs.PARTIAL, "x", {}, 1)
    assert _owned(world.tick(p71=8.0))["unknown"] == 10.0
    # Once listed, it stays the Job's through a failed read; a reused pid is not it.
    world.jobs = jobs.RunningJobs(jobs.UNKNOWN, "down", listed)
    assert _owned(world.tick(p71=8.0))["job"] == 10.0
    world.jobs = jobs.RunningJobs(jobs.OK, None, {71: (listed[71][0] - 50, "older")})
    assert _owned(world.tick(p71=8.0))["job"] == 0.0


def test_the_launchers_list_is_read_and_a_failed_read_is_unknown_with_the_last_roots():
    now, answer, asked = [0.0], [httpx.Response(200, json={
        "jobs": [{"job_id": "nightly", "run_id": "r", "pid": 71, "pid_create_time": 5.5}], "unconfirmed": 0})], []

    def handler(request):
        asked.append(str(request.url))
        if answer[0] is None:
            raise httpx.ConnectError("refused")
        return answer[0]

    reader = jobs.JobsReader("https://127.0.0.1:1/", transport=httpx.MockTransport(handler), steady=lambda: now[0])
    good = reader.read()
    assert (good.state, good.roots, asked) == ("ok", {71: (5.5, "nightly")}, ["https://127.0.0.1:1/api/jobs/running"])
    for bad in (None, httpx.Response(401), httpx.Response(200, json=[]), httpx.Response(200, text="<html>")):
        answer[0] = bad
        now[0] += 60
        failed = reader.read()
        assert (failed.state, failed.roots) == ("unknown", good.roots) and failed.reason
    calls = len(asked)
    reader.read()
    assert len(asked) == calls, "a launcher that is down is not asked again at once"
    answer[0] = httpx.Response(200, json={"jobs": [], "unconfirmed": 2})
    now[0] += 60
    assert (reader.read().state, reader.read().unconfirmed) == ("partial", 2)
    assert jobs.JobsReader("").read().state == "off"


def test_a_tool_keeps_its_lane_after_the_shell_that_started_it_has_exited():
    world = World()
    world.start(40, SESSION_PID, "bash.exe", "bash -c x")
    world.tick()
    del world.procs[40]
    world.start(60, 40, "node.exe", "node x.js", age=1.0)
    world.tick()
    lane, = world.tick(seconds=30.0, p60=1.0)["lanes"]
    assert lane["processes"] == 2


def test_cpu_no_seen_process_used_is_unseen_and_belongs_to_nobody():
    world = World()
    world.tick()
    world.busy += 40.0
    out = world.tick(p30=20.0)
    assert (out["machine"]["cpu_percent"], out["unseen"]["cpu_percent"]) == (75.0, 50.0)


@pytest.mark.parametrize("source", ["gate", "folder", "none"])
def test_a_session_without_a_claim_takes_its_issue_from_its_gate_then_its_folder(source):
    world = World()
    world.cwd[SESSION_PID] = f"{ROOT}/sample-app-wt-5" if source != "none" else f"{ROOT}/sample-app"
    # Naming another checkout is not working on it.
    world.start(40, SESSION_PID, "bash.exe", f"bash -c {ROOT}/sample-app-wt-9/x")
    if source == "gate":
        world.start(GATE_PID, 40, "python.exe", "python gate.py")
        _gate(world, markers.STAGE_UNKNOWN, issue=77)
    world.tick()
    lane, = world.tick(p30=1.0)["lanes"]
    assert lane["issue"] == {"gate": 77, "folder": 5, "none": None}[source]


def test_a_marker_older_than_the_process_that_holds_its_pid_is_about_another_one():
    world = World()
    world.marks = markers.Markers({SESSION_PID: markers.Claim("sample-app", 77, world.now - 5000)})
    world.tick()
    assert world.tick(p30=1.0)["lanes"][0]["issue"] is None


def test_no_sample_a_stale_one_and_another_system_are_not_an_empty_machine(monkeypatch):
    world = World()
    assert (world.sampler.current()["state"], world.sampler.current()["lanes"]) == ("unknown", None)
    world.tick()
    assert world.tick()["state"] == "ok"
    world.now += 600
    assert (world.sampler.current()["state"], world.sampler.current()["lanes"]) == ("unknown", None)
    # The gap itself is one unmeasured stretch, not ten minutes of load in one sample.
    assert world.tick(p30=50.0)["state"] == "unknown"
    monkeypatch.setattr(sampler, "supported", lambda: False)
    assert world.sampler.current()["state"] == "unsupported"


def _run_minutes(world, minutes, cpu=20.0):
    for _ in range(minutes * 12):
        world.tick(p30=cpu)


def test_the_history_gives_totals_per_lane_and_stage_and_one_point_a_minute():
    world = World()
    world.lane(77)
    world.start(GATE_PID, SESSION_PID, "python.exe", "python gate.py")
    _gate(world, "unit tests")
    world.tick()
    _run_minutes(world, 3)
    totals = history.totals(2.0)
    lane, = totals["lanes"]
    assert (lane["key"], lane["cpu_percent"], lane["cores"]) == ("sample-app#77", 25.0, 16)
    assert lane["cpu_seconds"] == pytest.approx(lane["active_s"] * 4)
    assert [s["stage"] for s in lane["stages"]] == ["unit tests"]
    assert lane["stages"][0]["cpu_seconds"] == 0, "the session's own CPU is not the gate's"
    assert totals["machine"]["cpu_percent"] == 25.0
    minutes = history.series("sample-app#77", 2.0)
    assert len(minutes) == len({p["ts"] for p in minutes}) >= 3 and {p["cpu_percent"] for p in minutes} == {25.0}
    assert len(history.series("sample-app#77", 2.0, raw=True)) == lane["active_s"] / 5


@pytest.mark.parametrize("second", [0, 59])
def test_a_minute_outlives_its_samples_and_goes_after_the_retention(monkeypatch, second):
    # Rows are stamped at the start of their minute, so the second of the minute decides what a short window holds.
    now = [int(time.time() // 60) * 60 + second]
    monkeypatch.setattr(history, "time", SimpleNamespace(time=lambda: now[0]))
    group = history.Group(history.LANE, "sample-app#1", "sample-app", 1, "")

    def tick(days_ago):
        return history.Tick(now[0] - days_ago * 86400, 5.0, 16, 1.0, {group: history.Usage(1.0, 10.0, MB, 0, 1)})

    history.write([tick(29.9), tick(2)], 30)
    history.write([tick(0)], 30)
    assert len(history.series(group.key, 720)) == 3
    assert len(history.series(group.key, 720, raw=True)) == 1
    history.write([tick(0)], 1)
    assert len(history.series(group.key, 720)) == 1
    now[0] += 60
    assert history.totals(0.001)["state"] == "unknown"


def test_samples_wait_for_a_database_that_refuses_a_write():
    written, broken = [], [True]

    def write(ticks, _days):
        if broken[0]:
            raise OSError("disk full")
        written.extend(ticks)

    world = World(write=write)
    world.tick()
    _run_minutes(world, 2)
    assert world.sampler.current()["store"] == "failed" and not written
    broken[0] = False
    _run_minutes(world, 1)
    assert world.sampler.current()["store"] == "ok" and len(written) >= 24


def test_the_marker_files_are_read_as_the_fleet_writes_them(tmp_path):
    (tmp_path / "gate-inflight").mkdir()
    (tmp_path / "active-issues.json").write_text(json.dumps({
        "sample-app#7": {"repo": "Sample-App", "number": 7, "owner_pid": 30, "started_at": "2026-01-02T03:04:05Z"},
        "sample-app#6": {"repo": "sample-app", "number": 6, "owner_pid": 30, "started_at": "2026-01-01T03:04:05Z"},
        "sample-app#8": {"repo": "sample-app", "number": 8, "started_at": "2026-01-02T03:04:05Z"}}), encoding="utf-8")
    gate = {"pid": 50, "repo": f"{ROOT}/sample-app-wt-7".replace("/", "\\"), "label": "gate", "started": "2026-01-02T03:04:05Z"}
    (tmp_path / "gate-inflight" / "50.json").write_text(json.dumps(gate), encoding="utf-8")
    (tmp_path / "gate-inflight" / "51.json").write_text(json.dumps({**gate, "pid": 51, "stage": "e2e"}), encoding="utf-8")
    (tmp_path / "gate-inflight" / "52.json").write_text("{", encoding="utf-8")
    marks = markers.MarkerReader(tmp_path).read()
    assert {pid: (c.repo, c.issue) for pid, c in marks.claims.items()} == {30: ("sample-app", 7)}
    assert {pid: (g.issue, g.stage) for pid, g in marks.gates.items()} == {50: (7, markers.STAGE_UNKNOWN), 51: (7, "e2e")}
    assert markers.MarkerReader(tmp_path / "absent").read() == markers.Markers()


def test_a_settings_save_keeps_what_it_does_not_name(tmp_path):
    settings.set_settings_path(tmp_path / "settings.json")
    try:
        settings.save_settings({"lane_interval_s": 10, "lane_history_days": 60})
        saved = settings.save_settings({"retention_days": 30})
        assert (saved.lane_interval_s, saved.lane_history_days, saved.retention_days) == (10.0, 60, 30)
        assert settings.save_settings({"lane_interval_s": 0.1}).lane_interval_s == settings.MIN_LANE_INTERVAL_S
    finally:
        settings.set_settings_path(None)


def test_the_lane_endpoints_answer_and_refuse_a_window_past_the_retention(monkeypatch):
    from fastapi.testclient import TestClient

    from app_web.server import create_app

    world = World()
    world.lane(77)
    world.tick()
    _run_minutes(world, 2)
    monkeypatch.setattr("app_web.routers.ops.diagnostics.LANE_SAMPLER", world.sampler)
    client = TestClient(create_app(), client=("127.0.0.1", 50000))
    assert client.get("/api/diagnostics/lanes").json()["lanes"][0]["key"] == "sample-app#77"
    assert client.get("/api/diagnostics/lanes/totals", params={"hours": 2}).json()["lanes"][0]["issue"] == 77
    points = client.get("/api/diagnostics/lanes/history", params={"key": "sample-app#77", "hours": 2}).json()
    assert points["resolution"] == "minute" and points["points"]
    assert client.get("/api/diagnostics/lanes/totals", params={"hours": 721}).status_code == 400
    assert client.get("/api/diagnostics/lanes/history", params={"key": "x", "hours": 7, "raw": True}).status_code == 400
