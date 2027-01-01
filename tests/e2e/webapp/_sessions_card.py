"""The Code tab's Sessions card, as phases ``test_code_usage_tab.py`` runs on its own pages."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from tests.e2e._flow import PHONE, fulfil_json

PANE_TIMEOUT = 10000


def the_sessions_card_says_it_has_nothing(page, mark):
    """The test hub's session database is empty: the card says so, with no zeroes."""
    page.wait_for_selector("#sessEmpty", state="visible", timeout=PANE_TIMEOUT)
    assert page.locator("#sessBody").is_hidden()
    mark("code-usage.sessions-trend-empty")


def _sessions_body(**over):
    figures = {"median_pct": 12.5, "peak_pct": 41.0, "known_turns": 9, "unknown_turns": 1,
               "above_20_share": 33.3, "above_30_share": 11.1, "cost": 4.2, "unpriced_turns": 0,
               "sessions": 2, "median_minutes": 8.0, "median_turns": 4}
    gap = {**figures, "median_pct": None, "peak_pct": None, "cost": None, "median_minutes": None}
    session = {"agent": "claude", "models": ["claude-opus-5.6"], "started_at": "2026-10-11T08:00:00+00:00",
               "ended_at": "2026-10-11T09:00:00+00:00", "active_s": 600, "turns": 3, "cost": 1.0,
               "subagent_cost": 0.5, "avg_pct": 20.0, "compactions": 1}
    return {
        "bucket": "day", "totals": figures,
        "series": [{"label": "Oct 10", **figures}, {"label": "Oct 11", **gap}, {"label": "Oct 12", **figures}],
        "options": {"models": ["claude-opus-5.6"], "projects": [{"key": "E--automation-demo", "name": "demo"}]},
        "sessions": [{"id": 7, "project": "demo", "peak_pct": 41.0, **session},
                     {"id": 8, "project": "other", "peak_pct": None, **session}],
        "database": {"state": "complete", "refreshed_at": None, "notes": {}, "problem": None},
        "reading": {"state": "current", "age_seconds": 1, "built_at": None, "error": None}, **over,
    }


_CURVE = {"agent": "claude", "project": "demo", "turns": [
    {"ts": "2026-10-11T08:00:00+00:00", "model": "claude-opus-5.6", "active_s": 1, "context_tokens": 100000,
     "context_window": 1000000, "context_pct": pct, "cost": 1, "compactions": marks}
    for pct, marks in ((10.0, 0), (41.0, 1), (None, 0))]}

_SESSION_CHART = """id => {
    const c = Chart.getChart(document.getElementById(id));
    return c && {sets: c.data.datasets.map(d => [d.label, d.type, d.data]), points: c.data.datasets[0].pointStyle};
}"""


def the_sessions_card_charts_context_length_and_cost(page, admin_url, mark):
    asked = []

    def _trends(route):
        asked.append(parse_qs(urlparse(route.request.url).query))
        fulfil_json(route, _sessions_body())

    page.route("**/api/code/sessions/trends*", _trends)
    page.route("**/api/code/sessions/*/curve", lambda route: fulfil_json(route, _CURVE))
    page.set_viewport_size(PHONE)
    page.goto(admin_url, wait_until="domcontentloaded")
    page.click("#tabCodeUsage")
    drawn = "id => typeof Chart !== 'undefined' && !!Chart.getChart(document.getElementById(id))"
    page.wait_for_function(drawn, arg="sessChart", timeout=PANE_TIMEOUT)

    sets = page.evaluate(_SESSION_CHART, "sessChart")["sets"]
    # A day with nothing known is a gap in the line, never a zero.
    assert sets[0] == ["Median", "line", [12.5, None, 12.5]], sets
    assert [s[0] for s in sets] == ["Median", "Peak", "20% mark", "30% mark"], sets
    summary = page.locator("#sessSummary").inner_text()
    assert "Median 12.5%" in summary and "1 unknown" in summary, summary
    # The closing row ends the card on three sides, and the card clips its fill to the corners.
    edges = page.evaluate("""() => {
        const card = document.getElementById('sessCard'), c = card.getBoundingClientRect();
        const r = card.querySelector('.cld-links > .action-row').getBoundingClientRect();
        return {gaps: [r.left - c.left, c.right - r.right, c.bottom - r.bottom].map(Math.round),
                overflow: getComputedStyle(card).overflow};
    }""")
    assert edges == {"gaps": [1, 1, 1], "overflow": "hidden"}, edges  # 1px is the card's border
    mark("code-usage.sessions-trend")

    for metric, label in (("length", "Median minutes"), ("cost", "Cost")):
        page.click(f"#sessMetric button[data-metric='{metric}']")
        page.wait_for_function(
            "want => Chart.getChart(document.getElementById('sessChart')).data.datasets[0].label === want",
            arg=label, timeout=PANE_TIMEOUT)

    page.select_option("#sessProject", "E--automation-demo")
    page.select_option("#sessModel", "claude-opus-5.6")
    page.wait_for_timeout(200)
    assert asked[0]["project"] == ["all"] and asked[0]["agent"] == ["all"], asked[0]
    assert asked[-1]["project"] == ["E--automation-demo"] and asked[-1]["model"] == ["claude-opus-5.6"], asked[-1]

    page.click("#sessOpenBtn")
    page.wait_for_function(drawn, arg="sessCurve", timeout=PANE_TIMEOUT)
    curve = page.evaluate(_SESSION_CHART, "sessCurve")
    assert curve["sets"][0][2] == [10, 41, None], curve
    assert curve["points"] == ["circle", "rectRot", "circle"], curve  # the compacted turn is marked
    assert "average 25.5%" in page.locator("#sessCurveNote").inner_text()
    rows = page.locator("#sessList .action-row")
    assert rows.count() == 2 and "peak 41%" in rows.nth(0).inner_text() and "peak —" in rows.nth(1).inner_text()
    overflow = page.evaluate("document.querySelector('#sessSheet').scrollWidth - document.querySelector('#sessSheet').clientWidth")
    assert overflow <= 0, f"the session sheet scrolls sideways by {overflow}px"
    # A long list scrolls under the curve, so the chart a row draws stays in view.
    page.evaluate("""() => { const l = document.querySelector('#sessList');
        l.innerHTML = l.innerHTML.repeat(12); l.lastElementChild.scrollIntoView(); }""")
    box = page.locator("#sessCurve").bounding_box()
    assert box and box["y"] >= 0, f"the curve scrolled away with the list: {box}"
    mark("code-usage.session-curve-sheet")
