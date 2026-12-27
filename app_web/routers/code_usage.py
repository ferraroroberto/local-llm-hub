"""Code-usage tab API — host-side Claude Code session data.

Exposes a single summary endpoint that the SPA's ``Cld`` tab polls
every 30 s while visible.  All data comes from parsing the JSONL logs
Claude Code writes to ``~/.claude/projects/<encoded>/*.jsonl`` — nothing
touches the Claude binary or the request path.

Mounts under ``/admin/api/code``.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from src.concurrency.pools import HEAVY_READ, run_on
from src.usage.code_usage import _VALID_PERIODS, is_valid_vendor, summary_snapshot

logger = logging.getLogger(__name__)
router = APIRouter()


# ``response_model=None``: the annotation is a union with a Response subclass,
# which FastAPI cannot infer a response model from — the explicit opt-out keeps
# the hint (repo convention: type hints on every public function) without
# asking FastAPI to validate one branch of it.
@router.get("/usage/summary", response_model=None)
async def code_usage_summary(
    period: str = Query("today", description="today | week | month | all"),
    vendor: str = Query(
        "all", description="claude | codex | copilot | all | <agentsview agent>"
    ),
) -> dict | JSONResponse:
    """Return totals, per-model / per-project / per-vendor breakdowns, and
    recent sessions for the requested period and vendor.  Safe to call
    frequently: it never waits for a build.  It answers with the last built
    summary and a ``reading`` block (state, age) and rebuilds behind the reply;
    before the first build of a period/vendor the state is ``unknown`` and the
    reply has no figures.  The
    ``agentsview`` block carries the optional external
    AgentsView service's reachability + discovered gap-fill vendors —
    the Code-tab mirror of the Telemetry tab's ``langfuse_reachable``.

    A failure to build the summary is **not** a summary: it answers with HTTP
    503 rather than a 200 carrying empty totals.  The old shape let a
    caller that never read the ``error`` field render "could not load" as a
    zero-usage day — the fleet's recurring defect, an unresolved lookup folded
    into the passing state.  A non-2xx makes that mistake impossible to make
    by omission: every JSON client already raises on it.
    """
    from src.usage import agentsview_usage

    if period not in _VALID_PERIODS:
        period = "today"
    if not is_valid_vendor(vendor):
        vendor = "all"
    reading = await summary_snapshot(period, vendor).read()
    if reading.value is None and reading.error:
        # No `totals`/`by_*` keys at all — an empty breakdown is a *value*, and
        # emitting one here is what let the tab draw a flat zero chart over a
        # failed load. `detail` is what api.js's jsonApi surfaces to the user.
        # `reading.error` is the failure's type; the message is in the hub log.
        return JSONResponse(
            status_code=503,
            content={
                "period": period,
                "vendor": vendor,
                "error": reading.error,
                "detail": f"Could not build the code-usage summary: {reading.error} (see the hub log)",
            },
        )
    body = dict(reading.value or {"period": period, "vendor": vendor})
    body["reading"] = reading.meta()
    body["agentsview"] = agentsview_usage.status()
    return body


@router.get("/usage/history", response_model=None)
async def code_usage_history(
    from_: str | None = Query(
        None, alias="from", description="first UTC day, YYYY-MM-DD (default: 30 days back)"
    ),
    to: str | None = Query(None, description="last UTC day, YYYY-MM-DD (default: today)"),
    refresh: bool = Query(
        False, description="start a background recalculation; the answer is still the cache"
    ),
) -> dict | JSONResponse:
    """Per-day, per-agent token history from the last computed result.

    Never waits on a recalculation: the cache answers at once with its age,
    ``refresh=true`` starts a rebuild that replaces it when done, and a failed
    rebuild leaves the old result flagged ``stale``. A day with no
    measurement is ``unknown`` and an agent without token counts (Grok) is
    ``not_measured`` — never zero. See ``src/usage/token_history.py``.
    """
    from src.usage import token_history

    try:
        # Off the loop: the first read lazily loads the cache file.
        return await run_on(HEAVY_READ, token_history.get_history, from_, to, refresh)
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})


@router.get("/sessions/trends")
async def session_trends(
    period: str = Query("today", description="today | week | month | all"),
    agent: str = Query("all", description="claude | codex | copilot | pi | all"),
    model: str = Query("all", description="a model name from options.models"),
    project: str = Query("all", description="a project key from options.projects"),
) -> dict:
    """Context %, session length and cost over time from the session database, with
    the recent sessions behind them. Never waits for a refresh: it answers from the
    stored rows and starts one behind the reply when the last is over a minute old.
    ``database.state`` is ``empty`` before anything is stored and ``building`` until
    the first full pass ends. Carries no conversation text.
    """
    from src.usage.sessions import refresh, trends

    reading = await refresh.REFRESH.read()
    if period not in _VALID_PERIODS:
        period = "today"
    body = await run_on(HEAVY_READ, trends.get_trends, period, agent, model, project)
    body["reading"] = reading.meta()
    return body


@router.get("/sessions/{session}/curve", response_model=None)
async def session_curve(session: int) -> dict | JSONResponse:
    """One session's context % turn by turn, with its compactions. Carries no conversation text."""
    from src.usage.sessions import trends

    body = await run_on(HEAVY_READ, trends.get_curve, session)
    if body is None:
        # Rows get a new id when a session that is still running is parsed again.
        return JSONResponse(status_code=404, content={"detail": "This session was updated; reload the list."})
    return body


@router.get("/copilot/billing")
async def copilot_billing_summary() -> dict:
    """Return official per-day x per-model AI Credit spend from the GitHub
    billing API — authoritative $ totals, no session or
    project attribution. Degrades to ``{"available": False, "reason": ...}``
    when no PAT is configured or the account isn't on the enhanced billing
    platform; never errors.
    """
    from src.usage import copilot_billing

    try:
        return await copilot_billing.get_daily_credits()
    except Exception as exc:
        logger.warning("⚠️ copilot_billing_summary error: %s", exc, exc_info=True)
        return {
            "available": False,
            "reason": str(exc),
            "daily": [],
            "as_of": None,
        }
