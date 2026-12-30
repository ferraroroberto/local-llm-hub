"""Unit tests for app_web/routers/ops/services.py + src/services.py (issue #27).

Verifies the status endpoint shape, the launch endpoint orchestration
(with the heavy helpers monkeypatched out — we don't want to spawn
Docker Desktop or run docker compose from a unit test), and a couple
of pure-Python behaviours on the helpers module. The peer-probe pair
(``remote_models``/``peer_health``) lives in ``src/fleet/remote_stats.py`` —
patched there below, not on ``svc``.
"""

from __future__ import annotations

import asyncio
import sys
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from app_web.routers.ops import services as services_router
from src import server as server_mod
from src import services as svc
from src.fleet import remote_stats
from tests._hub_host import HUB_HOST
from tests._worker_loop import run_on_worker_thread as _run


@pytest.fixture(autouse=True)
def _fresh_status_snapshot():
    """The status snapshot is module state; no test may see another's build."""
    services_router._status_snapshot.reset()
    yield
    services_router._status_snapshot.reset()


def _client() -> TestClient:
    return TestClient(server_mod.app)


# ----------------------------------------------------------------- helpers


def test_find_docker_desktop_returns_none_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert svc.find_docker_desktop() is None


def test_langfuse_start_script_path_per_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    script = svc.langfuse_start_script()
    assert script == svc.PROJECT_ROOT / "launchers" / "start_langfuse.bat"
    assert script.is_file()
    monkeypatch.setattr(sys, "platform", "linux")
    script = svc.langfuse_start_script()
    assert script == svc.PROJECT_ROOT / "launchers" / "start_langfuse.sh"
    assert script.is_file()


def test_docker_status_missing_binary(monkeypatch):
    monkeypatch.setattr(svc.shutil, "which", lambda _: None)
    result = _run(svc.docker_status())
    assert result["running"] is False
    assert "PATH" in result["error"]


def test_docker_status_looks_up_the_binary_off_the_event_loop(monkeypatch):
    """`shutil.which` scans PATH with blocking stats; it must not run on the loop thread."""
    seen: dict = {}

    def fake_which(_name):
        seen["thread"] = threading.get_ident()
        return None

    async def scenario():
        seen["loop_thread"] = threading.get_ident()
        return await svc.docker_status()

    monkeypatch.setattr(svc.shutil, "which", fake_which)
    result = _run(scenario())
    assert result["running"] is False
    assert seen["thread"] != seen["loop_thread"]


def _run_on_selector_loop(coro):
    """Like ``_run`` but pins the loop to ``SelectorEventLoop``.

    Regression pin for #225: the hub's uvicorn servers run under
    ``asyncio.SelectorEventLoop`` on Windows since #223, and
    ``SelectorEventLoop`` has no subprocess support there —
    ``asyncio.create_subprocess_exec`` raises ``NotImplementedError``
    under it. ``docker_status()``/``_run_langfuse_start_script()`` must
    use a thread-executor path that doesn't depend on the loop's
    subprocess transport, so this must pass on any platform + loop combo.
    """
    return _run(
        coro,
        loop_factory=(
            asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
        ),
    )


def test_docker_status_does_not_raise_under_selector_event_loop():
    """#225: docker_status() must not NotImplementedError under Selector.

    Doesn't assert on Docker's actual running state (host-dependent) —
    only that the call completes and returns the well-formed dict shape
    instead of blowing up through the ASGI app as a 500.
    """
    result = _run_on_selector_loop(svc.docker_status())
    assert isinstance(result, dict)
    assert "running" in result
    assert "error" in result


def test_run_langfuse_start_script_does_not_raise_under_selector_event_loop(monkeypatch):
    """#225: same NotImplementedError trap on the launch-endpoint path."""
    monkeypatch.setattr(
        svc, "langfuse_start_script", lambda: svc.PROJECT_ROOT / "does-not-exist.bat"
    )
    result = _run_on_selector_loop(svc._run_langfuse_start_script())
    assert result["ok"] is False
    assert "start script not found" in result["stderr"]


def test_langfuse_health_unreachable_returns_clean_payload(monkeypatch):
    """When httpx can't talk to Langfuse, the helper must return a
    well-formed dict, not raise — the SPA card depends on that."""

    class _BoomClient:
        async def get(self, *a, **kw):
            raise RuntimeError("synthetic network failure")

    # langfuse_health uses the shared pooled client (#392), not a fresh
    # per-call httpx.AsyncClient — patch the getter.
    monkeypatch.setattr(svc, "get_async_client", lambda: _BoomClient())
    result = _run(svc.langfuse_health())
    assert result["reachable"] is False
    assert "synthetic network failure" in result["error"]
    assert result["host"]  # always set


@pytest.mark.parametrize(
    ("host", "connect_s"),
    [
        ("http://127.0.0.1:3000", 0.15),
        ("http://[::1]:3000", 0.15),
        ("http://langfuse.example:3000", 2.0),
    ],
)
def test_langfuse_health_bounds_the_connect_on_loopback_only(monkeypatch, host, connect_s):
    """A loopback port with no listener takes ~2 s to fail on Windows (#1286)."""
    seen = []

    class _Refusing:
        async def get(self, url, **kwargs):
            seen.append(kwargs["timeout"])
            raise httpx.ConnectTimeout("")

    monkeypatch.setenv("LANGFUSE_HOST", host)
    monkeypatch.setattr(svc, "get_async_client", _Refusing)

    assert _run(svc.langfuse_health())["reachable"] is False
    assert [(t.connect, t.read) for t in seen] == [(connect_s, 2.0)]


def test_services_status_endpoint_shape():
    r = _client().get("/admin/api/services/status")
    assert r.status_code == 200, r.text
    body = r.json()
    for key in ("docker", "langfuse", "agentsview", "launchable", "platform"):
        assert key in body, body
    assert isinstance(body["docker"], dict)
    assert "running" in body["docker"]
    assert isinstance(body["langfuse"], dict)
    assert "reachable" in body["langfuse"]
    assert isinstance(body["launchable"], bool)


def _count_docker_probes(monkeypatch):
    """Stub the blocking ``docker info`` half; return its spawn log and a fake clock."""
    calls: list = []
    now = [1000.0]

    def _info(timeout_s: float):
        calls.append(timeout_s)
        return {"running": True, "error": "", "server_version": "test"}

    monkeypatch.setattr(svc, "_docker_info_sync", _info)
    monkeypatch.setattr(svc.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(services_router._status_snapshot, "_clock", lambda: now[0])
    services_router._status_snapshot.reset()
    return calls, now


def test_services_status_reuses_snapshot_while_fresh(monkeypatch):
    """The ~250 ms `docker info` spawn must not run on every poll."""
    calls, now = _count_docker_probes(monkeypatch)
    for _ in range(3):
        r = _client().get("/admin/api/services/status")
        assert r.status_code == 200, r.text
        assert r.json()["docker"]["running"] is True
        now[0] += 0.5
    assert len(calls) == 1
    assert "snapshot_age_s" in r.json()


def test_services_status_rebuilds_inline_past_the_staleness_bound(monkeypatch):
    """A snapshot is never served as current past its staleness bound."""
    calls, now = _count_docker_probes(monkeypatch)
    _client().get("/admin/api/services/status")
    now[0] += 60.0
    r = _client().get("/admin/api/services/status")
    assert len(calls) == 2
    assert r.json()["snapshot_age_s"] == 0.0


def test_services_action_drops_the_snapshot(monkeypatch):
    """After a start/stop the next status read shows the new engine state."""
    calls, _now = _count_docker_probes(monkeypatch)

    async def _stop_ok():
        return {"ok": True, "steps": []}

    monkeypatch.setattr(svc, "stop_docker_desktop", _stop_ok)
    _client().get("/admin/api/services/status")
    assert _client().post("/admin/api/services/docker/stop").status_code == 200
    _client().get("/admin/api/services/status")
    assert len(calls) == 2


def test_services_status_does_not_probe_hub_peers(monkeypatch):
    """Per-peer health lives on the Machines tab; the Services poll must not
    wait on (or return) a peer probe nothing reads."""

    async def _boom(*_a, **_kw):
        raise AssertionError("services status must not probe hub peers")

    monkeypatch.setattr(remote_stats, "peer_health", _boom)
    r = _client().get("/admin/api/services/status")
    assert r.status_code == 200, r.text
    assert "peers" not in r.json()


def test_hub_peer_ids_excludes_managed_only_and_active_host():
    """Pure-Python pin on the shared hub-peer helper — no router/network
    involved (#372)."""
    from src.model_registry import hub_peer_ids

    peers = hub_peer_ids(HUB_HOST)
    assert set(peers) == {"mac-mini-m4", "gaming"}
    assert "openclaw" not in peers
    assert HUB_HOST not in peers


# ----------------------------------------------------------------- /launch


def test_services_launch_skips_when_both_up(monkeypatch):
    """Both services already up → both steps come back as `skipped`."""

    async def _docker_up(*a, **kw):
        return {"running": True, "error": "", "server_version": "test"}

    async def _lf_up(*a, **kw):
        return {"reachable": True, "status_code": 200, "error": "", "host": "x"}

    monkeypatch.setattr(svc, "docker_status", _docker_up)
    monkeypatch.setattr(svc, "langfuse_health", _lf_up)

    r = _client().post("/admin/api/services/launch")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    names = {s["name"]: s["status"] for s in body["steps"]}
    assert names == {"docker_engine": "skipped", "langfuse_stack": "skipped"}


def test_services_launch_errors_off_windows_when_docker_down(monkeypatch):
    """Non-Windows hosts can't auto-launch Docker — surface a clear error."""

    async def _docker_down(*a, **kw):
        return {"running": False, "error": "down"}

    async def _lf_down(*a, **kw):
        return {"reachable": False, "status_code": 0, "error": "down", "host": "x"}

    monkeypatch.setattr(svc, "docker_status", _docker_down)
    monkeypatch.setattr(svc, "langfuse_health", _lf_down)
    monkeypatch.setattr(svc.sys, "platform", "linux")

    r = _client().post("/admin/api/services/launch")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    err_step = body["steps"][0]
    assert err_step["name"] == "docker_engine"
    assert err_step["status"] == "error"
    assert "Windows-only" in err_step["detail"]


def test_services_launch_runs_langfuse_script_when_docker_up(monkeypatch):
    """Docker up, Langfuse down → only the langfuse step runs."""

    async def _docker_up(*a, **kw):
        return {"running": True, "error": "", "server_version": "test"}

    async def _lf_down(*a, **kw):
        return {"reachable": False, "status_code": 0, "error": "down", "host": "x"}

    async def _run_script_ok():
        return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

    async def _ready(*a, **kw):
        return True

    monkeypatch.setattr(svc, "docker_status", _docker_up)
    monkeypatch.setattr(svc, "langfuse_health", _lf_down)
    monkeypatch.setattr(svc, "_run_langfuse_start_script", _run_script_ok)
    monkeypatch.setattr(svc, "wait_for_langfuse", _ready)

    r = _client().post("/admin/api/services/launch")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    steps = {s["name"]: s["status"] for s in body["steps"]}
    assert steps["docker_engine"] == "skipped"
    assert steps["langfuse_stack"] == "ok"


# ----------------------------------------------- individual start/stop (#284)


def test_langfuse_stop_script_path_per_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    script = svc.langfuse_stop_script()
    assert script == svc.PROJECT_ROOT / "launchers" / "stop_langfuse.bat"
    assert script.is_file()
    monkeypatch.setattr(sys, "platform", "linux")
    script = svc.langfuse_stop_script()
    assert script == svc.PROJECT_ROOT / "launchers" / "stop_langfuse.sh"
    assert script.is_file()


def test_docker_start_endpoint_skips_when_already_up(monkeypatch):
    async def _docker_up(*a, **kw):
        return {"running": True, "error": "", "server_version": "test"}

    monkeypatch.setattr(svc, "docker_status", _docker_up)
    r = _client().post("/admin/api/services/docker/start")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "docker_engine", "status": "skipped", "detail": "engine already up"}


def test_docker_stop_endpoint_skips_when_already_down(monkeypatch):
    async def _docker_down(*a, **kw):
        return {"running": False, "error": "down"}

    monkeypatch.setattr(svc, "docker_status", _docker_down)
    r = _client().post("/admin/api/services/docker/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "docker_engine", "status": "skipped", "detail": "already down"}


def test_docker_stop_endpoint_runs_cli_when_running(monkeypatch):
    async def _docker_up(*a, **kw):
        return {"running": True, "error": "", "server_version": "test"}

    def _stop_ok(timeout_s):
        return {"ok": True, "detail": "Docker Desktop stopped"}

    monkeypatch.setattr(svc, "docker_status", _docker_up)
    monkeypatch.setattr(svc, "_stop_docker_desktop_sync", _stop_ok)
    r = _client().post("/admin/api/services/docker/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "docker_engine", "status": "ok", "detail": "Docker Desktop stopped"}


def test_langfuse_start_endpoint_skips_when_already_up(monkeypatch):
    async def _lf_up(*a, **kw):
        return {"reachable": True, "status_code": 200, "error": "", "host": "x"}

    monkeypatch.setattr(svc, "langfuse_health", _lf_up)
    r = _client().post("/admin/api/services/langfuse/start")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "langfuse_stack", "status": "skipped", "detail": "stack already up"}


def test_langfuse_stop_endpoint_skips_when_already_down(monkeypatch):
    async def _lf_down(*a, **kw):
        return {"reachable": False, "status_code": 0, "error": "down", "host": "x"}

    monkeypatch.setattr(svc, "langfuse_health", _lf_down)
    r = _client().post("/admin/api/services/langfuse/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "langfuse_stack", "status": "skipped", "detail": "already down"}


def test_langfuse_stop_endpoint_runs_script_when_reachable(monkeypatch):
    async def _lf_up(*a, **kw):
        return {"reachable": True, "status_code": 200, "error": "", "host": "x"}

    def _stop_script_ok():
        return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(svc, "langfuse_health", _lf_up)
    monkeypatch.setattr(svc, "_run_langfuse_stop_script_sync", _stop_script_ok)
    r = _client().post("/admin/api/services/langfuse/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "langfuse_stack", "status": "ok", "detail": "containers stopped"}


def test_agentsview_stop_endpoint_skips_when_disabled(monkeypatch):
    monkeypatch.setattr("src.usage.agentsview_usage._base_url", lambda: "")
    r = _client().post("/admin/api/services/agentsview/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0]["status"] == "skipped"


def test_agentsview_stop_endpoint_skips_when_already_down(monkeypatch):
    monkeypatch.setattr("src.usage.agentsview_usage._base_url", lambda: "http://127.0.0.1:8080")
    monkeypatch.setattr("src.process.server_process.find_port_pids", lambda port: [])
    # A missed fake above must fail here, never reach a real listener.
    monkeypatch.setattr(
        "src.process.server_process.kill_pid",
        lambda pid: pytest.fail(f"would kill pid {pid}"),
    )
    r = _client().post("/admin/api/services/agentsview/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0] == {"name": "agentsview", "status": "skipped", "detail": "already down"}


def test_agentsview_stop_endpoint_kills_port_holder(monkeypatch):
    monkeypatch.setattr("src.usage.agentsview_usage._base_url", lambda: "http://127.0.0.1:8080")
    monkeypatch.setattr("src.process.server_process.find_port_pids", lambda port: [4242])
    monkeypatch.setattr("src.process.server_process.kill_pid", lambda pid: (True, f"killed pid {pid}"))
    r = _client().post("/admin/api/services/agentsview/stop")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert "4242" in body["steps"][0]["detail"]
