"""Settings › Data structure: how the hub's own SQLite files are built.

  * ``GET /api/schema`` — per database: its tables, columns, indexes and links,
    or ``state: "unknown"`` with a reason. Never a row of data and never a path.

The reading is the vendored ``src/schema_routes.py``'s: read-only, creating no
file beside a database. Its own router runs on the event loop's shared pool and
takes a fixed list, so this one calls its payload function on a named pool and
asks each store where its file is at request time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Request, Response

from src.concurrency.pools import HEAVY_READ, run_on
from src.diagnostics import store as diagnostics_store
from src.fleet import mac_results_store
from src.health.ports.port_store import PortStore
from src.health.resources.resource_store import ResourceStore
from src.schema_routes import SchemaDatabase, database_payload
from src.usage.sessions import store as session_store

router = APIRouter()


def databases(usage_db: Path) -> List[SchemaDatabase]:
    """The hub's runtime databases, each at the path its writer uses."""
    return [
        SchemaDatabase("diagnostics", "Diagnostics", diagnostics_store.db_path()),
        SchemaDatabase("usage-log", "Usage log", usage_db),
        SchemaDatabase("resource-watch", "Resource watch", ResourceStore().path),
        SchemaDatabase("port-watch", "Port watch", PortStore().path),
        SchemaDatabase("mac-results", "Mac results", mac_results_store.db_path()),
        SchemaDatabase("sessions", "Coding-agent sessions", session_store.db_path()),
    ]


def _read(usage_db: Path) -> List[Dict[str, Any]]:
    return [database_payload(database) for database in databases(usage_db)]


@router.get("/api/schema")
async def schema(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"databases": await run_on(HEAVY_READ, _read, request.app.state.usage_db_path)}
