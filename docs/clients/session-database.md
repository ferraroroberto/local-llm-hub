# Session database

`sessions.sqlite3` holds every coding-agent session on this machine, turn by turn: what you asked, what the agent finally answered, the tokens, the cost and how full the context window was. It answers whether sessions stay in the efficient part of the window (below about 20–30%), how long and heavy they get, and what they cost. The **Sessions** card of the Code tab reads it.

It sits in the hub's runtime data folder, outside the repository (`LLM_HUB_SESSIONS_DB_PATH` overrides the path). It contains conversation text, so it never leaves the machine: it is never committed, and no HTTP route returns its `prompt` or `reply` columns.

## Rebuilding

The database is a copy of what the transcripts say, so deleting the file is safe: the next refresh parses everything again. `sources` keeps one row per transcript with its signature (mtime and size), and only a new or changed transcript is parsed. A transcript that was deleted loses its rows; when an agent's whole folder is missing, its rows stay, because an unread folder proves nothing. A corrupt file, or one from another schema version, is moved aside as `sessions.sqlite3.bad` and rebuilt. When the file cannot be used at all, capture pauses for ten minutes, the card says why, and the usage totals carry on without it.

There is one walk over the transcripts. The Code tab's parsers (`src/usage/code_usage.py`, `codex_usage.py`, `pi_usage.py`) hand each file they read to `src/usage/sessions/` as well, through `load_captured` in `usage_common.py`. A refresh runs behind a read of the card, at most once a minute; opening the usage totals stores what it parses too.

| Agent | Source | Not recorded there |
|---|---|---|
| Claude Code | its transcripts, sub-agent transcripts included | |
| Codex | its rollout files | |
| Pi | its session files; the cost is Pi's own | |
| Copilot | github-copilot-usage's read model, opened read-only; its logs are not parsed again | replies, compactions |

Copilot is as fresh as that app's last scan. When its read model is missing or has an unknown schema, the card says so and keeps the rows it has. Agents that come through AgentsView have no session here.

## What a turn is

One prompt of yours and everything the agent did until the next one.

- **Text**: the prompt and the agent's last message. Tool calls, tool output, thinking and attachments are never stored, and neither is what the harness writes in the user's name (command output, task notices, compaction summaries). Text pasted into a prompt is part of the prompt.
- **Tokens and cost** are sums over the turn's model calls, input without cached tokens. Claude Code writes one entry per content block, each repeating the call's usage; a call is counted once, with the output of its last entry. The usage totals above the card count calls the same way ([how they can still differ](coding-agent-usage.md#claude-calls-counted-once)). A turn with a call whose model has no price has no cost, never $0.
- **Active time** runs from the prompt to the last model call, without the idle wait before a task notice wakes the agent.
- **Compactions** are marked on the turn they ran in; one you start between two turns is marked on a neighbouring turn.
- **Sub-agents** run in a window of their own. Each transcript is a session row with `parent_id` set; its cost counts in the trends and beside its parent, its context % and length do not.
- **One-shot sessions** are a program asking for one answer: a Claude Code session started headless (`claude -p`, the SDK) with one turn of at most three model calls (a file handed over is read first), such as the ones this hub sends for other apps. No agent worked, and there are far more of them than coding sessions, so they count towards cost only (`sessions.one_shot`). A longer headless run is a normal session.

## Context %

```
context % = 100 × prompt tokens of one model call (cached included) / model window
```

A turn can make many calls, and adding them up counts the same context again and again, so a turn's figure is that of its largest single call. Output is not counted. A model missing from the table is unknown, never 0: it is left out of medians, peaks and shares, and counted separately. "Above 20%" and "above 30%" are strict.

The definition and the table are the ones in github-copilot-usage's `docs/context-usage.md`, so the two apps' figures compare: change both together. The code is `src/usage/sessions/context_window.py`; a test holds it equal to this table. A name is matched exactly after normalising case, separators and a release date, and `4-5` reads as `4.5` for Claude. The window is the vendor's published one at its default size, not the smaller limit a client may apply.

| Model | Window (tokens) |
|---|---|
| `claude-haiku-4.5` | 200,000 |
| `claude-haiku-5.5` | 1,000,000 |
| `claude-sonnet-4` | 200,000 |
| `claude-sonnet-4.5` | 200,000 |
| `claude-sonnet-4.6` | 1,000,000 |
| `claude-sonnet-5` | 1,000,000 |
| `claude-sonnet-5.5` | 1,000,000 |
| `claude-sonnet-5.6` | 1,000,000 |
| `claude-opus-4.5` | 200,000 |
| `claude-opus-4.6` | 1,000,000 |
| `claude-opus-4.7` | 1,000,000 |
| `claude-opus-4.8` | 1,000,000 |
| `claude-opus-5` | 1,000,000 |
| `claude-opus-5.5` | 1,000,000 |
| `claude-opus-5.6` | 1,000,000 |
| `claude-fable-5` | 1,000,000 |
| `claude-fable-5.2` | 1,000,000 |
| `gpt-4.1` | 1,047,576 |
| `gpt-4o` | 128,000 |
| `gpt-5` | 400,000 |
| `gpt-5-mini` | 400,000 |
| `gpt-5.1` | 400,000 |
| `gpt-5.2` | 400,000 |
| `gpt-5.3-codex` | 400,000 |
| `gpt-5.4` | 1,050,000 |
| `gpt-5.4-mini` | 400,000 |
| `gpt-5.5` | 1,050,000 |
| `gpt-5.6-luna` | 1,050,000 |
| `gpt-5.6-terra` | 1,050,000 |
| `gpt-5.6-sol` | 1,050,000 |
| `gpt-6-luna` | 1,050,000 |
| `gpt-6.1-terra` | 1,050,000 |
| `gpt-6.1-sol` | 1,050,000 |
| `gemini-3-flash` | 1,048,576 |
| `gemini-3-flash-preview` | 1,048,576 |
| `gemini-3.1-pro` | 1,048,576 |
| `gemini-3.1-pro-preview` | 1,048,576 |
| `mai-code-2` | 1,050,000 |
| `mai-code-2-flash` | 1,050,000 |

Sources:

- Claude: the context window column of <https://platform.claude.com/docs/en/about-claude/models/overview>
- GPT: each model's page under <https://developers.openai.com/api/docs/models>
- Gemini: the input token limit of each model page under <https://ai.google.dev/gemini-api/docs/models>
- MAI Code 2: the context length in <https://microsoft.ai/pdf/MAI-Code-2-And-MAI-Code-2-Flash-Model-Card.pdf>

A change to the table, the turn rules or the tables needs a new `SCHEMA_VERSION` in `src/usage/sessions/store.py`, which rebuilds the file.

## Reading it

| Call | Carries |
|---|---|
| `GET /admin/api/code/sessions/trends?period=&agent=&model=&project=` | per bucket and in total: median and peak context %, shares above 20% and 30%, known and unknown turns, sessions, one-shot sessions left out, median minutes and turns, cost; the filter options; the last 30 sessions; the state of the database |
| `GET /admin/api/code/sessions/{id}/curve` | one session's turns: context %, tokens, window, cost, compactions |

`database.state` is `empty` before anything is stored, `building` until the first full pass ends (figures are partial) and `complete` after. Buckets are UTC days, weeks or months, as in the usage trend; the totals and the session list cover the period's own window (Day 14 days, Week 7, Month 30, All everything). For anything else, query the file directly: `sessions` and `turns` hold one row each per session and turn, joined on `turns.session = sessions.id`.
