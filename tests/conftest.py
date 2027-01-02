"""Shared test configuration.

Disables OpenTelemetry SDK in unit tests so we don't:
  * try to open a gRPC connection to a non-existent OTLP endpoint
  * log "OTel initialised" / "OTLP export failed" lines that pollute test output
  * leak background BatchSpanProcessor threads between test sessions

The trace_id middleware + GenAI helpers are exercised independently via
their own unit tests against the disabled-mode no-ops.
"""

from __future__ import annotations

import atexit
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("OTEL_SDK_DISABLED", "true")
# Disable the optional AgentsView integration (issue #280): empty base URL
# means no probe and no background refresh threads — hermetic even on a dev
# box that has a real AgentsView serving on :8080.
os.environ.setdefault("AGENTSVIEW_BASE_URL", "")
# The admin app bundles its ES modules with esbuild on a background thread at start-up. Most
# tests build an app and never load a page, so they skip it; the e2e hub turns it back on.
os.environ["LLM_HUB_JS_BUNDLE"] = "0"
# The hub checks its own remote once per start; no test should fetch it (the e2e hub inherits this).
os.environ["LLM_HUB_STARTUP_UPDATE_CHECK"] = "0"
# Every transcription is saved in voice-transcriber's history; a test must never write to a live one.
os.environ["LLM_HUB_DICTATION_HISTORY"] = "0"

# Every file a test or a server it spawns puts in the temp folder lands in one per-run root, so a
# folder left behind is attributable to this run and the root is removed with it. Redirecting
# ``tempfile.tempdir`` and ``TEMP``/``TMP``/``TMPDIR`` covers this process and its children alike.
# A pytest this one spawns (``test_placement_fixture``) builds its own root beside this one, in the
# system temp folder it records here, so roots never nest into paths too long for git on Windows.
_SYSTEM_TEMP = os.environ.setdefault("LLM_HUB_TEST_SYSTEM_TEMP", tempfile.gettempdir())
_TEST_TEMP_ROOT = Path(tempfile.mkdtemp(prefix="llm-hub-tests-", dir=_SYSTEM_TEMP))
for _temp_var in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_temp_var] = str(_TEST_TEMP_ROOT)
tempfile.tempdir = str(_TEST_TEMP_ROOT)

import shutil  # noqa: E402

import pytest  # noqa: E402
import yaml  # noqa: E402

from tests.unit.host._synthetic_host import synthetic_host  # noqa: E402,F401 -- registers the fixture
from tests.unit.temp_guard.guard import leftovers, remove_tree  # noqa: E402

# Interrupted runs skip ``pytest_unconfigure``; the exit hook is the fallback that still removes the root.
atexit.register(remove_tree, _TEST_TEMP_ROOT)

# The login password hash (src/password.py) is read on every login, so a run
# must never see the live config/app_password.json: point it at a file that
# does not exist. Assigned, not defaulted, so no outer value reaches the live
# file; servers the suite spawns inherit it.
_PASSWORD_DIR = _TEST_TEMP_ROOT / "password"
_PASSWORD_DIR.mkdir()
os.environ["APP_PASSWORD_FILE"] = str(_PASSWORD_DIR / "app_password.json")

_PINNED_CONFIG_DIR: Path | None = None
# The two folders this file owns directly under the root; the leak check ignores them.
_OWNED_TEMP_DIRS = ("password", "pinned-config")


def pytest_configure(config) -> None:
    """Point every test at the committed config with its placement pinned (#565).

    The admin UI's placement card commits ``host:`` / ``hosts:`` /
    ``startup:`` / ``idle_unload_minutes:`` edits straight to ``main`` (#424),
    so a test reading the committed config directly can turn red on an
    untouched tree. This runs before collection imports any test module, so
    modules that bind ``CONFIG_PATH`` at import (``src.config_write``) bind the
    pinned copy too — which also means ``apply_placement`` can never write the
    real ``config/models.yaml`` from a test.

    The copy sits alone in a temp dir: no ``machines.local.yaml`` beside it,
    so the default is the clean clone the nightly runs, never this machine's overlay.
    """
    global _PINNED_CONFIG_DIR
    from src import host_profile
    from tests._placement_fixture import committed_config_path, pin_placement_text

    _PINNED_CONFIG_DIR = _TEST_TEMP_ROOT / "pinned-config"
    _PINNED_CONFIG_DIR.mkdir()
    pinned = _PINNED_CONFIG_DIR / "models.yaml"
    pinned.write_text(
        pin_placement_text(committed_config_path().read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    host_profile.CONFIG_PATH = pinned
    host_profile._CONFIG_CACHE.clear()
    # No test resolves its row from this checkout's real .env.
    host_profile.ENV_PATH = _PINNED_CONFIG_DIR / ".env"
    # The admin sub-app mounts the usage log on create_app(); keep its SQLite
    # file in the temp dir, never the real runtime-data store (#777).
    os.environ["LLM_HUB_USAGE_DB_PATH"] = str(_PINNED_CONFIG_DIR / "usage.sqlite3")
    # The admin sub-app's auth.log resolves under the app's runtime-data dir at
    # import; pin it to the temp dir so no test writes the real runtime root.
    from src.runtime_data import app_dir_env_var

    os.environ[app_dir_env_var("local-llm-hub")] = str(_PINNED_CONFIG_DIR / "runtime-data")


def pytest_sessionfinish(session, exitstatus) -> None:
    """Fail the run when a test or conftest helper left a folder in the per-run temp root.

    Fixtures and spawned servers are already torn down here, so anything still present was
    leaked. The exit status is forced non-zero, which fails the gate.
    """
    left = leftovers(_TEST_TEMP_ROOT, _OWNED_TEMP_DIRS)
    if left:
        print(
            f"\n❌ temp leak: {len(left)} folder(s) left in the per-run temp root: " + ", ".join(left),
            file=sys.stderr,
        )
        if session.exitstatus == 0:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_unconfigure(config) -> None:
    if not remove_tree(_TEST_TEMP_ROOT):
        print(f"❌ temp leak: could not remove the per-run temp root {_TEST_TEMP_ROOT}", file=sys.stderr)


@pytest.fixture(autouse=True)
def _no_real_config_git_write(monkeypatch):
    """No test may run the config write's git legs against this repo (#565).

    ``apply_placement`` commits and pushes to ``origin/main``. The git
    transaction tests drive ``git_preflight`` / ``commit_and_push`` against
    throwaway repos, so only a call aimed at the real checkout is refused.
    """
    from src import config_write

    real_root = Path(config_write.PROJECT_ROOT).resolve()

    def guard(fn):
        def refuse_real_repo(repo=config_write.PROJECT_ROOT, *args, **kwargs):
            if Path(repo).resolve() == real_root:
                raise AssertionError(
                    f"a unit test reached config_write.{fn.__name__} on the real repo"
                )
            return fn(repo, *args, **kwargs)

        refuse_real_repo.real_repo_guarded = True
        return refuse_real_repo

    monkeypatch.setattr(config_write, "git_preflight", guard(config_write.git_preflight))
    monkeypatch.setattr(config_write, "commit_and_push", guard(config_write.commit_and_push))


@pytest.fixture(autouse=True)
def _isolate_live_gpu_sample():
    """No test inherits the previous one's cached GPU sample or demand window.

    The Machines card and the placement read serve the sampler's sample, so a
    leftover reading would show up as a GPU on a test that expects none.
    """
    from src.health.probes.live_stats import LIVE

    def reset() -> None:
        LIVE.record_gpus([])
        LIVE._gpus_at = None
        LIVE._last_demand = None

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _isolate_models_listing():
    """No test is answered from the previous test's Models listing snapshot.

    The listing is served from memory, so a row one test faked would reach the
    next test's read. Only invalidated when the router is already loaded.
    """
    import sys

    def reset() -> None:
        models_router = sys.modules.get("app_web.routers.catalog.models")
        if models_router is not None:
            models_router.invalidate_listing()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _isolate_tts_reachability():
    """No test is answered from the previous test's TTS reachability snapshot."""
    import sys

    def reset() -> None:
        playground_router = sys.modules.get("app_web.routers.catalog.playground")
        if playground_router is not None:
            playground_router._TTS_REACHABILITY.invalidate()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _isolate_alias_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the shared alias file at a missing temp path for every test.

    ``config/aliases.local.json`` is real personal vocabulary on a developer
    box; a test comparing glossary output must not see it.
    """
    from src.audio import transcription_glossary

    monkeypatch.setattr(
        transcription_glossary, "DEFAULT_ALIAS_PATH", tmp_path / "no-aliases.json"
    )
    transcription_glossary.load_rules.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_live_glossary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the live dictionary at a missing temp path for every test.

    ``config/transcription_glossary.json`` is this PC's own gitignored copy, so a
    test reads the committed sample instead, and a save never reaches that file.
    """
    from src.audio import transcription_glossary

    monkeypatch.setattr(
        transcription_glossary, "DEFAULT_GLOSSARY_PATH", tmp_path / "no-glossary.json"
    )
    transcription_glossary.load_rules.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_diagnostics_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test's diagnostics writes off the real store.

    The diagnostics tests already call ``store.set_db_path()``, but that is
    opt-in: anything that builds the app (whose startup kicks off
    ``_init_diagnostics``) wrote into the developer's actual database. That was
    invisible while the default sat at ``data/diagnostics.db`` inside the repo;
    with the default in the shared fleet runtime-data root, a stray write lands
    beside every other app's live data.

    Patching ``DEFAULT_DB_PATH`` rather than ``_db_path`` is deliberate — the
    existing tests reset ``set_db_path(None)`` in their teardown, which falls
    back to the default, so the default is the layer that has to be safe.
    """
    from src.diagnostics import store

    monkeypatch.setattr(store, "DEFAULT_DB_PATH", tmp_path / "diagnostics.db")


@pytest.fixture(autouse=True)
def _isolate_resource_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the resource watch off the real history and off Telegram in every test.

    The watch's loop starts with the app, so a test that builds the app could
    otherwise write into the developer's runtime-data store or page the owner.
    A test that wants delivery injects its own sender.
    """
    from src.health.resources import resource_alert, resource_store, resource_watch

    monkeypatch.setattr(resource_store, "DEFAULT_DB_PATH", tmp_path / "resource_watch.sqlite3")
    # A hub-lifespan test that outlives the loop's boot delay (slow box) leaves a real-time sample
    # in the module singleton, which turns every later fixed-clock health verdict into "unknown".
    resource_watch.WATCH.reset()
    monkeypatch.setattr(resource_alert, "send_via_notify_script",
                        lambda text, cfg: (False, "Telegram is blocked in tests"))


@pytest.fixture(autouse=True)
def _isolate_port_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep the port watch off the real history, and its readings out of other tests' verdicts."""
    from src.health.ports import port_store, port_watch

    monkeypatch.setattr(port_store, "DEFAULT_DB_PATH", tmp_path / "port_watch.sqlite3")
    port_watch.WATCH.reset()
    yield
    port_watch.WATCH.reset()


@pytest.fixture(autouse=True)
def _isolate_docker_disk_watch(monkeypatch: pytest.MonkeyPatch):
    """Keep the real Docker data disk out of every test's health verdict.

    On the development box the disk is large enough to be a ``watch`` finding, so a
    hub-lifespan test that let the loop read it would change every later verdict.
    """
    from src.health.probes import docker_disk

    monkeypatch.setattr(docker_disk, "applies", lambda cfg: False)
    docker_disk.WATCH.reset()
    yield
    docker_disk.WATCH.reset()


@pytest.fixture(autouse=True)
def _isolate_tailscale_key_watch(monkeypatch: pytest.MonkeyPatch):
    """Keep the real tailnet out of every test: no ``tailscale`` spawn, no node names."""
    from src.health.probes import tailscale_keys

    monkeypatch.setattr(tailscale_keys, "read_status", lambda: (None, "tailscale is blocked in tests"))
    tailscale_keys.WATCH.reset()
    yield
    tailscale_keys.WATCH.reset()


def pytest_collection_modifyitems(items: list) -> None:
    """Run ``tests/e2e`` last in a combined run (issue #493).

    Playwright's *sync* API starts its own asyncio event loop on the main
    thread and drives it through a greenlet-based dispatcher fiber (see
    ``playwright/sync_api/_context_manager.py``'s ``__enter__``) whose
    ``run_until_complete`` frame stays alive on the OS thread for the whole
    life of the session-scoped ``playwright``/``browser`` fixtures — so
    ``asyncio.get_running_loop()`` keeps returning that loop on the main
    thread for the rest of the *process*, not just for the duration of one
    e2e test. Any later test that reaches for a bare ``asyncio.run(...)``
    (``tests/audio/test_audio_failover.py``, ``tests/unit/fleet/test_fleet_reconcile.py``,
    ``tests/test_model_failover.py``, ``tests/unit/process/test_server_lifecycle.py``)
    then trips ``asyncio.run()``'s "already running" guard — a different
    mechanism from the #416/#441 event-loop leaks those files were already
    cleared of (both explicitly scoped to ``--ignore=tests/e2e`` and ruled
    e2e out of scope).

    ``scripts/verify-before-ship.ps1`` already runs unit tests and
    ``tests/e2e`` as two separate ``pytest`` processes, so it never hits
    this. But a bare ``pytest -q`` — what ``testpaths = tests`` in
    ``pytest.ini`` deliberately collects, e2e included, so a bare invocation
    or an IDE runner works — shares one process, and ``tests/e2e`` sorts
    *first* alphabetically ("e2e" < "test_..."), so it always ran ahead of
    the affected files. Moving every ``tests/e2e`` item after every other
    item removes the hazard without touching Playwright or any affected
    test's ``asyncio.run()`` call site: nothing async-driven runs after
    ``tests/e2e`` in-process to trip the guard.
    """
    e2e_items = [item for item in items if "e2e" in item.path.parts]
    if not e2e_items:
        return
    other_items = [item for item in items if item not in e2e_items]
    items[:] = other_items + e2e_items


@pytest.fixture
def write_config(tmp_path, monkeypatch):
    """Write a throwaway ``models.yaml`` and point the config readers at it.

    Four test modules each carried their own ``_write_config`` /
    ``_patch_config_path`` pair — two of them with a comment saying they
    mirror ``test_model_registry.py``'s (#470). This is that pair, once:
    dump ``content`` to a temp ``models.yaml``, repoint both modules'
    ``CONFIG_PATH`` (each ``_load_config()`` reads the module attribute at
    call time, so no reload is needed) and drop ``host_profile``'s parsed
    cache so the next read actually re-parses the new file.

    Pass ``dirpath`` to write a *second* config in the same test — the file
    name is fixed, so a distinct directory is what makes it a distinct file.

    Pass ``machines`` to also write the gitignored identity overlay
    (``machines.local.yaml``) beside it (#525). ``host_profile.machines_path()``
    derives the overlay from ``CONFIG_PATH``'s directory, so a test that
    repoints the config to ``tmp_path`` gets *this* overlay or none at all —
    never the developer's real one. That is what keeps these tests hermetic.
    """
    from src import host_profile, model_registry

    def _write(content: dict, *, dirpath=None, machines: dict | None = None) -> Path:
        cfg = Path(dirpath or tmp_path) / "models.yaml"
        cfg.write_text(yaml.safe_dump(content), encoding="utf-8")
        if machines is not None:
            (cfg.parent / "machines.local.yaml").write_text(
                yaml.safe_dump(machines), encoding="utf-8"
            )
        monkeypatch.setattr(host_profile, "CONFIG_PATH", cfg)
        monkeypatch.setattr(model_registry, "CONFIG_PATH", cfg, raising=False)
        host_profile._CONFIG_CACHE.clear()
        return cfg

    return _write


@pytest.fixture
def config_with_example_identity(tmp_path, monkeypatch):
    """The pinned config (see ``pytest_configure``) paired with the *committed
    example* identity overlay, both in a temp dir (#525).

    Machine identity left the public config, so any test asserting on an
    address / magic-DNS name / SSH user has nothing to read from
    ``models.yaml`` alone — and must never read the developer's real
    ``machines.local.yaml`` either, or it passes locally and fails in a clean
    clone (exactly what happened when this change was first made).

    Copying the shipped ``config/machines.local.example.yaml`` — rather than
    inlining values here — means the tests and the example file cannot drift
    apart, and a broken example file fails the suite instead of only being
    discovered by the next person who clones.
    """
    from src import host_profile, model_registry

    src_dir = Path(host_profile.PROJECT_ROOT) / "config"
    cfg = tmp_path / "models.yaml"
    shutil.copyfile(_PINNED_CONFIG_DIR / "models.yaml", cfg)
    (tmp_path / "machines.local.yaml").write_text(
        (src_dir / "machines.local.example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(host_profile, "CONFIG_PATH", cfg)
    monkeypatch.setattr(model_registry, "CONFIG_PATH", cfg, raising=False)
    host_profile._CONFIG_CACHE.clear()
    yield cfg
    host_profile._CONFIG_CACHE.clear()


@pytest.fixture(autouse=True)
def _isolate_code_usage_history(tmp_path):
    """Point the Code-tab history snapshot at a per-test temp file (#280).

    ``get_summary()`` folds records into and reads synthetic records from
    ``data/code_usage_history.json`` — without this, unit tests would write
    into the repo's real snapshot and read the dev machine's history back
    into their assertions.
    """
    from src.usage import code_usage_history

    code_usage_history._reset_for_tests(tmp_path / "code_usage_history.json")
    yield
    code_usage_history._reset_for_tests(None)


@pytest.fixture(autouse=True)
def _isolate_token_history_cache(tmp_path):
    """Point the per-day token-history cache at a per-test temp file and keep
    a cold read from spawning a background rebuild over the dev machine's real
    logs. Tests drive a recalculation through ``_refresh_body()`` directly."""
    from src.usage import token_history

    token_history._reset_for_tests(tmp_path / "code_token_history.json")
    yield
    token_history._reset_for_tests(None)


@pytest.fixture(autouse=True)
def _isolate_session_database(tmp_path, monkeypatch):
    """Give every test its own session database and no Copilot read model, so none
    stores fixture transcripts in, or reads, the dev machine's real ones."""
    from src.usage.sessions import refresh, store

    monkeypatch.setenv(store.DB_ENV, str(tmp_path / "sessions-db" / "sessions.sqlite3"))
    monkeypatch.setenv(refresh.COPILOT_DB_ENV, str(tmp_path / "no-copilot.sqlite3"))
    store.STORE.__init__()
    refresh.REFRESH.reset()
    yield
    store.STORE.__init__()
    refresh.REFRESH.reset()


@pytest.fixture(autouse=True)
def _isolate_failover_record(tmp_path, monkeypatch):
    """Point failover's engine-started record at a per-test temp file, so no
    test reads or writes the dev machine's real runtime-data copy."""
    monkeypatch.setenv("LLM_HUB_FAILOVER_RECORD_PATH", str(tmp_path / "failover_engine_started.json"))


@pytest.fixture(autouse=True)
def _isolate_claude_code_otel_store(tmp_path, monkeypatch):
    """Point the OTel usage store at a per-test temp file (#280 follow-up).

    ``get_summary()`` tops Claude up with OTel deltas — without this, tests
    would read the dev machine's real ``data/telemetry`` history into their
    assertions.  Tests that want OTel data monkeypatch/write it themselves.
    """
    from src.usage import claude_code_otel as cco

    monkeypatch.setattr(cco, "_DATA_DIR", tmp_path / "telemetry")
    monkeypatch.setattr(cco, "_DATA_FILE", tmp_path / "telemetry" / "usage.jsonl")
    cco._reset_for_tests()
    yield
    cco._reset_for_tests()


@pytest.fixture(autouse=True)
def _isolate_code_usage_summary_cache():
    """Start every test with no built summary and the startup fill off —
    otherwise one test's summary answers the next test's request.
    """
    from src.usage import code_usage

    code_usage._reset_summary_snapshots_for_tests()
    yield
    code_usage._reset_summary_snapshots_for_tests()


@pytest.fixture(autouse=True)
def _hermetic_remote_probes(monkeypatch):
    """Keep unit tests off the real network and remote-stats caches clean (#396).

    ``remote_stats.dial_address`` now sits under every peer-connect path
    (model proxy, SSH ops, peer health), and for a host with a ``tailscale:``
    fallback a cache-miss resolve TCP-probes real addresses. Stubbing the
    lowest-level ``_probe_port`` to "nothing answers" makes every unstubbed
    resolve deterministically pick the LAN primary with zero sockets — tests
    that exercise the fallback itself monkeypatch ``_probe_liveness_ports``
    (or ``_probe_port``) on top of this. The per-host caches are cleared on
    both sides so a cached liveness/dial route never leaks between tests.
    """
    from src.fleet import remote_stats

    remote_stats._reset_stats_snapshots_for_tests()
    monkeypatch.setattr(remote_stats, "_probe_port", lambda address, port: False)
    caches = (
        remote_stats._liveness_cache,
        remote_stats._dormant_cache,
        remote_stats._dial_cache,
        remote_stats._active_route,
    )
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()
    remote_stats._reset_stats_snapshots_for_tests()


@pytest.fixture(autouse=True)
def _reset_shared_http_clients():
    """Reset the hub's shared httpx client singletons around every test.

    The hub reuses one pooled ``httpx.AsyncClient`` / ``httpx.Client`` across
    requests (issue #165) and caches it module-side. Tests that monkeypatch
    ``httpx.AsyncClient`` / ``httpx.Client`` to a fake need the cache cleared so
    ``get_async_client()`` / ``get_sync_client()`` reconstruct the patched class
    fresh, and so a real client built in one test never leaks into the next.
    """
    from src import http_client

    http_client._async_client = None
    http_client._sync_client = None
    yield
    http_client._async_client = None
    http_client._sync_client = None
