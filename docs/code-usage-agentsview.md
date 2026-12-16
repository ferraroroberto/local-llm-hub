# Code tab — AGY usage via AgentsView

The Code tab meters Claude, Codex, and Copilot with the hub's own native
parsers. For **AGY / Antigravity** — whose local session storage (SQLite
containing undocumented protobuf blobs) the hub declines to
reverse-engineer — the hub sources usage from **AgentsView**
([`kenn-io/agentsview`](https://github.com/kenn-io/agentsview)), a local-first
indexer that reads 40+ coding-agent session formats into its own SQLite index
and serves a REST API. Architecturally it's the same shape as the Langfuse
dependency behind the Hub's traces: an **optional, isolated, external local
service** the hub polls over HTTP and degrades gracefully without.

**Scope is deliberately curated, not everything AgentsView sees.** A map in
`src/usage/agentsview_usage.py` (`_AGENT_VENDOR_MAP`) decides what surfaces:
AgentsView's `gemini` slug (the hub's agy-routed one-shot calls) and
`antigravity-cli` slug (interactive sessions) merge into **one `agy` vendor**
— the AGY button in the Code tab. Claude/Codex/Copilot stay on the hub's
native parsers (AgentsView's Claude totals run ~15–35 % low), and
other slugs AgentsView indexes (cursor, cowork, pi, …) are ignored as noise —
add a map entry to surface one.

## Setup

The install is a **dedicated venv at the repo root** — never the hub's own
`.venv` (isolation rule):

```bat
.venv\Scripts\python.exe -m venv .venv-agentsview
.venv-agentsview\Scripts\python.exe -m pip install agentsview
```

(`.venv-agentsview/` is gitignored. `pipx install agentsview` on PATH, or an
explicit `AGENTSVIEW_EXE` path in `.env`, work too — that's the exe
resolution order in `agentsview_service.agentsview_exe()`, env → local venv →
PATH.)

Nothing else to start by hand: **the hub launches and monitors AgentsView
itself.**

- **Startup** — Settings › Service startup has an **AgentsView** toggle
  (persisted to `config/startup_profile.json`); when on, the hub runs
  `agentsview serve` detached at boot, with its anonymous telemetry and
  update check disabled in the child env. Not installed → one soft-fail log
  line, the hub starts normally.
- **Services sheet** (Hub tab → Services) — an AgentsView row shows up / down /
  not installed / disabled, the served version, and Start/Stop buttons
  (`POST /admin/api/services/agentsview/launch` and `.../stop`)
  — Start when it's down but installed, Stop when it's reachable.

## Configuration

- `AGENTSVIEW_BASE_URL` (hub `.env`) — where the hub polls; default
  `http://127.0.0.1:8080`. **Empty string disables the integration
  entirely** (no probe, no background refresh, no launch).
- `AGENTSVIEW_EXE` (hub `.env`) — explicit path to the executable, overriding
  the `.venv-agentsview/` → PATH resolution.
- **Port-drift gotcha:** if something else already holds :8080, AgentsView
  auto-picks a different free port. Check `agentsview serve status` and set
  `AGENTSVIEW_BASE_URL` accordingly — the hub also guards against a foreign
  service squatting the port by requiring `/api/ping` to identify as
  `agentsview`.
- First-ever `agentsview serve` runs a full index sync before listening
  (~1–2 min on this host); the hub's launch helper waits up to 3 min.
  Steady-state restarts come up in seconds, then a file watcher + 15-min
  sweep keep the index fresh — the hub never shells out to sync it.

## One instance, and its idle CPU

- **One server is several processes.** The venv console script, the venv
  interpreter redirector, Python and the `agentsview` binary form a single
  launch chain with one listener. A second `agentsview serve` on the same data
  directory is refused while the first is still syncing, and reports
  `already running` once it serves.
- **The start log names the checkout.** Each hub start logs the checkout and the
  executable AgentsView is started from, or is already serving from.
- **Dead temp folders cost CPU.** AgentsView resolves every folder listed in
  Gemini's `projects.json` on each discovery pass, and folders it cannot watch
  are re-polled every 2 minutes. For a deleted folder, AgentsView 0.37.x
  scans every sibling under the nearest existing parent, so a few deleted temp
  folders under a crowded temp directory keep a core busy without pause. Before
  starting (or finding) AgentsView, the hub removes entries that point at a
  vanished temp folder (`src/usage/gemini_project_prune.py`, honouring
  `GEMINI_DIR`).
- **Upgrading rebuilds the index.** Newer AgentsView releases cap that sibling
  scan, but they also carry a newer data version, so the first start after an
  upgrade re-syncs the whole session database.

## How it behaves

- **Never on the request path.** `src/usage/agentsview_usage.py` keeps an in-memory
  snapshot and refreshes it in a background thread (60 s TTL, 1 s connect
  timeout); the summary endpoint only ever reads the snapshot. Completed
  sessions are fetched once and cached — they're immutable.
- **Graceful degradation.** AgentsView down → the AGY button keeps showing
  last-fetched data, the Filters & sort sheet marks it "offline" and the header line
  names it (the Code-tab mirror of the Langfuse sheet's `langfuse_reachable`). Not installed
  → the tab is exactly the native three-vendor view, no hint, no errors.
- **Costs are "as reported by AgentsView"** — its own estimates for
  subscription agents, passed through unchanged (never re-priced against the
  hub's rate tables), same pass-through rule as Copilot's exact credits.
  Records are per-call where AgentsView provides a usage breakdown
  (per-row model + timestamp), degrading to one session-granular record with
  whatever fields exist — the hub never fabricates numbers.

AgentsView's own web UI at the same address remains the richer session
browser (full transcripts, search); the hub consumes its API but doesn't
embed or replace it.
