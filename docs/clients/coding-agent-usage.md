# Coding agent usage

The **Code** tab is a passive, multi-vendor view of host-side coding-agent
activity.  It parses each agent's local session logs server-side — zero
subprocesses, no wrapper around any binary, no impact on the running CLIs:

- **Claude Code** (`vendor="claude"`) — the JSONL transcripts at
  `~/.claude/projects/<encoded-path>/*.jsonl` (`src/usage/code_usage.py`).
- **Codex / OpenAI** (`vendor="codex"`) — the rollout JSONL files at
  `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (`src/usage/codex_usage.py`).  One
  record per `token_count` event, using the per-turn delta `last_token_usage`
  (never the cumulative `total_token_usage`, which would double-count).
- **GitHub Copilot** (`vendor="copilot"`, `src/usage/copilot_usage.py`) — two local
  sources, both carrying **exact** billed AI Credits (not a rate-table
  estimate):
  - The **Copilot CLI**'s `~/.copilot/session-state/<uuid>/events.jsonl`,
    written only for a *clean-shutdown* session — one record per model used
    in that session (session-granular; the CLI doesn't expose a per-turn
    breakdown), priced from the `session.shutdown` event's `totalNanoAiu`
    (`credits = totalNanoAiu / 1e9`).
  - **VS Code Copilot Chat**'s per-session
    `%APPDATA%\Code\User\workspaceStorage\<hash>\chatSessions\<uuid>.jsonl`
    event log (macOS: `~/Library/Application Support/Code/...`), which
    carries an exact `copilotCredits` float per request plus the resolved
    model — parsed via a minimal replay of the file's patch stream (not a
    general JSON-patch engine, just the couple of fields usage needs).
  Both sources only see sessions that reached this specific machine and
  wrote a complete log — sessions that crashed mid-flight, or ran
  elsewhere, are invisible to them. A separate **"Copilot credits
  (official)" card** (only shown on the Copilot vendor tab) fills that gap
  with the *authoritative* GitHub billing API — per-day × per-model spend,
  no session/project attribution, requires a `GITHUB_COPILOT_BILLING_PAT`
  fine-grained PAT (`.env`, "Plan: read-only" permission) or the card shows
  "not configured" rather than erroring (`src/usage/copilot_billing.py`,
  `GET /admin/api/code/copilot/billing`).
- **Pi** (`vendor="pi"`, `src/usage/pi_usage.py`) — the session logs at
  `~/.pi/agent/sessions/<encoded-cwd>/*.jsonl`, one record per assistant turn from
  `message.usage` (`input`, `output`, `cacheRead`, `cacheWrite`). Read by the
  token-history endpoint below; not shown in the Code tab.
- **AGY / Antigravity** (`vendor="agy"`, `src/usage/agentsview_usage.py`) — sourced
  from the optional external
  [AgentsView](https://github.com/kenn-io/agentsview) service, which indexes
  `agy`'s local session storage the hub declined to reverse-engineer itself. Merges AgentsView's `gemini` (hub-routed calls) and
  `antigravity-cli` (interactive) slugs into one AGY vendor; other agents
  AgentsView knows about are deliberately not surfaced (curated map in
  `agentsview_usage.py`). Polled over HTTP, never from raw files; the hub
  runs fully without it. AgentsView appears in the Hub tab's **Services**
  sheet and the **Settings › Service startup** toggles — the hub launches it at
  startup when toggled on (exe from `.venv-agentsview/`, `AGENTSVIEW_EXE`,
  or PATH). Setup and behaviour:
  [code-usage-agentsview.md](code-usage-agentsview.md).

**Freshness.** No read waits for a build. The hub holds the last summary per
period × vendor and answers with it and its age (the `reading` block: `state`,
`age_seconds`, `built_at`, `error`); one read older than 25 s starts a rebuild
behind the reply, and the tab shows "updated … ago". A period or vendor nobody
has opened since the start answers `unknown` with no figures, and the tab asks
again until the first build lands. A summary left over from before anyone was
looking (over a minute old) is replaced as soon as its rebuild ends. The rule
and the helper are `fleet-helpers`' `read_snapshot`
(project-scaffolding's `docs/webapp/slow-reads.md`). The Claude Code OTel log
behind the Sub-agents source is read incrementally, from the last offset; a
shorter or replaced file is read again from the start.

**Prewarm.** At hub start the opening view (Day, All vendors) is built in
the background, off the startup path. A restarted hub parses every transcript
once (about 50 s on the hub PC); until that lands the view reads "Reading
usage…", and every later build runs off warm parser caches.

**Layout.** The tab opens on totals and cost: the **Day / Week / Month /
All** switch over the four counters (requests, input, output, cache reads), each
with its ≈ $ cost and a delta badge (green ↑ / red ↓) vs. the previous
comparable period, or "new" when a metric had no activity in the prior window,
and the grand-total ≈ $ cost above them. The header line names a failed load or
an offline AgentsView, else the period and its total cost. On a wide window
(1100px+, mouse) the totals and trend sit left of the breakdowns.

The **agent filter** button beside the period switch opens a sheet: **All**
(every vendor summed), **Claude**, **Codex**, **Copilot**, every AgentsView
extra (e.g. AGY) with its freshness, each with its own requests and ≈ $ for the
period, plus **Sub-agents (OTel)**, a separate source (below). Picking a single
vendor scopes the whole tab to it. The full per-agent table shows on a wide
window in All.

**Sub-agents (OTel)** shows Claude Code's own OTel export for the chosen period
(Date, Project, Model, Source, In, Out, Cache reads, Cache writes, ≈ $), its
tokens-and-cost line and an empty state naming the export to enable. It is the
only source that sees sub-agent usage, is stored separately and is never added
into All.

**By project** lists the busiest projects as rows; **Every project**, **By
model** and **Recent sessions** open as sheets. Projects under the `automation`
workspace are shown by folder name (the `automation-` prefix is stripped; the
workspace root itself stays `automation`), and long names are cut with “…”.
The token definition and the undercount note live behind the ⓘ; a one-line
note stays visible while Claude figures are in view.

The input, output, and cache-read tiles show an **≈ $… equivalent API cost**
— what those tokens would have billed on the metered API, priced
per model from `config/claude_pricing.json` (Anthropic) and
`config/openai_pricing.json` (OpenAI); refresh those files when a provider
changes prices.  Codex usage is subscription-metered, so the ≈ $ figure is an
*estimate* against OpenAI list prices.  **Copilot and AgentsView-sourced
vendors are the exceptions:** Copilot's cost figure is the session/VS-Code
log's own exact `credits_usd`, and AgentsView vendors carry the cost
*as reported by AgentsView* (its own estimate for subscription agents) —
neither is re-priced against the hub's rate tables, even when the underlying
model resolves to a Claude model.

Two cross-vendor token semantics to keep in mind: for **Codex**, `cached_input`
tokens are a *subset* of input (the cost path prices the non-cached remainder at
the input rate and the cached portion at the cheaper cached rate), and
`reasoning_output_tokens` are a *subset* of output — surfaced as an "incl. …
reasoning" tooltip on the output tile's figure (no extra line on the card, so
the four cards stay one height), never added on top.  Claude's
`cache_read` tokens, by contrast, are reported separately/additively.  The
OpenAI >272K (2× input / 1.5× output) and Claude Haiku 5.5 >100K (5× base)
long-context surcharges are not modelled.

The **Sessions** card charts context %, session length and cost over time from the
per-turn session database, for the tab's period and agent, narrowed by its own model
and project filters; **Context by session** opens each recent session's curve. The
definitions, the window table and the database are in
[session-database.md](session-database.md).

A **Trend** card
draws the metric of the counter last tapped (input tokens, output tokens,
requests or cache reads) as stacked bars, one per time bucket, with each model
a segment.  Segments take their vendor's hue (Anthropic orange, OpenAI green,
Google blue, Microsoft purple, anything else grey) and, within a vendor, step
down in opacity by usage over the shown range: the most-used model is solid,
then 75 %, 50 %, and a 25 % floor.  The stack and the legend run vendor by
vendor, most-used at the base; the tooltip lists only the models with a value
in that bucket, then the bucket total.  The period sets what one bar covers, as in github-copilot-usage: Day → 14 daily bars,
Week → 12 weekly bars (Monday to Sunday), Month and All → 12 monthly bars, each
ending with the current one. The Sessions card draws the same buckets; its totals
keep the period's own window.  The **Recent sessions** sheet shows the
last 15 sessions across every project on this host.

> **⚠️ The local JSONL source undercounts Claude two ways.** (a) Sessions bridged through **claude.ai/code** (web/desktop remote-control) write `mode`/`permission` lines but **no assistant/usage records** to the local transcripts — their tokens are only visible via the Code tab's **Sub-agents (OTel)** source: the hub runs its own OTLP-metrics receiver (`POST /v1/metrics`) that Claude Code's telemetry export can point at; see [telemetry-langfuse.md](../operations/telemetry-langfuse.md#claude-code-otel-metrics-receiver) for the host env vars. (b) Claude Code **prunes transcripts after ~30 days** (`cleanupPeriodDays`) — to survive that, the hub snapshots daily rollups per (date, vendor, model, project) into `data/code_usage_history.json` (`src/usage/code_usage_history.py`: max-merge on write, per-vendor cutoff on read so no day is double-counted) and feeds them back into the "All" period after the source files are gone. History accumulates from the first snapshot forward; days already pruned before it are unrecoverable from disk. Newer Claude Code also writes per-session directories with **sub-agent transcripts** (`projects/<proj>/<session>/subagents/agent-*.jsonl`), which the parser includes, so sub-agent usage is captured where those exist; finer per-subagent attribution is tracked in the [Claude Code issue tracker](https://github.com/anthropics/claude-code/issues/22625).

> **Why no host OTEL → Langfuse bridge?**  The JSONL counters above
> already give the community-standard tokens-in / tokens-out view, and the
> trace-graph view isn't worth the wiring cost: Langfuse's OTLP receiver only
> ingests traces (not metrics/logs), Claude Code traces are still a beta
> signal, and the per-signal exporter config is fiddly. Revisit if Anthropic
> stabilises tracing or Langfuse adds metrics ingestion.

## Claude calls counted once

Claude Code writes one transcript entry per content block of a reply, and each repeats the call's `message.usage`; only `output_tokens` grows, as the reply streams. The parser keeps one record per `message.id` within a file, with the largest output, so requests, tokens and cost are per call. An entry without an id counts on its own.

- **Stored history.** A `code_usage_history.json` not marked `"counting": "per_call"` was summed per entry. The first read with Claude transcripts recounts each row the transcripts on disk still account for in full, and leaves the file as it was in `code_usage_history.per-entry.json`. A row whose transcripts are gone cannot be recounted: it keeps its figures, is marked `per_entry`, and its day is listed in `per_entry_days` by the usage summary and the token history endpoint. Those days read high. The token history cache is recounted on its next rebuild (`refresh=true` starts one).
- **Against the Sessions card.** Both count a call once. They still differ: the card holds only transcripts still on disk, has no OTel top-up and no pruned history, leaves one-shot sessions out of everything but cost, and gives a turn with an unpriced model no cost at all.
- **A call copied into a second file** counts once per file, in both.
- **The OTel top-up** is the telemetry total minus the transcript total, so it now shows the usage the higher transcript figures used to hide.

## Token history endpoint

`GET /admin/api/code/usage/history?from=YYYY-MM-DD&to=YYYY-MM-DD[&refresh=true]`
returns one entry per UTC day in the range (default: the last 30 days, at most
400), each holding one cell per agent: `claude`, `codex`, `copilot`, `pi`,
`agy`, `claude_bridged` (the claude.ai/code OTel source, kept apart from
`claude` as the Code tab keeps it) and `grok`. A measured cell carries
`requests`, `input_tokens`, `cache_creation_tokens`, `cache_read_tokens`,
`output_tokens`, `tokens_in` and per-model and per-project rows.

- **Tokens in** is input excluding cache reads: `input_tokens` is fresh input
  (for Codex the cached subset is subtracted), `tokens_in` adds
  `cache_creation_tokens`, and `cache_read_tokens` is its own field.
- **Cached first.** The answer is the last computed result, however old, with
  `cache.computed_at`, `cache.age_seconds` and `cache.state` (`empty`, `ok` or
  `stale`). A read never waits for a rebuild. `refresh=true` starts one in the
  background (poll the endpoint; `cache.refreshing` is true meanwhile) and
  replaces the cache when it finishes. A cache that was never computed starts
  one rebuild by itself, once. The cache persists in `data/code_token_history.json`,
  so a restarted hub answers at once.
- **A failed rebuild keeps the old result** and flips `cache.state` to `stale`
  with `cache.last_error`; the next success clears it.
- **Unknown is not zero.** A day before an agent's first recorded day, a day
  after the last rebuild, or any day while the cache is `empty`, is
  `{"state": "unknown"}`. Between an agent's first day and the last rebuild a
  day with no usage is a measured cell of zeros. `grok` has no token counts and
  is always `{"state": "not_measured"}`.
- **History** starts at the hub's first snapshot: days older than that and
  already pruned from an agent's logs cannot be recovered. Days a source has
  since pruned keep their earlier, larger cell.

## Weekly digest and budget alert

The hub sends a weekly per-agent summary and an optional per-agent budget
alert to Telegram, read from the cached token history above
(`src/usage/digest.py`, an in-hub loop that ticks every 15 minutes). Delivery
goes through the fleet `notify_send.py` transport, so the hub holds no bot token
or chat id; a machine without that script falls back to the vendored sender
and the `LOCAL_LLM_HUB_TELEGRAM_*` settings in `.env` (see `docs/operations/health-watch.md`),
and with neither the message is not sent and the failure is logged. Settings live in `config/usage_digest.json` and are re-read each
tick, so a retune needs no restart; state (what was sent, when) is in
`data/usage_digest_state.json`.

- **Digest.** Once a week at the configured hub-local `weekday` (0 is Monday)
  and `hour`: each agent's tokens and requests over the last seven complete UTC
  days, with the percent change against the seven before. The first run after
  install waits for the next scheduled moment rather than sending a stale one;
  a hub that was down at the scheduled hour sends it on the next tick.
- **Tokens** are net input + cache writes + output. Cache reads are left out:
  they dominate every agent's count and cost a fraction of the rest.
- **Budget alert.** `budget.tokens_per_week` maps an agent id (`claude`,
  `codex`, `copilot`, `pi`, `agy`, `claude_bridged`) to a token budget. Every
  `check_interval_hours` an agent whose tokens over the trailing seven UTC days
  (today included) pass its budget sends one alert, then stays quiet for
  `cooldown_hours`. An agent not listed is not watched; the shipped file lists
  none, so only the digest is on until a budget is set.
- **Unknown is not zero.** An agent with no measured day in the week reads
  "unknown this week" (or is left out when it never had data), an agent without
  token counts is named as such, and a history that was never computed sends
  nothing and is retried. A history older than `max_cache_age_s` is rebuilt
  first (one blocking rebuild on the loop's worker thread); one that could not
  be rebuilt is sent with a warning line giving its age.
- **A failed send is not a sent one.** Neither the weekly slot nor an alert's
  cooldown is consumed; the send is retried after `retry_after_s`.
- **Preview.** `python -m src.usage.digest` prints the digest for now and sends
  nothing; `--send` also delivers it.

See [telemetry-langfuse.md](../operations/telemetry-langfuse.md) for the
full architecture, what's captured, the X-Trace-Id contract, and
limitations. For client-side trace correlation + feedback posting see
[clients-telemetry-contract.md](clients-telemetry-contract.md).

