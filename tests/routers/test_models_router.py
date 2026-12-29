"""GET /api/models — device surfaced for reachable TTS backends (#371).

`piper.py` hardcodes CPU regardless of config's `--device` arg (now removed
— see config/models.yaml + test_tts_server.py's hardcode test), so the only
thing left to verify here is the admin payload: a reachable TTS row reads
its resolved device off its own `/health` (tts_server.py's `state.device`)
via `backend_process.probe_health`, a still-loading/unresolved value (e.g.
the raw "auto" arg) or an unreachable row omits the key rather than guessing.
"""

from __future__ import annotations

import asyncio
import os

from tests._hub_host import HUB_HOST

os.environ.setdefault("LOCAL_LLM_HUB_HOST", HUB_HOST)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app_web.routers.catalog import models as models_router  # noqa: E402
from src import config_write  # noqa: E402
from src.process import backend_process as bp  # noqa: E402


@pytest.fixture(autouse=True)
def _example_identity(config_with_example_identity):
    """Which rows are local to the hub PC, and every chain and startup mode
    asserted below, come from the rows' placement keys — pinned to
    ``tests/_placement_fixture.py`` so an admin-UI placement edit to a
    production row can't redden this module (#564, #565)."""


@pytest.fixture(autouse=True)
def _no_real_config_push(monkeypatch):
    """The PUT tests drive the real ``apply_placement`` up to its validator.
    One that got past it would commit and push to ``origin/main`` (#424), so
    here both git legs fail the test instead — stricter than conftest's
    suite-wide guard, which only refuses this checkout."""
    def refuse(*args, **kwargs):
        raise AssertionError("a unit test reached the real config git write path")

    monkeypatch.setattr(config_write, "git_preflight", refuse)
    monkeypatch.setattr(config_write, "commit_and_push", refuse)


def _admin_client() -> TestClient:
    from app_web.server import create_app

    return TestClient(create_app())


def _only_piper_listening(monkeypatch, extra_ports: dict | None = None) -> None:
    """Make just piper's port (8096) look bound, so `_probe_reach` only
    fires its HTTP probe at piper — every other local row is skipped by
    the port-not-listening gate and stays unreachable/deviceless."""
    listening = {8096: [4242]}
    if extra_ports:
        listening.update(extra_ports)
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: listening)


def _row(body: dict, model_id: str) -> dict:
    rows = [m for m in body["models"] if m["id"] == model_id]
    assert rows, f"no row for {model_id!r} in {[m['id'] for m in body['models']]}"
    return rows[0]


def test_reachable_tts_row_reports_resolved_device(monkeypatch):
    _only_piper_listening(monkeypatch)
    monkeypatch.setattr(bp, "is_reachable", lambda m, timeout=1.5: True)
    monkeypatch.setattr(bp, "probe_health", lambda m, timeout=0.4: {"device": "cpu", "ready": True})

    resp = _admin_client().get("/api/models", params={"local_only": "true"})
    assert resp.status_code == 200
    row = _row(resp.json(), "piper")
    assert row["reachable"] is True
    assert row["device"] == "cpu"


def test_unreachable_tts_row_omits_device(monkeypatch):
    # No port reported as listening — every row (including piper) stays
    # unreachable, so the device probe never even fires.
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})
    monkeypatch.setattr(bp, "probe_health", lambda m, timeout=0.4: (_ for _ in ()).throw(
        AssertionError("probe_health must not be called for an unreachable row")
    ))

    resp = _admin_client().get("/api/models", params={"local_only": "true"})
    row = _row(resp.json(), "piper")
    assert row["reachable"] is False
    assert "device" not in row


def test_loading_tts_row_omits_unresolved_device(monkeypatch):
    """A backend still loading reports its raw (unresolved) `--device` arg
    on /health, e.g. "auto" — that's not a real device, so it must be
    omitted rather than surfaced as if it were the final answer."""
    _only_piper_listening(monkeypatch)
    monkeypatch.setattr(bp, "is_reachable", lambda m, timeout=1.5: True)
    monkeypatch.setattr(bp, "probe_health", lambda m, timeout=0.4: {"device": "auto", "ready": False})

    resp = _admin_client().get("/api/models", params={"local_only": "true"})
    row = _row(resp.json(), "piper")
    assert row["reachable"] is True
    assert "device" not in row


def test_device_probe_not_fired_for_non_tts_backend(monkeypatch):
    """A reachable non-TTS row (e.g. an openai-shaped chat backend) has no
    comparable device concept — the probe must not even fire for it."""
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {8088: [111]})
    monkeypatch.setattr(bp, "is_reachable", lambda m, timeout=1.5: True)
    monkeypatch.setattr(bp, "probe_health", lambda m, timeout=0.4: (_ for _ in ()).throw(
        AssertionError("probe_health must not be called for a non-TTS backend")
    ))

    resp = _admin_client().get("/api/models", params={"local_only": "true"})
    row = _row(resp.json(), "qwen35_4b")
    assert row["reachable"] is True
    assert "device" not in row


# --------------------------------------------------------------------- #
# Read-only placement fields (#423) — declared intent per row, consumed by
# the Models tab's placement cards. (The per-host `host_budgets` block was
# retired in #434: the Fleet summary card owns capacity now.)
# --------------------------------------------------------------------- #

def test_placement_fields_on_local_rows(monkeypatch):
    """A local process row carries its declared chain, startup policy, and
    VRAM estimate — orpheus carries the fixture's hub-PC-primary/gaming-fallback
    chain, gemma4_26b pins on_demand + idle_unload_minutes."""
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    body = _admin_client().get("/api/models", params={"local_only": "true"}).json()

    orpheus = _row(body, "orpheus")
    p = orpheus["placement"]
    assert [e["id"] for e in p["chain"]] == [HUB_HOST, "gaming"]
    assert all(e["cpu"] is False for e in p["chain"])
    assert p["startup"] == "eager"
    assert p["idle_unload_minutes"] is None
    assert p["est_vram_mb"] == 2200

    gemma = _row(body, "gemma4_26b")
    assert gemma["placement"]["startup"] == "on_demand"
    assert gemma["placement"]["idle_unload_minutes"] == 30
    assert gemma["placement"]["est_vram_mb"] == 13400


def test_placement_absent_on_subscription_rows(monkeypatch):
    """Claude/Gemini rows have no placement concept — the key must be absent
    entirely, not an empty shell."""
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    body = _admin_client().get("/api/models", params={"local_only": "true"}).json()
    assert "placement" not in _row(body, "claude_haiku")
    assert "placement" not in _row(body, "gemini_flash")


def test_placement_chain_marks_cpu_tier_on_remote_row(monkeypatch):
    """The whisper chain's degraded last-resort tier ({id: the hub PC, cpu: true})
    surfaces as cpu=True — stamped from the local registry even when the
    owning hub is unreachable (offline fallback row). The chain is the
    pinned ``WHISPER_FIXTURE_CHAIN``, not the admin-editable production
    row (#561)."""
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    async def _offline(profile, **kwargs):
        return None

    monkeypatch.setattr(models_router.remote_stats, "remote_models", _offline)

    body = _admin_client().get("/api/models").json()
    chain = _row(body, "whisper")["placement"]["chain"]
    assert chain == [
        {"id": "gaming", "cpu": False},
        {"id": "mac-mini-m4", "cpu": False},
        {"id": HUB_HOST, "cpu": True},
    ]


def test_placement_chain_marks_always_cpu_rows_everywhere(monkeypatch):
    """#434: the chain ``cpu`` flag is the *effective* device per host
    (``model_registry.cpu_resident_map``), not just the declared ``cpu: true``
    chain tier — whisper_translate (whisper-server ``-ng``, #265) holds no GPU
    anywhere, so its 1-element chain is tagged cpu on its owner, and piper
    (always-CPU engine) likewise. orpheus stays untagged on both members."""
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    async def _offline(profile, **kwargs):
        return None

    monkeypatch.setattr(models_router.remote_stats, "remote_models", _offline)

    body = _admin_client().get("/api/models").json()
    translate = _row(body, "whisper_translate")["placement"]["chain"]
    assert translate == [{"id": "gaming", "cpu": True}]
    piper = _row(body, "piper")["placement"]["chain"]
    assert piper == [{"id": HUB_HOST, "cpu": True}]
    orpheus = _row(body, "orpheus")["placement"]["chain"]
    assert [e["cpu"] for e in orpheus] == [False, False]


def test_host_budgets_block_is_gone(monkeypatch):
    """#434 retired the per-card budget bar and its ``host_budgets`` payload —
    capacity is the Fleet summary card's job now."""
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    body = _admin_client().get("/api/models", params={"local_only": "true"}).json()
    assert "host_budgets" not in body


# --------------------------------------------------------------------- #
# Editable placement (#424) — the config block on GET and the PUT
# write endpoint's guard rails. The git transaction itself is covered in
# tests/unit/core/test_config_write.py; here the router contract is the unit.
# --------------------------------------------------------------------- #

def test_get_models_carries_config_block(monkeypatch):
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    body = _admin_client().get("/api/models", params={"local_only": "true"}).json()
    cfg = body["config"]
    assert cfg["write_enabled"] is True          # env pins the hub PC, the writer
    assert cfg["write_host"] == HUB_HOST
    assert isinstance(cfg["sha"], str) and cfg["sha"]
    fleet = {h["id"]: h for h in cfg["fleet_hosts"]}
    assert fleet["gaming"]["vram_mb"] == 8192
    assert fleet["mac-mini-m4"]["vram_mb"] is None


def test_placement_editable_flag_false_on_virtual_rows(monkeypatch):
    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})

    body = _admin_client().get("/api/models", params={"local_only": "true"}).json()
    assert _row(body, "orpheus")["placement"]["editable"] is True
    assert _row(body, "qwen35_4b_nothink")["placement"]["editable"] is False


def test_placement_put_403_off_write_host(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_HUB_HOST", "mac-mini-m4")

    resp = _admin_client().put(
        "/api/models/orpheus/placement",
        json={"hosts": [HUB_HOST, "gaming"], "startup": "eager"},
    )
    assert resp.status_code == 403
    assert HUB_HOST in resp.json()["detail"]


def test_placement_put_400_on_vram_overcommit(monkeypatch):
    """The #375 hard gate travels through the endpoint: flipping gemma4_26b
    to eager on the hub PC is rejected before any file/git side effect, with the
    arithmetic in the detail (the UI shows it inline)."""
    resp = _admin_client().put(
        "/api/models/gemma4_26b/placement",
        json={"hosts": [HUB_HOST], "startup": "eager", "idle_unload_minutes": None},
    )
    assert resp.status_code == 400
    assert "overcommits" in resp.json()["detail"]


def test_placement_put_400_on_schema_errors():
    client = _admin_client()
    resp = client.put(
        "/api/models/orpheus/placement",
        json={"hosts": [HUB_HOST, "atlantis"], "startup": "eager"},
    )
    assert resp.status_code == 400 and "unknown host" in resp.json()["detail"]

    resp = client.put(
        "/api/models/orpheus/placement",
        json={"hosts": [HUB_HOST, "gaming"], "startup": "eager", "idle_unload_minutes": 30},
    )
    assert resp.status_code == 400
    assert "on_demand" in resp.json()["detail"]


def test_placement_put_success_schedules_peer_sync(monkeypatch):
    calls = {}

    def fake_apply(model_id, chain, startup, idle):
        calls["args"] = (model_id, chain, startup, idle)
        return {"ok": True, "changed": True, "commit": "abc1234", "config_sha": "abc1234"}

    monkeypatch.setattr(models_router.config_write, "apply_placement", fake_apply)
    monkeypatch.setattr(models_router, "_schedule_peer_sync", lambda: calls.setdefault("synced", True))

    resp = _admin_client().put(
        "/api/models/gemma4_26b/placement",
        json={
            "hosts": [{"id": HUB_HOST, "cpu": False}],
            "startup": "on_demand",
            "idle_unload_minutes": 31,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["commit"] == "abc1234"
    assert calls["args"] == ("gemma4_26b", [{"id": HUB_HOST, "cpu": False}], "on_demand", 31)
    assert calls.get("synced") is True


def test_placement_put_noop_skips_peer_sync(monkeypatch):
    monkeypatch.setattr(
        models_router.config_write, "apply_placement",
        lambda *a: {"ok": True, "changed": False, "commit": None, "config_sha": "abc1234"},
    )
    monkeypatch.setattr(
        models_router, "_schedule_peer_sync",
        lambda: (_ for _ in ()).throw(AssertionError("no-op must not restart satellites")),
    )

    resp = _admin_client().put(
        "/api/models/gemma4_26b/placement",
        json={"hosts": [HUB_HOST], "startup": "on_demand", "idle_unload_minutes": 30},
    )
    assert resp.status_code == 200
    assert resp.json()["changed"] is False


def test_valid_placement_put_cannot_reach_real_git_write():
    """A PUT that passes validation runs into ``_no_real_config_push``'s stub,
    not the real ``git_preflight`` → ``commit_and_push`` against this checkout
    (#564). If the stub ever stops applying, this test is what notices."""
    with pytest.raises(AssertionError, match="real config git write path"):
        _admin_client().put(
            "/api/models/orpheus/placement",
            json={"hosts": [HUB_HOST, "gaming"], "startup": "eager"},
        )


def test_piper_config_carries_no_device_arg():
    """config/models.yaml's piper row must not resurrect the dead
    `--device` arg piper.py never honored (#371) — piper.py's constructor
    hardcodes CPU regardless, so a config arg here would be misleading."""
    from src.model_registry import resolve

    piper = resolve("piper")
    assert piper is not None
    assert "--device" not in (piper.args or [])


def test_a_repeat_read_is_served_from_memory_and_a_stop_drops_it(monkeypatch):
    """The listing is a snapshot; a control acting on it is never answered with the old state."""
    from src.process.process_supervisor import OutcomeKind, ProcessOutcome

    builds = []

    def counting_snapshot():
        builds.append(1)
        return {8096: [4242]}

    monkeypatch.setattr(models_router, "snapshot_listening_pids", counting_snapshot)
    monkeypatch.setattr(bp, "is_reachable", lambda m, timeout=1.5: True)
    monkeypatch.setattr(bp, "probe_health", lambda m, timeout=0.4: {"device": "cpu"})
    monkeypatch.setattr(bp, "stop", lambda model_id: ProcessOutcome(OutcomeKind.STOPPED, "stopped"))

    client = _admin_client()
    first = client.get("/api/models", params={"local_only": "true"}).json()
    second = client.get("/api/models", params={"local_only": "true"}).json()
    assert len(builds) == 1
    assert "snapshot_age_s" in first and second["models"] == first["models"]

    assert client.post("/api/models/piper/stop").status_code == 200
    client.get("/api/models", params={"local_only": "true"})
    assert len(builds) == 2


def test_owning_peers_are_fetched_concurrently(monkeypatch):
    """An inline rebuild waits on the slowest peer, not on every peer in turn."""
    import asyncio

    monkeypatch.setattr(models_router, "snapshot_listening_pids", lambda: {})
    in_flight = 0
    peak = 0
    hosts = []

    async def _slow_peer(profile, **kwargs):
        nonlocal in_flight, peak
        hosts.append(profile.id)
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return None

    monkeypatch.setattr(models_router.remote_stats, "remote_models", _slow_peer)

    asyncio.run(models_router._build_listing(local_only=False))
    assert len(set(hosts)) >= 2
    assert peak == len(hosts)


def test_a_slow_rebuild_logs_where_the_time_went(monkeypatch, caplog):
    _only_piper_listening(monkeypatch)
    monkeypatch.setattr(models_router, "_SLOW_LISTING_MS", 0.0)

    with caplog.at_level("INFO", logger=models_router.__name__):
        asyncio.run(models_router._build_listing(local_only=True))

    line = next(m for m in caplog.messages if "models listing (local only) rebuilt" in m)
    for probe in ("ports", "reachability", "device", "process state", "config"):
        assert f"{probe} " in line
