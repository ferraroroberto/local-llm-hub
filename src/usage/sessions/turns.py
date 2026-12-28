"""Turns of one coding-agent session, built while a usage parser walks its transcript.

The parsers in ``src/usage`` own the only walk over the transcripts. When the session
database needs a file, the parser gets a :class:`SessionBuilder` and feeds it as it reads:
the prompt that opens a turn, every model call, reply text, compactions. Tool calls, tool
output, thinking and attachments are never passed in, so they cannot be stored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src.usage.sessions.context_window import canonical_model, context_pct, window_for
from src.usage.usage_common import UsageRecord, parse_iso_ts
from src.usage.usage_pricing import record_costs

# A program asking for one answer takes one call, or two or three when it hands over a file
# to read first; a headless agent run takes dozens.
_COMPLETION_MAX_CALLS = 3


@dataclass
class Turn:
    """One user prompt and everything the agent did until the next one.

    Token counts are sums over the turn's model calls; ``context_tokens`` is the prompt of
    its largest single call, because a sum counts the same context once per call.
    ``None`` means unknown throughout, never zero.
    """

    ts: datetime
    prompt: Optional[str] = None
    reply: Optional[str] = None
    model: str = "unknown"
    calls: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    cost: Optional[float] = None
    context_tokens: Optional[int] = None
    active_s: float = 0.0
    compactions: Optional[int] = 0

    @property
    def context_window(self) -> Optional[int]:
        return window_for(self.model)

    @property
    def pct(self) -> Optional[float]:
        return context_pct(self.context_tokens, self.model)


@dataclass
class Session:
    """One session as stored: its identity and its turns in order."""

    session_id: str
    agent: str
    project_key: str
    project_name: str
    turns: List[Turn]
    parent_id: Optional[str] = None  # set on a sub-agent transcript: the session that spawned it
    models: List[str] = field(default_factory=list)
    headless: bool = False  # started by a program (``claude -p``, the SDK), not in a terminal

    @property
    def one_shot(self) -> bool:
        """A program's completion, not agent work, so it says nothing about how sessions go."""
        return self.headless and len(self.turns) == 1 and self.turns[0].calls <= _COMPLETION_MAX_CALLS


class SessionBuilder:
    """Collects one transcript's turns in reading order."""

    def __init__(self) -> None:
        self.parent_id: Optional[str] = None
        self.headless = False
        self._first: Optional[UsageRecord] = None
        self._turns: List[Turn] = []
        self._models: List[str] = []
        self._calls: Dict[str, Tuple[Turn, int]] = {}  # call id -> its turn, output counted
        self._reply_id: Optional[str] = None
        self._segment: Optional[datetime] = None
        self._counted_s = 0.0
        self._unpriced = False
        self._early_compactions = 0

    def _open(self, ts: datetime, prompt: Optional[str]) -> Turn:
        turn = Turn(ts=ts, prompt=prompt, compactions=self._early_compactions)
        self._early_compactions = 0
        self._turns.append(turn)
        self._reply_id = None
        self._unpriced = False
        self._resume(ts)
        return turn

    def _resume(self, ts: datetime) -> None:
        self._segment = ts
        self._counted_s = self._turns[-1].active_s if self._turns else 0.0

    def prompt(self, text: str, ts: datetime) -> None:
        """A user prompt: opens a turn, or extends one the agent has not started on."""
        text = text.strip()
        if not text:
            return
        last = self._turns[-1] if self._turns else None
        if last is not None and last.prompt is not None and not last.calls and last.reply is None:
            if text != last.prompt:
                last.prompt += "\n\n" + text
                last.ts = ts  # the turn starts with the prompt the agent acts on
                self._resume(ts)
            return
        self._open(ts, text)

    def wake(self, ts: datetime) -> None:
        """The harness, not the user, resumed the agent: the idle wait before it is not active time."""
        if self._turns:
            self._resume(ts)

    def reply(self, text: str, ts: datetime, message_id: Optional[str] = None) -> None:
        """Assistant text; the turn keeps its last message, whose blocks may arrive one by one."""
        text = text.strip()
        if not text:
            return
        turn = self._turns[-1] if self._turns else self._open(ts, None)
        if message_id is not None and message_id == self._reply_id and turn.reply:
            turn.reply += "\n\n" + text
        else:
            turn.reply = text
        self._reply_id = message_id

    def call(self, record: UsageRecord, call_id: Optional[str] = None, *, own_context: bool = True) -> None:
        """One model call. A repeated ``call_id`` is the same call written again: only the
        output it has grown by since is added.

        ``own_context=False`` marks a call that ran in another context window (a sub-agent's):
        its tokens and cost count, its prompt size does not.
        """
        self._first = self._first or record
        turn = self._turns[-1] if self._turns else self._open(record.ts, None)
        if self._segment is not None:
            turn.active_s = max(
                turn.active_s, self._counted_s + (record.ts - self._segment).total_seconds()
            )
        if call_id is not None and call_id in self._calls:
            self._grow(call_id, record)
            return
        cached_inside = record.cache_read_tokens if record.vendor == "codex" else 0
        fresh = max(record.input_tokens - cached_inside, 0)
        turn.calls += 1
        turn.input_tokens += fresh
        turn.cache_read_tokens += record.cache_read_tokens
        turn.cache_write_tokens += record.cache_creation_tokens
        turn.output_tokens += record.output_tokens
        if call_id is not None:
            self._calls[call_id] = (turn, record.output_tokens)
        prompt_tokens = fresh + record.cache_read_tokens + record.cache_creation_tokens
        model = canonical_model(record.model)
        if model not in self._models:
            self._models.append(model)
        if own_context and prompt_tokens > (turn.context_tokens or 0):
            turn.context_tokens = prompt_tokens
            turn.model = model
        elif turn.model == "unknown":
            turn.model = model
        cost = sum(record_costs(record))
        # The pricing tables answer 0 for a model they do not list: that is no price, not free.
        if not cost and (prompt_tokens or record.output_tokens):
            self._unpriced = True
        turn.cost = None if self._unpriced else (turn.cost or 0.0) + cost

    def _grow(self, call_id: str, record: UsageRecord) -> None:
        """A later entry of a counted call, carrying more of the streamed output."""
        turn, counted = self._calls[call_id]
        if record.output_tokens <= counted:
            return
        self._calls[call_id] = (turn, record.output_tokens)
        turn.output_tokens += record.output_tokens - counted
        cost = sum(record_costs(record))
        if cost and turn.cost is not None:
            turn.cost += cost - sum(record_costs(replace(record, output_tokens=counted)))

    def compaction(self) -> None:
        """The context was compacted: marked on the turn it ran in or right after."""
        if self._turns:
            self._turns[-1].compactions = (self._turns[-1].compactions or 0) + 1
        else:
            self._early_compactions += 1

    def finish(self) -> List[Session]:
        """The transcript's session, or nothing when no model call was recorded."""
        if self._first is None:
            return []
        turns: List[Turn] = []
        carried = 0
        for turn in self._turns:
            if turn.calls:
                turn.compactions = (turn.compactions or 0) + carried
                turns.append(turn)
                carried = 0
            elif turns:  # a bare "/compact": its mark belongs to the turn it compacted
                turns[-1].compactions = (turns[-1].compactions or 0) + (turn.compactions or 0)
            else:
                carried += turn.compactions or 0
        first = self._first
        return [Session(first.session_id, first.vendor, first.project_key, first.project_name,
                        turns, parent_id=self.parent_id, models=self._models,
                        headless=self.headless)]


# ---------------------------------------------------------------------------
# Claude Code transcript entries
# ---------------------------------------------------------------------------

_COMMAND_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# User-role entries the harness writes: command output, notices and interruption notes.
_NOT_A_PROMPT = (
    "<local-command-", "<bash-stdout>", "<bash-stderr>", "<task-notification>",
    "[Request interrupted by user",
)


def text_of(content: Any, kinds: tuple = ("text",)) -> str:
    """The text blocks of a message's content; every other block type is dropped."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n\n".join(
        str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") in kinds
    )


def _claude_prompt(text: str) -> str:
    """What the user typed: a slash command back to one line, injected reminders removed."""
    command = _COMMAND_NAME.search(text)
    if command:
        args = _COMMAND_ARGS.search(text)
        return f"{command.group(1)} {args.group(1).strip() if args else ''}".strip()
    return _REMINDER.sub("", text).strip()


def feed_claude(turns: SessionBuilder, entry: Dict[str, Any]) -> None:
    """Feed one Claude Code entry's text and marks; the parser feeds its usage as a call."""
    kind = entry.get("type")
    if kind == "system" and entry.get("subtype") == "compact_boundary":
        turns.compaction()
        return
    if kind not in ("user", "assistant"):
        return
    if str(entry.get("entrypoint") or "").startswith("sdk"):
        turns.headless = True
    # A sidechain entry inside a session's own file is a sub-agent's conversation.
    if entry.get("isSidechain") and turns.parent_id is None:
        return
    message = entry.get("message") or {}
    text = text_of(message.get("content"))
    ts = parse_iso_ts(entry.get("timestamp"))
    if kind == "assistant":
        if not entry.get("isApiErrorMessage"):
            turns.reply(text, ts, message.get("id"))
        return
    if not text.strip():
        return  # a tool result: the turn is still running
    origin = entry.get("origin")
    source = origin.get("kind") if isinstance(origin, dict) else None
    # A chat-channel message is marked meta, but a person wrote it.
    written_by_harness = (
        (entry.get("isMeta") and source != "channel")
        or entry.get("isCompactSummary")
        or source == "task-notification"
        or text.startswith(_NOT_A_PROMPT)
    )
    if written_by_harness:
        turns.wake(ts)
    else:
        turns.prompt(_claude_prompt(text), ts)
