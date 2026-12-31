"""On-demand machine diagnostics API — behind the Machines tab's
diagnostics modal.

  * ``GET  /admin/api/diagnostics/status``       — is a capture running, plus settings
  * ``POST /admin/api/diagnostics/start``        — begin a timed capture
  * ``POST /admin/api/diagnostics/snapshot``     — one-shot sample
  * ``POST /admin/api/diagnostics/stop``         — stop the active capture
  * ``POST /admin/api/diagnostics/ingest``       — ingest a portable foreign capture
  * ``GET  /admin/api/diagnostics/runs``         — past runs, newest first
  * ``GET  /admin/api/diagnostics/runs/{id}``    — the summary digest
  * ``GET  /admin/api/diagnostics/runs/{id}/drift``  — delta vs the baseline
  * ``GET  /admin/api/diagnostics/runs/{id}/report``  — LLM-ready markdown
  * ``GET  /admin/api/diagnostics/runs/{id}/export``  — raw JSON for mining
  * ``POST /admin/api/diagnostics/runs/{id}/baseline`` — mark as baseline
  * ``DELETE /admin/api/diagnostics/runs/{id}``  — drop a run and its rows
  * ``PUT  /admin/api/diagnostics/settings``     — retention, scheduled snapshot, lane sampling
  * ``GET  /admin/api/diagnostics/lanes``        — what each lane uses right now, from memory
  * ``GET  /admin/api/diagnostics/lanes/totals`` — per lane, gate stage, Job and app over a window
  * ``GET  /admin/api/diagnostics/lanes/history`` — one lane's timeline

Reads ride the loopback-bypass middleware like the other admin reads. Start /
stop / delete change real state, so they ride the normal auth — the same
stance ``machines.py`` takes for its power actions.
"""

from __future__ import annotations

import functools
import logging
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import PlainTextResponse

from app_web.routers._helpers import maybe_json
from src.concurrency.pools import ACTION, HEAVY_READ, run_on
from src.diagnostics import ingest, report, rules, sampler, store
from src.diagnostics import settings as diag_settings
from src.diagnostics.lanes import history as lane_history
from src.diagnostics.lanes.sampler import SAMPLER as LANE_SAMPLER

logger = logging.getLogger(__name__)
router = APIRouter()


def _settings_payload() -> Dict[str, Any]:
    cfg = diag_settings.load_settings()
    return {
        **cfg.as_dict(),
        "scheduled_active": sampler.scheduled_active(),
        "db_size_bytes": store.db_size_bytes(),
    }


@router.get("/api/diagnostics/status")
async def diagnostics_status() -> Dict[str, Any]:
    """Live capture progress (or ``null``) plus the current settings."""
    active = sampler.active_run()
    return {
        "capturing": active is not None,
        "active": active.as_dict() if active else None,
        "settings": _settings_payload(),
        "limits": {
            "min_interval_s": sampler.MIN_INTERVAL_S,
            "max_interval_s": sampler.MAX_INTERVAL_S,
            "max_duration_s": sampler.MAX_DURATION_S,
        },
    }


@router.post("/api/diagnostics/start")
async def diagnostics_start(request: Request) -> Dict[str, Any]:
    body = await maybe_json(request)
    cfg = diag_settings.load_settings()
    try:
        interval = float(body.get("interval_s", sampler.DEFAULT_INTERVAL_S))
        raw_duration = body.get("duration_s", sampler.DEFAULT_DURATION_S)
        duration = None if raw_duration is None else float(raw_duration)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="interval_s and duration_s must be numbers")

    try:
        active = await sampler.start_run(
            interval_s=interval, duration_s=duration,
            trigger="manual", retention_days=cfg.retention_days,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    logger.info("🔬 /admin/api/diagnostics/start -> %s", active["run_id"])
    return {"ok": True, "active": active}


@router.post("/api/diagnostics/snapshot")
async def diagnostics_snapshot() -> Dict[str, Any]:
    cfg = diag_settings.load_settings()
    try:
        result = await sampler.one_shot(retention_days=cfg.retention_days)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ diagnostics snapshot failed: %s", exc)
        raise HTTPException(status_code=500, detail="snapshot failed")
    logger.info("🔬 /admin/api/diagnostics/snapshot -> %s", result["run_id"])
    return {"ok": True, **result}


@router.post("/api/diagnostics/stop")
async def diagnostics_stop() -> Dict[str, Any]:
    result = await sampler.stop_run()
    logger.info("🔬 /admin/api/diagnostics/stop -> %s", result)
    return {"ok": True, **result}


@router.post("/api/diagnostics/ingest")
async def diagnostics_ingest(request: Request) -> Dict[str, Any]:
    """Ingest a portable capture (``scripts/portable_capture.py`` output) from a
    hub-less machine as an ordinary run — the native-path symmetry for the SSH
    delivery. The heavy lifting (attribution, coverage, verdict) runs in
    ``ingest.ingest_payload``; this just carries the JSON in and the run id out."""
    body = await maybe_json(request)
    if isinstance(body, dict) and isinstance(body.get("payload"), dict):
        payload, machine = body["payload"], body.get("machine")
    else:
        payload, machine = body, None
    try:
        run_id = await run_on(ACTION, ingest.ingest_payload, payload, machine=machine)
    except ingest.IngestError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ diagnostics ingest failed: %s", exc)
        raise HTTPException(status_code=500, detail="ingest failed")
    logger.info("📥 /admin/api/diagnostics/ingest -> %s", run_id)
    return {"ok": True, "run_id": run_id}


@router.get("/api/diagnostics/runs")
async def diagnostics_runs(limit: int = 50) -> Dict[str, Any]:
    runs = await run_on(HEAVY_READ, store.list_runs, max(1, min(500, limit)))
    return {"runs": runs}


@router.get("/api/diagnostics/runs/{run_id}")
async def diagnostics_run_summary(run_id: str) -> Dict[str, Any]:
    data = await run_on(HEAVY_READ, report.summary, run_id)
    if data is None:
        raise HTTPException(status_code=404, detail="unknown run")
    return data


@router.get("/api/diagnostics/runs/{run_id}/drift")
async def diagnostics_run_drift(run_id: str) -> Dict[str, Any]:
    data = await run_on(HEAVY_READ, report.drift, run_id)
    if data is None:
        raise HTTPException(status_code=404, detail="unknown run")
    return data


@router.get("/api/diagnostics/runs/{run_id}/report", response_class=PlainTextResponse)
async def diagnostics_run_report(run_id: str) -> PlainTextResponse:
    """The markdown health report — served as a download so it can be pasted
    into an LLM session or kept alongside other artefacts."""
    text = await run_on(HEAVY_READ, report.markdown_report, run_id)
    if text is None:
        raise HTTPException(status_code=404, detail="unknown run")
    return PlainTextResponse(
        text, media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="diagnostics-{run_id}.md"'},
    )


@router.get("/api/diagnostics/runs/{run_id}/export")
async def diagnostics_run_export(run_id: str) -> Dict[str, Any]:
    """Every stored row for one run — the offline-mining payload.

    JSON rather than the raw ``.db`` on purpose: a single run exports as a
    self-describing document, while shipping the whole database would hand
    over every *other* run on the machine as well."""
    run = await run_on(HEAVY_READ, store.get_run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    samples = await run_on(HEAVY_READ, store.samples, run_id)
    processes = await run_on(HEAVY_READ, store.process_aggregates, run_id)
    apps = await run_on(HEAVY_READ, store.app_aggregates, run_id)
    ports = await run_on(HEAVY_READ, store.listening_ports, run_id)
    timeline = await run_on(HEAVY_READ, store.process_count_timeline, run_id)
    return {
        "run": run, "samples": samples, "process_aggregates": processes,
        "app_aggregates": apps, "ports": ports, "process_timeline": timeline,
    }


@router.post("/api/diagnostics/runs/{run_id}/baseline")
async def diagnostics_set_baseline(run_id: str) -> Dict[str, Any]:
    try:
        await run_on(ACTION, store.set_baseline, run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown run")
    logger.info("📌 diagnostics baseline set to %s", run_id)
    return {"ok": True, "run_id": run_id}


@router.post("/api/diagnostics/runs/{run_id}/evaluate")
async def diagnostics_reevaluate(run_id: str) -> Dict[str, Any]:
    """Re-run the verdict against current thresholds — the point of keeping
    rules in a config file is being able to retune and re-judge old runs."""
    run = await run_on(HEAVY_READ, store.get_run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    if run.get("status") == "pruned":
        # `store.prune` already deleted this run's sample rows and promises to
        # keep its saved verdict forever — re-evaluating with no rows left
        # would overwrite that verdict with "not_evaluated".
        raise HTTPException(
            status_code=409,
            detail="run's raw samples were pruned; its saved verdict is final",
        )
    await run_on(ACTION, rules.reload_thresholds)
    result = await run_on(ACTION, rules.evaluate_and_save, run_id)
    return {"ok": True, **result}


@router.delete("/api/diagnostics/runs/{run_id}")
async def diagnostics_delete_run(run_id: str) -> Dict[str, Any]:
    run = await run_on(HEAVY_READ, store.get_run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    await run_on(ACTION, store.delete_run, run_id)
    logger.info("🗑️ diagnostics run deleted: %s", run_id)
    return {"ok": True}


@router.put("/api/diagnostics/settings")
async def diagnostics_save_settings(request: Request) -> Dict[str, Any]:
    body = await maybe_json(request)
    try:
        clean = await run_on(ACTION, diag_settings.save_settings, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Apply the schedule change immediately — a toggle the user has to
    # restart the hub to activate is a toggle that lies.
    if clean.scheduled_enabled:
        await sampler.start_scheduled_snapshots(
            clean.scheduled_interval_hours, retention_days=clean.retention_days,
        )
    else:
        await sampler.stop_scheduled_snapshots()
    return {"ok": True, "settings": _settings_payload()}


@router.get("/api/diagnostics/lanes")
async def diagnostics_lanes() -> Dict[str, Any]:
    """The last sample: every lane, then every Job, app and what has no known owner, and the CPU by owner type.
    In memory only, so it is cheap to poll."""
    return LANE_SAMPLER.current()


def _window(hours: float) -> float:
    longest = diag_settings.load_settings().lane_history_days * 24.0
    if not 0 < hours <= longest:
        raise HTTPException(status_code=400, detail=f"hours must be above 0 and at most {longest:g}")
    return hours


@router.get("/api/diagnostics/lanes/totals")
async def diagnostics_lane_totals(hours: float = 24.0) -> Dict[str, Any]:
    return await run_on(HEAVY_READ, lane_history.totals, _window(hours))


@router.get("/api/diagnostics/lanes/history")
async def diagnostics_lane_history(key: str, hours: float = 24.0, stage: str = "", raw: bool = False) -> Dict[str, Any]:
    """One lane's (or Job's or app's) timeline by its ``key``: a point per minute, or per sample with ``raw``."""
    window = _window(hours)
    if raw and window > lane_history.MAX_RAW_HOURS:
        raise HTTPException(status_code=400, detail=f"raw samples are served for at most {lane_history.MAX_RAW_HOURS:g} hours")
    points = await run_on(HEAVY_READ, functools.partial(lane_history.series, stage=stage, raw=raw), key, window)
    return {"key": key, "stage": stage, "hours": window, "resolution": "sample" if raw else "minute", "points": points}
