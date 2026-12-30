# Machine diagnostics

On-demand deep diagnostics for the machine the hub runs on: press start, and
the hub records what the box is *actually* doing — system-level CPU/RAM/swap/
disk/net/GPU plus a full per-process inventory and the listening-port map —
into a SQLite store, then interprets it (attribution, health verdict, drift).

The question it exists to answer: **"I have a lot of apps running — how much is
each one costing me, is this machine overloaded, and what changed since it was
healthy?"**

Reach it from the admin SPA's **Machines** tab → the *this machine* card's
**🔬 Diagnostics** row.

## Design constraints

| Constraint | How it's met |
| --- | --- |
| **No new resident process** | The capture sampler is an asyncio task inside the already-running hub. When no capture is active, no capture task, thread, or timer exists. The [lane sampler](lane-load.md) is separate and always on. |
| **OS-agnostic** | Pure `psutil` + stdlib `sqlite3`, plus the existing `nvidia-smi` probe (absent GPU → empty list). The identical capture runs on Windows, macOS, and Linux. |
| **Minable afterwards** | Everything lands in `data/diagnostics.db`. Every run carries a `machine_id`, so DBs copied off different machines merge cleanly. |
| **Replicable per machine** | Each machine runs its own full hub install, so each captures itself. No agent to deploy. |

## Layout

| Module | Role |
| --- | --- |
| `src/diagnostics/sampler.py` | The capture loop; run lifecycle; the opt-in scheduled snapshot |
| `src/diagnostics/store.py` | SQLite schema, migrations, rollup queries, retention |
| `src/diagnostics/attribution.py` | Process → fleet-app mapping; listening-port scan |
| `src/diagnostics/ownership.py` | Process → owner and lane by its parent chain ([health watch](health-watch.md#process-list-and-resource-report)) |
| `src/diagnostics/rules.py` | Health-verdict engine |
| `src/diagnostics/coverage.py` | Per-collector coverage — what could and couldn't be measured |
| `src/diagnostics/report.py` | Summary digest, baseline drift, markdown report |
| `src/diagnostics/storage.py` | The storage section: drives, bounded folder sizes, known growers, Docker state |
| `src/diagnostics/storage_report.py` | Markdown rendering of the storage section |
| `src/diagnostics/ingest.py` | Ingest a portable foreign capture as an ordinary run |
| `src/diagnostics/lanes/` | The always-on lane sampler and its history ([lane load](lane-load.md)) |
| `src/diagnostics/settings.py` | Retention, scheduled-snapshot and lane-sampling settings |
| `scripts/portable_capture.py` | Standalone SSH-delivered sampler for hub-less machines |
| `app_web/routers/ops/diagnostics.py` | The `/admin/api/diagnostics/*` API |
| `app_web/static/machines/diagnostics.js` | The drill-in dialog |

## Capture modes

- **One-shot snapshot** — a single immediate sample, stored as a complete run.
  Primes psutil's CPU caches and settles for a second first, so CPU figures are
  real rather than the `0.0` a cold call returns. It counts as the running
  capture until it finishes: a start or a second snapshot is refused with
  `409`, and a stop does nothing. A snapshot the hub cancels (shutdown, or a
  settings save while a scheduled one measures) closes as `stopped`, unless its
  completion was already being written. A cancel cannot stop the worker thread,
  so the run is sealed and whatever that thread finishes later is dropped; the
  next capture does not wait for it.
- **Timed capture** — samples every `interval_s` (default 15 s, floor 5 s) until
  `duration_s` elapses (default 1 h, ceiling 24 h) or you stop it. Each tick
  subtracts its own work from the sleep so the cadence stays honest on a busy
  box, and a failed tick is logged and skipped rather than ending the run.

- **Remote capture (hub-less machines)** — a single-file sampler delivered over
  SSH, whose output is ingested back here as an ordinary run. See *Remote
  capture* below.

A snapshot or a timed start cancelled while its run row is being inserted closes
that row as `stopped`. The cancel does not wait for the insert: the row is closed
by whichever of the inserting thread and the cancelled call finds the other
finished.

Only one capture runs at a time — concurrent captures would double the observer
effect and interleave in the store.

## Remote capture — hub-less machines

The weekly fleet checkup needs to measure **every** machine, including a box
that runs no hub at all (`openclaw`, the Linux laptop). Installing a resident
service on each just to sample it once a week is exactly the bloat this feature
exists to avoid, so instead there is a **zero-install** path:

```bash
ssh user@host "python3 - --duration-s 3600 --interval-s 15 --machine openclaw" \
    < scripts/portable_capture.py > openclaw.json
.venv/Scripts/python.exe -m src.diagnostics.ingest openclaw.json          # or --machine openclaw
```

The design rule that keeps this cheap: **`scripts/portable_capture.py` captures
raw and interprets nothing.** It is stdlib + `psutil` only, imports nothing from
`src/` (it runs where there is no checkout — a test asserts this), and emits one
JSON document. All the interpretation — fleet attribution, coverage, the health
verdict — runs **centrally at ingest**, so there is exactly one analysis
implementation no matter where the samples came from.

Two consequences of interpreting at ingest, both deliberate:

- **Attribution honours the *source* OS.** The payload carries a `platform`
  token, and `ingest` re-attributes every process with that platform's rule
  group (`attribution.attribute(name, cmd, platform=…)`). So a Linux capture is
  judged by the Linux path rules even though the hub doing the ingest is
  Windows — `/usr/bin` is user software on Linux but Apple-owned on macOS, and
  the same path lands in different buckets accordingly (see *Per-OS rule
  groups*). Editing `config/diagnostics_apps.json` re-attributes every future
  ingest with **no change on any peer**.
- **CPU normalizes against the source cores.** `params.cpu_count` comes from the
  payload, so per-process CPU is divided by the *peer's* core count, not the
  ingesting hub's.

The portable script reproduces the local sampler's measurement contract exactly
— the `exe`-fallback command line (so macOS daemons still attribute), NULL (not
0) for a denied memory/CPU read (so coverage can tell blind from empty), the
system-CPU-over-its-own-window trap, and the `System Idle Process` exclusion. A
malformed or truncated payload is refused **whole**, before any run row is
written, rather than half-ingested. After ingest an `openclaw` run is
indistinguishable to `summary`/`drift`/verdict from a locally captured one; it
is tagged `trigger=remote` and carries `params.source_platform`.

`mac-mini-m4` runs its own hub, so it uses the native API path, not this one —
both converge on the same store.

## Attribution — why `app-launcher: 3 procs` beats `python.exe ×14`

`config/diagnostics_apps.json` (committed) maps a process to the app that owns
it, in precedence order:

1. **Fleet root** — a path under a configured automation root
   (`<fleet root>/<repo>/…`) attributes to `<repo>`. This catches every sister
   project's `.venv` interpreter, which is how most of the fleet's Python
   processes launch. A sibling worktree (`<repo>-wt-315`) folds into its repo.
2. **Known binary** — `llama-server`, `dockerd`, browsers, OS services…
3. **Cmdline substring** — a few narrow fallbacks.
4. **Path prefix** — the broad net, anchored at the start of the executable
   path: an OS-owned directory (`/System/Library/`, `/usr/libexec/`,
   `C:/Windows/`) identifies a process whose *name* means nothing on its own.
5. **`unattributed`** — everything else.

That last bucket is not a failure mode: it is **the review list of processes
nobody has accounted for yet**, which is exactly what you want when hunting
bloat. Teaching the sampler a new app is a data edit, never a code change.

Only **OS-owned** roots are bucketed by path. `/Applications` and
`/opt/homebrew` deliberately are **not** — user-installed software is precisely
the bloat a capture exists to surface, so auto-filing it would hide the answer.

### Per-OS rule groups

Any group may carry a `_windows` / `_darwin` / `_linux` twin, merged in only on
that platform (`binaries_darwin`, `path_prefixes_linux`, …). This is not
cosmetic: `/usr/bin` is Apple-owned and SIP-protected on macOS but is where
ordinary user software lives on Linux, so bucketing it as "system" is correct
on one and actively wrong on the other. The same lever fixed a live
mis-attribution — Elgato ships a Windows app called *Control Center*, and the
name-only rule was claiming Apple's macOS shell component for it on every Mac
capture.

### macOS reads the executable path, not the command line

Reading another user's command line on macOS needs privileges the hub does not
have, so every `root`/`_service` daemon reports an **empty** cmdline — 310 of
673 processes on the Mac Mini, leaving only a 16-character truncated kernel
name (`AppleCredentialM`). The executable path uses a different kernel call
(`proc_pidpath`) that stays readable, and resolved 308 of those 310. The scan
therefore falls back to `exe` when `cmdline` is empty; without it the path
rules would have nothing to match and 42% of the machine would stay
unattributed no matter how good the rule table was.

Measured effect of the per-OS tables:

| Machine | Before | After |
|---|---|---|
| `mac-mini-m4` (Darwin 25.2) | 565 / 570 groups unattributed (99%) | 3 / 664 (0.5%) |
| `tower` (Windows 11) | 86 / 542 unattributed | 54 / 542, **0 regressions** | <!-- term-domain-exempt: fleet host id, not a domain -->

Windows can only improve here: path rules run last, so they convert
`unattributed` rows and can never re-label one that already had a name. Linux
coverage is written to the same shape but is **unverified against a live
capture** — `openclaw` runs no hub yet.

Grouping is by *cmdline*, not PID — the venv `pythonw` redirector spawns a stub
*and* a real process per launch, so a PID-keyed rollup double-counts one app.
`peak_procs` is the largest **per-tick** distinct-PID count, so a process that
restarts mid-run doesn't inflate its app's apparent concurrency.

## Health verdicts

`config/diagnostics_rules.json` (committed) holds every threshold. A finished
run with sample rows gets a persisted `healthy` / `warning` / `critical`
verdict plus findings, each carrying the evidence behind it. A run with zero
sample rows (stopped before its first tick, or already `store.prune`d) gets
`not_evaluated` instead — reporting `healthy` there would read "unmeasured" as
"fine", and would let a re-evaluate silently overwrite a pruned run's saved
verdict (which can be `critical` with findings, and `store.prune` promises to
keep forever). `POST /admin/api/diagnostics/runs/{id}/evaluate` on a pruned
run refuses with `409` instead.

| Rule | Fires on |
| --- | --- |
| `cpu.sustained` | CPU above the threshold for a *fraction of the run* — a single spike during a model load is not a finding |
| `ram.pressure` / `swap.pressure` / `disk.capacity` | Peak percentage past warn/critical |
| `gpu.vram` | Per-GPU VRAM saturation |
| `processes.total` | Total process count at peak |
| `processes.per_app` | One app's concurrent process count |
| `processes.unattributed` | Heavyweight processes nobody has accounted for |
| `processes.zombies` | Zombie/defunct processes |
| `ports.duplicate` | One port claimed by more than one app during the run — a restart loop, or two launchers fighting |

**Aggregate buckets are excluded from `processes.per_app`** via
`processes.per_app_ignore` (`unattributed`, `windows-services`, …). Those are
collections of unrelated processes, not one app; judging them as one made a
perfectly healthy box report `critical` on every run.

Rules are pure functions over stored rows, so they are unit-tested against
synthetic fixtures and can re-judge an old capture after a retune:
`POST /admin/api/diagnostics/runs/{id}/evaluate` re-reads the config file — no
hub restart needed.

## Coverage — measured vs. unmeasured

**A health tool must never let "we couldn't measure this" read as "this is
fine."** Two collectors degrade silently where the hub lacks privilege (on
macOS, reading other users' data): `psutil.net_connections()` returns nothing,
and per-process `memory_info`/`cpu_percent` come back `NULL`. Left unmarked,
each looked identical to a clean result — a macOS run reported `HEALTHY` with
the ports section simply *gone* and ~42% of processes silently summing 0 into
the RAM/CPU totals.

**Health and coverage are orthogonal axes.** The verdict `level` stays the
health of what *could* be measured; a per-collector coverage map rides
alongside it. This is why a blind macOS run isn't pinned at `warning` forever
(the cry-wolf failure of a permanent `warning`) yet still can't pass as a clean `healthy`.

- **Recorded, never inferred.** Ports denial is captured at collection time
  (`scan_listening_ports` returns `(rows, denied)`) because an empty list and a
  blind list are identical once stored. Per-process memory/CPU coverage is
  reconstructed at finalize by counting `NULL`s by distinct PID — a genuine
  0-byte kernel thread is *readable*, only `NULL` means denied.
- **`gpu: unsupported`** on Apple silicon: unified memory exposes no discrete
  VRAM figure, so it is a known structural gap, not a collector failure.
- **Surfaced everywhere.** The report gains a `## Coverage` section, renders
  "Not collected — insufficient privileges" where the ports table would be, and
  footnotes the RAM/CPU tables when processes were unreadable; the verdict line
  reads `HEALTHY · ⚠ partial coverage`. A rule that depends on a blind collector
  (`ports.duplicate`) emits an `info`-level `ports.not_evaluated` finding rather
  than passing in silence.

`src/diagnostics/coverage.py` is the single source of the coverage vocabulary
(`ok` / `partial` / `denied` / `unsupported`) and of which rule depends on which
collector, so the report, rules, and export never drift apart.

## Storage — where the disk went

Each run also carries a `storage` section, collected **once per run** (a
one-shot after its tick, a timed run after its last one, never during sampling
so the walks cannot skew the IO the ticks measure; a run stopped early skips
it). It is read-only and answers "what is eating this machine's disk":

| Field | Holds |
| --- | --- |
| `drives` | Total and free bytes per mounted drive |
| `growers` | The size of each configured known grower (Docker Desktop's WSL disk, the Hugging Face cache, the hub's model folder, plus any added in the local file, such as OneDrive log folders) |
| `top_folders` | For each configured root, its largest immediate sub-folders, ranked |
| `docker` | Engine reachability and version, every container's state and health, and usage per type (see [Docker figures](#docker-figures-measured-and-not)) |

**Unknown is its own state.** Every field is `{"status": "ok", ...}`,
`{"status": "absent"}` (a configured path that does not exist) or
`{"status": "unknown", "reason": ...}`. A walk that hit a bound or an
unreadable directory reports `unknown` with the reason and a
`lower_bound_bytes`, never a short number as a size. A missing Docker CLI, a
stopped daemon or a failed `docker info` makes the Docker field `unknown`; a
later call that fails or times out makes only its own entry `unknown`. One
field failing never stops the others, and a storage failure never fails the run
(the section is stored as `unknown` with the exception).

**Bounds.** Walks never follow symlinks or junctions, and each is capped by
`walk_budget_s` (default 8), `max_depth`, and `max_entries`, inside an
`overall_budget_s` (default 30) for the whole section. Each `docker` call is
bounded by `docker_timeout_s` (default 8) and by what remains of the overall
budget. Blocking calls run in
daemon threads with an outer timeout, so a `scandir` wedged on a dead mount is
abandoned and reported `unknown` instead of stalling the capture. A one-shot
therefore takes at most about that budget longer than before, and usually a few
seconds.

### Docker figures: measured and not

`docker system df` is never run. It sizes the files of every volume, which on a
large host takes minutes, past any bound a capture can afford. The totals come
from cheap listings instead, and each entry carries its own status.

| Entry | Count | Size |
| --- | --- | --- |
| Images | Measured: distinct image IDs from `docker images`, including the dangling ones its default listing hides | Measured as `summed_bytes`, the sum of each image's listed size. A layer shared between images counts once per image, so the disk used can be less |
| Containers | Measured: every container in `docker ps -a --size` | Measured as `summed_bytes` of the writable layers only; the image underneath is counted under Images |
| Local Volumes | Measured: `docker volume ls` | Not measured: `unknown` with a reason |
| Build Cache | Not measured | Not measured: `unknown` with a reason |

Sizes are parsed from what Docker prints, so they carry its rounding. A failed
or timed-out listing, a line that cannot be read or a size that is not one makes
that entry `unknown`, never a partial sum. Reclaimable space is not reported. A
run stored with storage `schema` 1 holds Docker's own usage rows, and its report
prints their sizes as stored.

**Configuration.** Defaults come from the environment (the user's home as the
only root; the Docker WSL folder under `LOCALAPPDATA`, `HF_HOME` or the default
Hugging Face cache, and the repo's `models/` as growers). Machine-specific
roots and growers go in the gitignored `config/diagnostics_storage.local.json`;
`config/diagnostics_storage.example.json` documents every key. `roots` replaces
the default roots, `growers` adds to the defaults by label, paths accept `~`
and environment variables, and the numeric bounds are clamped. A missing or
malformed file yields the defaults.

The section is in `GET /runs/{id}` (`storage`), in the export (`run.storage`),
and in the markdown report's `## Storage`. A run with none (an ingested foreign
capture, or one stopped early) says so in the report. There are no verdict
rules on it: `disk.capacity` already judges fullness, and an `unknown` storage
field does not count as degraded coverage.

## Baselines & drift

Mark a representative run as **baseline** (one per machine). Every later run
then reports what changed: peak RAM/CPU, per-app process counts, new or gone
listening ports, and apps that appeared since. This turns creeping bloat from a
vague feeling into a reviewable diff. Retention never prunes a baseline.

## Retention & size

Raw `samples` / `process_samples` / `ports` rows are pruned after
`retention_days` (default 90); run metadata, verdicts, and baselines are kept
indefinitely — they are tiny and they are what long-horizon comparison reads.
Pruning runs opportunistically **at capture start**, so there is no timer to
keep alive.

## Scheduled snapshots (opt-in, default off)

Enabling the daily snapshot in the modal's Settings section arms one more
asyncio task that sleeps between one-shots. That is what makes multi-week trend
lines exist without anyone remembering to press a button — and it still adds no
process. A scheduled snapshot is skipped while another capture is running.

The hub also closes runs orphaned by a previous process at startup (marking them
`interrupted`), so a hub that died mid-capture never leaves a row that looks
like a live capture.

## Analysing a run

The UI is a **trigger plus a digest** — deep analysis happens outside it:

- **Health report** (`…/report`) — self-contained markdown designed to be pasted
  into an LLM session and reasoned about cold.
- **Export JSON** (`…/export`) — every stored row for one run. JSON rather than
  the raw `.db` on purpose: a single run exports as a self-describing document,
  while shipping the database would hand over every *other* run too.
- **The SQLite file itself** — `data/diagnostics.db`, for arbitrary queries:

  ```sql
  -- which app grew the most between two runs?
  SELECT app_id, MAX(rss) FROM (
    SELECT app_id, ts, SUM(rss_bytes) AS rss
    FROM process_samples WHERE run_id = ? GROUP BY app_id, ts
  ) GROUP BY app_id ORDER BY 2 DESC;
  ```

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/admin/api/diagnostics/status` | Live capture progress + settings |
| `POST` | `/admin/api/diagnostics/start` | Begin a timed capture |
| `POST` | `/admin/api/diagnostics/snapshot` | One-shot sample |
| `POST` | `/admin/api/diagnostics/stop` | Stop the active capture |
| `POST` | `/admin/api/diagnostics/ingest` | Ingest a portable foreign capture |
| `GET` | `/admin/api/diagnostics/runs` | Past runs, newest first |
| `GET` | `/admin/api/diagnostics/runs/{id}` | Summary digest |
| `GET` | `/admin/api/diagnostics/runs/{id}/drift` | Delta vs the baseline |
| `GET` | `/admin/api/diagnostics/runs/{id}/report` | Markdown health report |
| `GET` | `/admin/api/diagnostics/runs/{id}/export` | Raw rows as JSON |
| `POST` | `/admin/api/diagnostics/runs/{id}/baseline` | Mark as baseline |
| `POST` | `/admin/api/diagnostics/runs/{id}/evaluate` | Re-judge with current thresholds |
| `DELETE` | `/admin/api/diagnostics/runs/{id}` | Delete a run and its rows |
| `PUT` | `/admin/api/diagnostics/settings` | Retention + scheduled snapshot |

Reads ride the loopback-bypass middleware like other admin reads; start/stop/
delete ride the normal auth, matching the Machines tab's stance for its power
actions.

## Schema

`PRAGMA user_version` drives a forward-only migration ladder in `store.py`.
Never edit a shipped step — add the next one.

| Table | Holds |
| --- | --- |
| `runs` | One row per capture: machine, OS, window, trigger, status, baseline flag |
| `samples` | One row per tick: CPU (total + per-core), load avg, RAM, swap, disk, disk/net IO counters, GPU JSON, process count |
| `process_samples` | One row per process per tick: pid, ppid, name, cmdline, `app_id`, CPU, RSS, threads, status |
| `ports` | Listening sockets per tick, joined to owner + `app_id` |
| `verdicts` | The persisted health verdict per run |

`runs.coverage_json` (schema v2) holds the per-collector coverage map and
`runs.storage_json` (schema v3) the storage section (`{}` when none was recorded).
IO counters are stored **raw and cumulative**; deltas are derived at read time.

## Caveats

- `psutil.net_connections()` needs elevated privileges on macOS to see other
  users' sockets; without them the port scan degrades to empty rather than
  failing the run. That degradation is now **recorded as coverage** — the
  report says "not collected" instead of dropping the section, and the verdict
  is qualified — so a blind scan never reads as "nothing listening". See
  *Coverage* above.
- `psutil` reports per-process CPU relative to **one core**. The report layer
  divides an app's summed figure by the machine's core count (stored on the run,
  so an exported DB normalizes correctly on another machine) — so the "CPU"
  column reads as **percent of the whole machine** and is comparable to the
  resource envelope. Short measurement windows still make per-process CPU
  noisier than memory or process counts; treat it as indicative.
- Windows' **System Idle Process** (PID 0) is excluded from the inventory. It is
  a bookkeeping placeholder for idle cycles, and psutil reports its CPU as
  `ncores × idle-fraction` — ~1400% on a quiet 16-core box — so counting it made
  the idle process rank as the busiest thing on the machine. The exclusion
  matches on **name**, never PID 0, because macOS's PID 0 is `kernel_task`,
  which is real work. Sanity check after a capture: the sum of per-process CPU
  should land near the system-wide figure (10.9% vs 11.5% on the reference box).
- System CPU is measured over the sampler's **own** 0.5 s window rather than
  psutil's `interval=None` mode. That mode reports usage since the previous call
  *in the process*, and the hub's Hub-tab sampler already calls it (every 2 s while watched) —
  whichever ran last stole the other's delta, which made diagnostics report
  0.0% CPU on a genuinely busy box.
- The hub never *pushes* a capture onto a peer that runs its own hub — each such
  host owns its own sampler, so start one from that machine's own `/admin`. A
  **hub-less** machine is measured the other way round: the orchestrator delivers
  `scripts/portable_capture.py` over SSH and ingests the result here (see *Remote
  capture*), so peers stay stateless and nothing resident is installed on them.
- The portable path needs `psutil` present on the peer; if it is missing the
  script exits non-zero with a clear message rather than emitting a half-capture
  (a silently-ingested partial reading is worse than a recorded gap). The Linux
  attribution rules stay unverified against a live box until one is captured.
