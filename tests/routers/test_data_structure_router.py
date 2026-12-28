"""GET /admin/api/schema: the Settings › Data structure rows' backend."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app_web import server as admin_server
from app_web.routers import data_structure
from src.diagnostics import store as diagnostics_store
from src.fleet import mac_results_store
from src.health.ports import port_store
from src.health.resources import resource_store

ROW_VALUE = "a-value-from-a-row"


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Every store pointed at ``tmp_path``; the app reads them from there."""
    monkeypatch.setattr(diagnostics_store, "_db_path", tmp_path / "diagnostics.db")
    monkeypatch.setattr(resource_store, "DEFAULT_DB_PATH", tmp_path / "resource.sqlite3")
    monkeypatch.setattr(port_store, "DEFAULT_DB_PATH", tmp_path / "port.sqlite3")
    monkeypatch.setenv(mac_results_store.DB_ENV, str(tmp_path / "mac.sqlite3"))
    # Only the router's path moves, to where the file snapshot sees it. A session refresh
    # left running by an earlier test follows the env var into sessions-db/, which it skips.
    monkeypatch.setattr(
        data_structure, "session_store", SimpleNamespace(db_path=lambda: tmp_path / "sessions.sqlite3")
    )
    app = admin_server.create_app()
    app.state.usage_db_path = tmp_path / "usage.sqlite3"
    return tmp_path, TestClient(app)


def _files(folder):
    return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}


def test_the_hubs_databases_read_as_structure_with_no_row_and_no_new_file(data):
    folder, client = data
    # Written by the stores themselves; diagnostics.db is a closed WAL database,
    # the case where a plain read-only open would create -wal and -shm beside it.
    with diagnostics_store.connect():
        pass
    resource_store.ResourceStore().add_sample({"ts": 1.0, "note": ROW_VALUE}, keep_days=1.0)
    port_store.PortStore().add_sample({"ts": 1.0, "note": ROW_VALUE}, keep_hours=1.0)
    mac_results_store.connect().close()
    # A session refresh left running by an earlier test can create this folder here.
    (folder / "sessions-db").mkdir(exist_ok=True)
    before = _files(folder)

    reply = client.get("/api/schema")

    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    found = {entry["id"]: entry for entry in reply.json()["databases"]}
    assert list(found) == ["diagnostics", "usage-log", "resource-watch", "port-watch", "mac-results", "sessions"]
    written = ["diagnostics", "resource-watch", "port-watch", "mac-results"]
    assert [found[key]["state"] for key in written] == ["ok"] * len(written)
    assert "samples" in [table["name"] for table in found["resource-watch"]["tables"]]
    # Never written, so unknown, never an empty database, and not created by asking.
    usage = found["usage-log"]
    assert (usage["state"], usage["reason"], usage["tables"]) == ("unknown", "missing", None)
    assert ROW_VALUE not in reply.text
    assert json.dumps(str(folder))[1:-1] not in reply.text
    assert _files(folder) == before
