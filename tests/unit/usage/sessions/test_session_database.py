"""The session database, from transcripts on disk to the figures the Code tab shows.

Transcripts are written to a temp folder and read through the real parsers, so the one
walk, the store and the queries are exercised together.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.usage import code_usage, codex_usage, pi_usage
from src.usage.sessions import context_window, refresh, store, trends

REPO = Path(__file__).resolve().parents[4]
START = datetime.now(tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _at(seconds: int) -> str:
    return (START + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _user(text, at, **extra):
    return {"type": "user", "timestamp": _at(at), "sessionId": "s1",
            "message": {"role": "user", "content": text}, **extra}


def _call(call_id, at, blocks, *, model="claude-opus-5-6", tokens=(10, 5, 1000, 200_000), **extra):
    i, o, write, read = tokens
    return {"type": "assistant", "timestamp": _at(at), "sessionId": "s1", "message": {
        "id": call_id, "model": model, "content": blocks,
        "usage": {"input_tokens": i, "output_tokens": o, "cache_creation_input_tokens": write,
                  "cache_read_input_tokens": read}}, **extra}


def _write(path: Path, entries) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    return path


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Empty agent folders under a temp home, with cold parser caches."""
    out = {}
    for name, module, attr in (("claude", code_usage, "_CLAUDE_PROJECTS_DIR"),
                               ("codex", codex_usage, "_CODEX_SESSIONS_DIR"),
                               ("pi", pi_usage, "_PI_SESSIONS_DIR")):
        out[name] = tmp_path / name
        out[name].mkdir()
        monkeypatch.setattr(module, attr, out[name])
        monkeypatch.setattr(module, "_file_cache", {})
    return out


def _rows(sql):
    conn = store.STORE.reader()
    assert conn is not None
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


TEXT = {"type": "text", "text": "first answer"}
TOOL = {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "SECRET-COMMAND"}}
SESSION = [
    _user("fix the bug<system-reminder>INJECTED</system-reminder>", 0),
    _call("m1", 10, [{"type": "thinking", "thinking": "SECRET-THOUGHT"}]),
    _call("m1", 11, [TOOL]),
    _user([{"type": "tool_result", "content": "SECRET-OUTPUT"}], 20),
    {"type": "system", "subtype": "compact_boundary", "timestamp": _at(25)},
    _user("SUMMARY", 26, isCompactSummary=True),
    _call("m2", 60, [{"type": "text", "text": "done"}], tokens=(10, 5, 0, 350_000)),
    _user("<command-name>/model</command-name>", 1000),
    _user("<local-command-stdout>SECRET-STDOUT</local-command-stdout>", 1001),
    _user("and now?", 5000),
    _call("m3", 5030, [TEXT], model="claude-mystery-9"),
]


def test_a_claude_session_becomes_turns_with_text_tokens_and_context(homes):
    _write(homes["claude"] / "E--automation-demo" / "s1.jsonl", SESSION)
    refresh.refresh()

    first, second = _rows("SELECT * FROM turns ORDER BY ord")
    assert (first["prompt"], first["reply"]) == ("fix the bug", "done")
    # m1 spans two entries that repeat its usage: two calls, not three.
    assert first["calls"] == 2
    assert first["cache_read_tokens"] == 550_000
    assert first["context_tokens"] == 350_010  # the largest call, not the sum
    assert first["context_pct"] == 35.0
    assert first["compactions"] == 1
    assert first["active_s"] == 45  # 11 s to m1, then 34 s from the harness entry at 26 s to m2
    assert first["cost"] > 0
    # A model with no known window or price is unknown, never zero; the idle hour is not active time.
    assert second["prompt"].endswith("and now?")
    assert second["context_pct"] is None and second["context_window"] is None
    assert second["cost"] is None
    assert second["active_s"] == 30

    (session,) = _rows("SELECT * FROM sessions")
    assert (session["session_id"], session["project"], session["turns"]) == ("s1", "demo", 2)
    assert (session["peak_pct"], session["unknown_pct_turns"], session["turns_above_30"]) == (35.0, 1, 1)
    assert session["unpriced_turns"] == 1
    raw = b"".join(p.read_bytes() for p in store.db_path().parent.iterdir())  # WAL file included
    for dropped in (b"SECRET", b"INJECTED", b"SUMMARY"):
        assert dropped not in raw


def test_a_subagent_adds_cost_but_not_context_or_length(homes):
    project = homes["claude"] / "E--automation-demo"
    _write(project / "s1.jsonl", SESSION[:3])
    _write(project / "s1" / "subagents" / "agent-a.jsonl", [
        _user("brief", 1, isSidechain=True),
        _call("x1", 900, [TEXT], tokens=(0, 5, 0, 900_000), isSidechain=True),
    ])
    refresh.refresh()

    assert [r["parent_id"] for r in _rows("SELECT parent_id FROM sessions ORDER BY id")].count("s1") == 1
    body = trends.get_trends("today")
    assert body["totals"]["peak_pct"] == 20.1
    assert body["totals"]["sessions"] == 1
    (session,) = body["sessions"]
    assert session["subagent_cost"] > 0
    assert body["totals"]["cost"] == pytest.approx(session["cost"] + session["subagent_cost"])


def test_a_programs_one_shot_completion_counts_towards_cost_only(homes):
    project = homes["claude"] / "E--automation-demo"
    one_call = [_user("translate", 0, entrypoint="sdk-cli"), _call("a1", 5, [TEXT], entrypoint="sdk-cli")]
    _write(project / "one.jsonl", one_call)
    more = [_call(f"a{n}", 5 + n, [TEXT], tokens=(0, 1, 0, 300_000)) for n in (2, 3, 4)]
    _write(project / "reads-a-file.jsonl", [*one_call, *more[:2]])
    _write(project / "agentic.jsonl", [*one_call, *more])
    refresh.refresh()

    body = trends.get_trends("today")
    assert (body["totals"]["sessions"], body["totals"]["one_shot_sessions"]) == (1, 2)
    assert body["totals"]["known_turns"] == 1 and body["totals"]["median_pct"] == 30.0
    assert [s["turns"] for s in body["sessions"]] == [1]
    assert body["totals"]["cost"] > body["sessions"][0]["cost"]


def test_codex_and_pi_turns(homes):
    usage = {"input_tokens": 105_000, "cached_input_tokens": 100_000, "output_tokens": 7}
    _write(homes["codex"] / "2026" / "rollout-1.jsonl", [
        {"type": "session_meta", "timestamp": _at(0), "payload": {"id": "c1", "cwd": "E:\\sample\\demo"}},
        {"type": "turn_context", "timestamp": _at(0), "payload": {"model": "gpt-5.5"}},
        {"type": "response_item", "timestamp": _at(0),
         "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "INJECTED"}]}},
        {"type": "event_msg", "timestamp": _at(1), "payload": {"type": "user_message", "message": "ask"}},
        {"type": "compacted", "timestamp": _at(2), "payload": {}},
        {"type": "event_msg", "timestamp": _at(2), "payload": {"type": "context_compacted"}},
        {"type": "event_msg", "timestamp": _at(5), "payload": {"type": "token_count", "info": {"last_token_usage": usage}}},
        {"type": "event_msg", "timestamp": _at(6), "payload": {"type": "task_complete", "last_agent_message": "answer"}},
    ])
    _write(homes["pi"] / "demo" / "p.jsonl", [
        {"type": "session", "id": "p1", "cwd": "E:\\sample\\demo", "timestamp": _at(0)},
        {"type": "message", "timestamp": _at(1), "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "message", "timestamp": _at(3), "message": {
            "role": "assistant", "model": "gpt-5.5", "content": [{"type": "text", "text": "hello"}],
            "usage": {"input": 4000, "output": 2, "cacheRead": 101_000, "cacheWrite": 0, "cost": {"total": 0.25}}}},
    ])
    refresh.refresh()

    codex, pi = _rows("SELECT t.*, s.agent FROM turns t JOIN sessions s ON s.id = t.session ORDER BY s.agent")
    assert (codex["prompt"], codex["reply"], codex["compactions"]) == ("ask", "answer", 1)
    assert (codex["input_tokens"], codex["cache_read_tokens"]) == (5000, 100_000)
    assert codex["context_pct"] == pi["context_pct"] == 10.0  # cached tokens counted once in both
    assert (pi["prompt"], pi["reply"], pi["cost"]) == ("hi", "hello", 0.25)


def test_copilot_comes_from_its_apps_read_model(homes, tmp_path, monkeypatch):
    source = tmp_path / "copilot.sqlite3"
    conn = sqlite3.connect(source)
    columns = ("session_id, project_key, project_name, project_path, ts, message, model, prompt_tokens,"
               " cache_read_tokens, cache_write_tokens, completion_tokens, credits, context_tokens,"
               " elapsed_ms, counted, ts_epoch, ord")
    conn.executescript(f"CREATE TABLE meta (key, value); INSERT INTO meta VALUES ('scan', 'a');"
                       f"CREATE TABLE records ({columns}); PRAGMA user_version = 2;")
    row = ("k1", "e:\\sample\\demo", "demo", "e:\\sample\\demo", START.isoformat(), "ask", "GPT-5 mini",
           300, 700, 100, 5, 50.0, 100_000, 2000, 1, START.timestamp(), 0)
    conn.execute(f"INSERT INTO records VALUES ({','.join('?' * 17)})", row)
    conn.execute(f"INSERT INTO records VALUES ({','.join('?' * 17)})", (*row[:14], 0, *row[15:]))  # a copy
    conn.commit()
    conn.close()
    monkeypatch.setenv(refresh.COPILOT_DB_ENV, str(source))
    refresh.refresh()

    (turn,) = _rows("SELECT t.*, s.project_key FROM turns t JOIN sessions s ON s.id = t.session")
    assert (turn["model"], turn["context_pct"], turn["cost"]) == ("gpt-5-mini", 25.0, 0.5)
    assert (turn["input_tokens"], turn["cache_write_tokens"], turn["project_key"]) == (200, 100, "E--sample-demo")
    assert turn["reply"] is None and turn["compactions"] is None

    conn = sqlite3.connect(source)
    conn.execute("PRAGMA user_version = 9")
    conn.commit()
    conn.close()
    refresh.refresh()
    assert "schema 9" in trends.get_trends("today", "copilot")["database"]["notes"]["copilot"]
    assert len(_rows("SELECT 1 FROM turns")) == 1  # an unreadable source keeps its rows


def test_only_changed_files_are_parsed_and_deleted_ones_drop(homes, monkeypatch):
    kept = _write(homes["claude"] / "E--automation-demo" / "s1.jsonl", SESSION)
    gone = _write(homes["claude"] / "E--automation-demo" / "s2.jsonl", SESSION[:3])
    refresh.refresh()
    # A new process: cold parser cache, same database.
    monkeypatch.setattr(code_usage, "_file_cache", {})
    store.STORE.__init__()
    written = []
    real = store.STORE.put
    monkeypatch.setattr(store.STORE, "put", lambda key, *a: (written.append(key), real(key, *a)))
    refresh.refresh()
    assert written == []

    _write(kept, [*SESSION, _user("more", 6000), _call("m9", 6010, [TEXT])])
    gone.unlink()
    refresh.refresh()
    assert written == [str(kept)]
    assert [r["turns"] for r in _rows("SELECT turns FROM sessions")] == [3]


def test_a_missing_agent_folder_is_not_read_as_deleted_transcripts(homes, monkeypatch, tmp_path):
    _write(homes["claude"] / "E--automation-demo" / "s1.jsonl", SESSION)
    refresh.refresh()
    monkeypatch.setattr(code_usage, "_CLAUDE_PROJECTS_DIR", tmp_path / "unmounted")
    refresh.refresh()
    assert len(_rows("SELECT 1 FROM sessions")) == 1


@pytest.mark.parametrize("damage", ["deleted", "corrupt", "other schema"])
def test_the_database_rebuilds_from_the_transcripts(homes, damage):
    _write(homes["claude"] / "E--automation-demo" / "s1.jsonl", SESSION)
    refresh.refresh()
    before = _rows("SELECT prompt, reply, cost, context_pct FROM turns")
    path = store.db_path()
    if damage == "deleted":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"not a database" * 500)
        store.STORE.__init__()
    else:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        store.STORE.__init__()
    refresh.refresh()  # the parser cache is warm: the lost database alone makes it read again
    assert _rows("SELECT prompt, reply, cost, context_pct FROM turns") == before
    assert path.with_name(path.name + ".bad").exists() == (damage != "deleted")


def test_an_unusable_database_never_breaks_the_usage_totals(homes, monkeypatch, tmp_path):
    _write(homes["claude"] / "E--automation-demo" / "s1.jsonl", SESSION)
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv(store.DB_ENV, str(tmp_path / "file" / "sessions.sqlite3"))
    assert code_usage.get_summary("all", "claude")["totals"]["requests"] == 4
    body = trends.get_trends("today")
    assert body["database"]["state"] == "empty" and body["database"]["problem"]


def test_trends_filter_and_curve(homes):
    _write(homes["claude"] / "E--automation-demo" / "s1.jsonl", SESSION)
    refresh.refresh()
    body = trends.get_trends("week")
    assert (body["bucket"], len(body["series"])) == ("week", 12)
    assert body["series"][-1]["median_pct"] == 35.0 and body["series"][0]["median_pct"] is None
    assert body["totals"]["unknown_turns"] == 1
    assert body["database"]["state"] == "complete"
    assert "SECRET" not in json.dumps(body) and "fix the bug" not in json.dumps(body)
    assert trends.get_trends("week", model="claude-mystery-9")["totals"]["known_turns"] == 0
    assert trends.get_trends("week", project="other")["sessions"] == []
    curve = trends.get_curve(body["sessions"][0]["id"])
    assert [t["context_pct"] for t in curve["turns"]] == [35.0, None]
    assert trends.get_curve(999) is None


def test_older_turns_reach_the_bars_but_not_the_periods_totals(homes):
    three_weeks_ago = -21 * 86_400
    _write(homes["claude"] / "E--automation-demo" / "old.jsonl",
           [_user("earlier", three_weeks_ago), _call("o1", three_weeks_ago + 5, [TEXT])])
    refresh.refresh()

    body = trends.get_trends("week")
    assert body["series"][-4]["sessions"] == 1
    assert (body["totals"]["sessions"], body["totals"]["cost"], body["sessions"]) == (0, None, [])
    assert trends.get_trends("all")["totals"]["sessions"] == 1


def test_the_documented_window_table_is_the_one_in_code():
    text = (REPO / "docs" / "clients" / "session-database.md").read_text(encoding="utf-8")
    documented = {m: int(n.replace(",", "")) for m, n in re.findall(r"^\| `([^`]+)` \| ([\d,]+) \|$", text, re.M)}
    assert documented == context_window.WINDOWS


@pytest.mark.parametrize("raw, name", [
    ("claude-haiku-4-5-20251001", "claude-haiku-4.5"), ("GPT-5 mini", "gpt-5-mini"),
    ("claude-sonnet-4-20250514", "claude-sonnet-4"), ("", "unknown"),
])
def test_two_spellings_are_one_model(raw, name):
    assert context_window.canonical_model(raw) == name
