# Repository layout

## Where code goes

The structure ratchet (`scripts/structure_ratchet.py`, configured in `.fleet.toml`) declares this repo as `shape = "service"`: `src/`, `tests/`, `app_web/` and `tray/` are required, `scripts/`, `config/`, `launchers/` and `assets/` are allowed, and `docs/`, `.github/` and hidden folders always are. There is no layer pair because `src/` mounts `app_web/` by design.

| Folder | Holds |
| --- | --- |
| `src/` | The hub: FastAPI routing, backend wrappers, process managers, usage parsers. A new module goes in the subpackage of its domain (`routes/`, `audio/`, `images/`, `fleet/`, `process/`, `usage/`, `diagnostics/`, `fsio/`, …), because the flat directory sits just under its 40-module limit. |
| `app_web/` | The `/admin` sub-app: routers and the static SPA (no build step; the served ES modules are bundled at start). Declared by the shape instead of the scaffold's `app/webapp/`. |
| `tray/` | The Windows system-tray launcher. Declared by the shape instead of the scaffold's `app/tray/`. |
| `tests/` | Unit and integration tests, grouped by domain into subfolders (`chat/`, `audio/`, `backends/`, `routers/`, `usage/`, `diagnostics/`, `health/`, `concurrency/`, `ratchets/`, `install/` (what `setup.bat` creates), `host/` (host profile resolution and overlay, plus the vendored synthetic host fixture), `e2e_harness/`), with `tests/e2e/` for the Playwright suite (`tests/e2e/budget/` holds the vendored request-budget probe that `test_request_budget.py` runs on the admin main page; `tests/e2e/_geometry.py` is the vendored rendered-geometry helper that `test_layout.py` runs on every tab). A new test goes in the subfolder of its domain. |
| `scripts/` | Gate, ratchets, installers, benchmarks and one-off tools. |
| `config/` | Committed config, samples and pricing tables. |
| `launchers/` | Per-model backend launchers (`.bat` and `.sh`). |
| `assets/` | Files the service ships: generated brand assets (`stream-deck/`) and the per-platform deploy trees under `deploy/` (`docker/` compose stacks for Langfuse and SearXNG, `linux/` systemd unit and SSH forced-command dispatcher, `mac/` LaunchAgent, dispatchers and the Swift Parakeet ASR worker). |
| `docs/` | Durable reference. |

The full annotated tree:

```
local-llm-hub/
├── .venv/                    # local virtualenv (gitignored)
├── .claude/
│   ├── commands/             # Claude Code slash commands (committed)
│   │   ├── swap-model.md         # interactive role swap (yaml + launcher + download)
│   │   └── system-specs.md       # collect Windows hardware specs
│   └── skills/
│       ├── frontier-refresh/     # bi-weekly frontier research skill
│       │   ├── SKILL.md          #   brief + output contract + ledger (single owner)
│       │   ├── run-weekly.bat    #   headless runner (app-launcher job, self-skips alternate weeks)
│       │   └── week_parity.ps1   #   on/off-week gate, answered as an exit code
│       └── mac-results/          # nightly Mac screenshot delivery (agent job; under a Job, via its outbox, else its artifacts)
│           ├── SKILL.md          #   one foreground pass of src.fleet.mac_results, per-run lines relayed
│           └── run-nightly.bat   #   headless runner (app-launcher job), exits with the pass's own code
├── requirements.txt
├── requirements-dev.txt      # e2e deps (Playwright, pytest-playwright)
├── requirements-tts.txt      # TTS deps (chatterbox-tts, snac, kokoro-onnx, soundfile — torch); Piper is a downloaded binary
├── .env.example               # template for the gitignored .env (host override, Langfuse/OTel flags, keys)
├── setup.bat                 # clone-and-setup: runs src/installer.py (docs/install.md)
├── tray.bat                  # Windows-only system-tray launcher (silent)
├── run_hub.bat / .sh         # start the FastAPI hub on :8000
├── start_langfuse.bat / .sh   # idempotent Langfuse stack start (assets/deploy/docker/langfuse)
├── stop_langfuse.bat / .sh    # idempotent Langfuse stack stop (keeps named volumes)
├── start_searxng.bat          # idempotent SearXNG start (assets/deploy/docker/searxng)
├── stop_searxng.bat           # idempotent SearXNG stop (keeps settings.yml)
├── launchers/                # per-model backends (.bat + .sh)
│   ├── run_model.* <id>          # parameterized launcher — title/port/banner
│   │                              #   pulled live from config/models.yaml; covers every
│   │                              #   id below (qwen, glm, qwen35_4b, gemma4_e4b,
│   │                              #   gemma4_26b, whisper, whisper_translate, piper,
│   │                              #   orpheus, kokoro, chatterbox)
│   └── run_all.*                # start everything enabled on this host
├── config/
│   ├── models.yaml                   # hosts + models + roles — placement truth (hosts chains + startup policy)
│   ├── machines.local.example.yaml   # template for the gitignored machines.local.yaml — private per-host addressing (#525)
│   ├── diagnostics_apps.json         # process -> fleet-app attribution rules (committed)
│   ├── diagnostics_rules.json        # health-verdict thresholds (committed)
│   ├── diagnostics_settings.json     # retention + scheduled snapshot (gitignored)
│   ├── diagnostics_storage.example.json  # template for the gitignored diagnostics_storage.local.json — storage roots, known growers, walk bounds
│   ├── health_watch.json             # health-watch + resource-watch thresholds and cadence (committed)
│   ├── health_watch.local.json       # per-machine overrides merged over health_watch.json (git-ignored, optional)
│   ├── usage_digest.json             # weekly usage digest schedule + per-agent token budgets (committed)
│   ├── worker_pools.json             # owner-chosen worker pool sizes from Settings; absent means the defaults (gitignored)
│   ├── startup_profile.example.json  # template + fresh-clone default for service autostart (services-only)
│   ├── startup_profile.json          # live service-autostart profile, rewritten by the admin UI (gitignored)
│   ├── fleet_maintenance.json        # live {host: {until, reason}} reconcile drain markers (gitignored)
│   ├── webapp_config.json            # admin auth: bearer token, optional password, tailnet allowlist, CORS origins (gitignored)
│   ├── webapp_config.sample.json     # committed template + fresh-clone default for the above
│   ├── cloudflared.sample.yml        # sample named-tunnel config (copy to cloudflared.yml)
│   ├── cloudflared.yml               # your own tunnel config, read by the tray (gitignored)
│   ├── machine_specs_example.yaml    # template for scripts/detect_machine_specs.py's real output
│   ├── claude_pricing.json / gemini_pricing.json / openai_pricing.json  # per-model $/token
│   │                                  #   tables for the Code-tab usage/cost parsers
│   ├── dictionary_miner.json         # glossary-miner state
│   ├── aliases.local.sample.json     # template for the gitignored shared alias file
│   │                                  #   (canonical + variants; feeds boost terms and rules)
│   ├── transcription_glossary.sample.json # starting whisper dictionary (replacement rules +
│   │                                  #   boost terms), read until the live file exists
│   ├── transcription_glossary.json    # live dictionary, rewritten by the admin editor (gitignored)
│   └── transcription_glossary.local.sample.json  # template for the gitignored private
│                                      #   boost-term overlay
├── data/                     # runtime artefacts (gitignored)
│   ├── logs/                    # per-backend stdout/stderr: backend-<id>.log (+ one .log.1 backup)
│   └── diagnostics.db           # SQLite capture store
├── src/
│   ├── server.py             # FastAPI hub (both shapes) + /admin sub-app mount
│   ├── routes/               # HTTP routes mounted by server.py
│   │   ├── anthropic_messages.py     #   POST /v1/messages (buffered + SSE) and /v1/messages/count_tokens
│   │   ├── openai_chat.py            #   POST /v1/chat/completions (passthrough + CLI translation)
│   │   ├── sse_response.py           #   closing SSE response + the non-chat-backend 400, shared by both
│   │   ├── token_counting.py         #   POST /v1/messages/count_tokens — per-backend input_tokens,
│   │   │                             #   exact on llama-server, flagged approximate on the CLIs
│   │   ├── anthropic_errors.py       #   Anthropic {"type":"error",…} envelope for /v1/messages
│   │   │                             #   errors — path-scoped so /v1/chat/completions is
│   │   │                             #   untouched
│   │   ├── server_otel_receiver.py   #   POST /v1/metrics OTLP receiver
│   │   └── server_systemone.py       #   /v1/systemone — TypeSafe Jev passthrough, the only third-party egress
│   ├── audio/                # /v1/audio/* proxy + transcription glossary
│   │   ├── server_audio_asr.py       #   /v1/audio/{transcriptions,translations,health} — whisper proxy + failover
│   │   ├── server_audio_tts.py       #   /v1/audio/speech — TTS proxy, routes onto server_audio_asr's router
│   │   ├── server_audio_common.py    #   header-safety + upstream-error helpers shared by the two above
│   │   ├── server_audio_stream.py    #   WS /v1/audio/transcriptions/stream — partial results over whisper passes, routes onto server_audio_asr's router
│   │   ├── stream_window.py          #   the streaming window: PCM tail, commit-on-agreement, seam matching (pure state)
│   │   ├── language_routing.py       #   skips/refuses a transcription model that cannot honour the request's language
│   │   ├── audio_normalize.py        #   decode browser WebM/Ogg uploads to 16 kHz mono wav (ffmpeg) before an ASR backend sees them
│   │   ├── audio_proxy.py            #   shared multipart bridging + default-language lookup for the whisper transcribe/translate paths
│   │   ├── transcription_glossary.py #   post-process whisper transcripts through the transcription glossary
│   │   └── dictionary_miner.py       #   mine recent dictation transcripts for glossary suggestions
│   ├── images/               # /v1/images/* + the ComfyUI client
│   │   ├── server_images.py          #   /v1/images/* handlers (generations, edits)
│   │   ├── comfyui_client.py         #   ComfyUI prompt API client — one graph per local FLUX model
│   │   └── image_sizes.py            #   size presets + native/upscale split, one source for API + UI
│   ├── fleet/                # remote machines: proxy, bootstrap, stats, SSH, wake, reconcile
│   │   ├── remote_proxy.py           #   resolve a non-local model row's owning host + forward verbatim
│   │   ├── remote_bootstrap.py       #   SSH-triggered remote hub bootstrap/sync + machine power
│   │   ├── remote_stats.py           #   remote machine liveness + stats for the Machines console;
│   │   │                             #   + the cross-host peer-probe pair: remote_models/peer_health
│   │   ├── machine_console.py        #   Machines-tab data layer: per-machine CPU/RAM/GPU/disk/uptime
│   │   ├── ssh_terminal.py           #   in-browser SSH terminal, reusing app-launcher's session-host PTY
│   │   ├── ssh_exec.py               #   the one `ssh <user>@<host> <cmd>` builder (remote_stats + remote_bootstrap + actions_runner)
│   │   ├── actions_runner.py         #   a machine's GitHub Actions runner: service + GitHub readings, start/stop/install
│   │   ├── runner_state.py           #   the runner's declared states: headline, allowed verbs, convergence (docs/runner-state.md)
│   │   ├── mac_results.py            #   one pass: pull the Mac runner's new screenshots over the read-only key, send them to the owner's chat
│   │   ├── mac_results_install.py    #   installs assets/deploy/mac/bin/hub-results-pull.sh on the Mac over the general SSH channel: unchanged / installed / not_confirmed
│   │   ├── mac_results_store.py      #   the pull's own SQLite record of what it delivered, reported and saw flaky (runtime-data path)
│   │   ├── nightly_ci.py             #   a nightly Mac run's READY result -> ci-red-main action, flake ledger, digest line
│   │   ├── nightly_ci_issues.py      #   the gh calls behind it: open/update/close ci-red-main, file flaky-test (deduped)
│   │   ├── wake_on_lan.py            #   Wake-on-LAN magic-packet builder/sender
│   │   ├── sync_diagnosis.py         #   why a peer hub is out of sync with this one + whether Sync can fix it
│   │   ├── peer_health.py            #   a peer hub's own health-watch verdict for its Machines row (cached, never "fine" on a failed read)
│   │   ├── fleet_reconcile.py        #   additive reconcile loop: wake + start registry-desired models
│   │   └── fleet_maintenance.py      #   config/fleet_maintenance.json load/save — reconcile drain markers
│   ├── process/              # backend + hub process management
│   │   ├── process_supervisor.py     #   shared subprocess start/stop lifecycle workflow (hub + model backends)
│   │   ├── server_process.py         #   hub port/PID lookup + ownership tri-state (used by backend_process.py, admin routers)
│   │   ├── backend_process.py        #   per-model Popen (llama-server + whisper-server);
│   │   │                             #   stdout/stderr → data/logs/backend-<id>.log (child-owned)
│   │   ├── serving_state.py          #   per-model serving state (stopped/loading/ready/adopted/failed/unknown), derived in one place
│   │   ├── process_identity.py       #   this process's one build_identity() capture, shared by /admin/api/version, the index ETag and peer_health
│   │   ├── hub_process_control.py    #   self stop/restart: SIGINT/SIGTERM, launchd bootout/kickstart,
│   │   │                             #   systemctl, respawn-watchdog spawn
│   │   ├── quit_backends.py          #   tray Quit: stops this checkout's model servers after the hub
│   │   └── win_job.py                #   Windows Job Object containment — kills a subprocess tree when the last handle closes (#468)
│   ├── usage/                # Code-tab usage parsers, pricing, history
│   │   ├── agentsview_service.py     #   optional AgentsView process lifecycle: probe/launch/stop
│   │   ├── code_usage.py             #   host-side Claude Code usage parser + get_summary aggregation API
│   │   ├── usage_common.py           #   shared vendor substrate: UsageRecord/FileStats + parsing helpers
│   │   ├── usage_pricing.py          #   per-vendor $/Mtok pricing tables + record_costs
│   │   ├── usage_charts.py           #   time-series bucketing + period-over-period comparison
│   │   ├── code_usage_history.py     #   durable daily rollups of Code-tab usage (outlives transcript pruning)
│   │   ├── claude_code_otel.py       #   Claude Code OTel token/cost metrics receiver — data layer
│   │   ├── codex_usage.py            #   host-side Codex (OpenAI) usage parser (~/.codex/sessions/*.jsonl)
│   │   ├── pi_usage.py               #   host-side Pi usage parser (~/.pi/agent/sessions/*/*.jsonl)
│   │   ├── token_history.py          #   cached per-day per-agent token history behind GET /admin/api/code/usage/history
│   │   ├── digest.py                 #   weekly usage digest + per-agent budget alert to Telegram (loop + `python -m src.usage.digest`)
│   │   ├── copilot_usage.py          #   host-side GitHub Copilot usage parser
│   │   ├── copilot_billing.py        #   GitHub Copilot billing-API daily credits poller
│   │   ├── agentsview_usage.py       #   usage records from the optional external AgentsView service
│   │   └── gemini_project_prune.py   #   drops dead temp folders from the Gemini project list AgentsView reads
│   ├── server_lifecycle.py   # startup/shutdown wiring + background resource sampler
│   ├── chat_translation.py   # request/response schemas, content-block extraction,
│   │                         #   prompt flattening, per-backend dispatch
│   ├── translation/          # pieces split out of chat_translation.py (re-exported there)
│   │   └── anthropic_sse.py      #   Anthropic SSE event adapters (CLI, OpenAI-upstream, buffered)
│   ├── server_common.py      # model-resolution + OTel span helpers shared by
│   │                         #   server.py / server_audio_asr.py / server_audio_tts.py / server_images.py
│   ├── claude_cli.py         # subprocess wrapper around `claude -p`
│   ├── gemini_cli.py         # Antigravity CLI (`agy`) wrapper via ConPTY (Google AI Pro)
│   ├── openai_upstream.py    # httpx client + SSE think-strip pipeline
│   ├── http_client.py        # shared pooled httpx Client/AsyncClient (skip a fresh SSL ctx per call)
│   ├── model_registry.py     # YAML loader (resolves display_name + aliases)
│   ├── model_failover.py     # dynamic fallback across an ordered host chain
│   ├── model_reachability.py # shared "is this model answering" probe (Models tiles + Playground TTS rows)
│   ├── config_write.py       # git-backed models.yaml placement writes: validate → ruamel
│   │                         #   edit → config-bot commit → push + drift sync
│   ├── startup_profile.py    # config/startup_profile.json load/save — service flags
│   ├── on_demand.py          # spawn-on-first-request / unload-when-idle model lifecycle
│   ├── host_profile.py       # pick active host row
│   ├── atomic_write.py       # atomic text-file write + tolerant JSON read for the hub's JSON config/state stores
│   ├── no_window.py          # shared NO_WINDOW flag — suppresses the console flash on every windowless subprocess spawn (#450)
│   ├── runtime_data.py       # one machine-stable path for an always-on service's SQLite state (project-scaffolding#243)
│   ├── fleet_paths.py        # vendored resolver for the config home, fleet root and sibling repos (~/.fleet); never hand-edited
│   ├── system_stats.py       # live RAM/CPU/GPU readings (consumed by Hub tab sparklines)
│   ├── observability.py      # OpenTelemetry bootstrap: tracing + metrics → local Langfuse
│   ├── async_fanout.py       # shared thread-safe asyncio pub/sub fan-out for SSE subscribers
│   ├── trace_id_middleware.py  # X-Trace-Id contract + request-id / anthropic-* response headers
│   ├── anthropic_headers.py  # anthropic-version / anthropic-beta parity decisions
│   ├── compression.py        # vendored stream-safe gzip middleware; the outermost layer on the hub app
│   ├── cors_policy.py        # CORS policy — loopback-by-default origins, SDK request headers,
│   │                         #   exposed response headers; installed outside the bearer gate
│   ├── event_loop.py         # Windows proactor-loop shim so uvicorn survives client aborts
│   ├── build_info.py         # vendored scaffold helper: build_identity() -> git_sha + built_at
│   ├── health_routes.py      # vendored scaffold router: GET /healthz + GET /api/version
│   ├── restart_check.py      # vendored scaffold helper: one-command tray restart (`python -m src.restart_check restart --port N --version-path P`) that fails unless a new process serves HEAD
│   ├── request_timing.py     # vendored scaffold middleware: Server-Timing + slow/in-flight logging, TimedExecutor named pools (mounted on the admin sub-app)
│   ├── notify/               # vendored Telegram sender (stdlib only); the alert fallback when fleet-config's notify_send.py is absent
│   ├── concurrency/          # bounded thread pools for blocking work, and hot reads served from memory
│   │   ├── pools.py              #   one named pool per class (hot-poll, heavy-read, action, fan-out, background, media) + run_on; nothing uses the shared default pool
│   │   ├── pool_sizes.py         #   the six default sizes, bounds, and config/worker_pools.json load/validate/save
│   │   └── hot_snapshot.py       #   HotSnapshot: a slow read answered from memory, refreshed behind the answer while read, rebuilt inline past its staleness bound, dropped by a write (the Models listing), or waited on briefly so a slow probe can't hold the read (the Playground's TTS rows)
│   ├── services.py           # host-side service helpers: Docker engine + Langfuse stack
│   ├── fsio/                 # guarded file writers
│   │   └── runtime_files.py      #   mkdir/open/copy/move/log handler/SQLite opener that raise on a path under a code folder; the one place a caller-named runtime path is written
│   ├── diagnostics/          # on-demand machine diagnostics — no resident process
│   │   ├── sampler.py            #   in-hub asyncio capture loop + opt-in scheduled snapshot
│   │   ├── store.py              #   SQLite store (data/diagnostics.db), migrations, retention
│   │   ├── run_state.py          #   a run's declared status lifecycle and its legal transitions (docs/diagnostics-run-state.md)
│   │   ├── attribution.py        #   process -> fleet-app mapping + listening-port scan
│   │   ├── rules.py              #   health-verdict engine over stored rows
│   │   ├── coverage.py           #   per-collector coverage — measured vs blind
│   │   ├── report.py             #   summary digest, baseline drift, markdown report
│   │   ├── storage.py            #   storage section: drives, bounded folder sizes, known growers, Docker state
│   │   ├── storage_report.py     #   markdown rendering of the storage section
│   │   ├── ingest.py             #   ingest a portable foreign capture as a run
│   │   └── settings.py           #   retention + scheduled-snapshot settings
│   ├── health/               # machine health watch — slow resident sampler, leak/pressure verdict
│   │   ├── snapshot.py           #   stale-while-revalidate cache for a polled read (services status)
│   │   ├── loop_watch.py         #   watchdog thread: logs the stack of whatever blocks the event loop
│   │   ├── live_stats.py         #   demand-paced cadence + newest GPU snapshot for the Hub tab's resource sampler
│   │   ├── win_probe.py          #   native Windows reads (one-call process table, perf info)
│   │   ├── sampler.py            #   one sample: system counters + top processes per metric
│   │   ├── classifier.py         #   pure ok/watch/act/unknown verdict + suggested fix
│   │   ├── settings.py           #   config/health_watch.json loader + defaults
│   │   ├── periodic.py           #   the shared tick-forever loop skeleton every watcher (and the usage digest) runs on
│   │   ├── watch.py              #   the loop, rolling history, act/cleared alerts
│   │   ├── disk_counters.py      #   per-disk latency, busy % and queue from the Windows performance counters (one open PDH query)
│   │   ├── resource_probe.py     #   one cheap sample: RAM, free GB per fixed drive, per-disk latency per window + credibility check
│   │   ├── resource_rules.py     #   pure thresholds (sustained breach), stall episodes, weekly per-drive summary
│   │   ├── resource_store.py     #   14-day sample history + alert debounce state (SQLite under the runtime-data root)
│   │   ├── resource_alert.py     #   Telegram delivery via the fleet notify_send.py, else the vendored src/notify sender, + one-per-6h debounce
│   │   ├── resource_watch.py     #   the one-minute loop that ties them together
│   │   ├── docker_disk.py        #   daily Docker data disk read: VHDX file size against its virtual size or cap
│   │   ├── port_probe.py         #   one port sample (TCP + UDP endpoints per process in each dynamic range) + Tcpip exhaustion events from the System log
│   │   ├── port_window.py        #   rolling 60 s window of per-second per-process endpoint counts; peak holders stored with a 4231/4266 event
│   │   ├── port_trace.py         #   reads the owner-armed socket trace saved after a 4231/4266 (never starts or stops it)
│   │   ├── port_label.py         #   a process's repo and entry-point label, never a path or argument
│   │   ├── port_rules.py         #   pure port findings, holders with growth, the endpoint's ports block
│   │   ├── sample_store.py       #   shared JSON-row sample history in SQLite (resource + port stores build on it)
│   │   ├── port_store.py         #   24 h port history + exhaustion events (SQLite under the runtime-data root)
│   │   └── port_watch.py         #   the 30 s port loop; its findings join the health verdict
│   ├── install.py            # first-run checks + --fix (models, backends)
│   ├── installer.py          #   vendored clone-and-setup installer that setup.bat runs (venv, requirements, configs, checklist)
│   ├── installer_migrate.py  #   vendored `-MigrateFrom`: copy the declared files, install, start, verify the clone serves
│   ├── installer_declaration.py # vendored parser of [install.migrate] / [install.endpoint]
│   ├── installer_inplace.py  #   vendored `-Replace` / `-InPlace`: stop, rename to a dated backup, move the fresh clone in, migrate
│   ├── ports_scan.py         #   vendored from project-scaffolding, never edited here: which TCP ports have a listener (a refused, timed-out or partial scan is unknown, not free), read by `-MigrateFrom` / `-Replace` / `-InPlace` through installer_migrate.py
│   ├── usage_log.py          # vendored usage-log router (admin UI view/tap log)
│   ├── schema_routes.py      # vendored, never edited here: a SQLite file's tables and links read-only, never a row, nothing written beside it
│   ├── login_lockout.py      # vendored per-client lock-out + guessing alert for the /admin password route
│   ├── password.py           # vendored app password: hash in config/app_password.json, `python -m src.password set`
│   ├── security_routes.py    #   vendored, never edited here: `GET`/`POST /api/security/password`, the Settings Set password sheet's route; mounted in app_web/server.py
│   ├── self_restart.py       #   vendored, never edited here: the `POST /api/restart` and update check/pull routes; mounted in app_web/server.py
│   ├── self_update.py        #   vendored, never edited here: the fast-forward pull self_restart.py loads, also `python -m src.self_update pull`
│   ├── run_backend.py        # hub|qwen35_4b|gemma4_26b|whisper|… dispatcher
│   ├── parakeet_server.py    # OpenAI-shape ASR server wrapping the FluidAudio Parakeet CoreML worker
│   ├── tts_server.py            # FastAPI shim for /v1/audio/speech (engine: tts-server)
│   ├── tts_engines/             # TTS engines: piper + chatterbox + orpheus + kokoro
│   │   ├── common.py                #   shared TTSEngine interface, SpeechRequest, audio helpers
│   │   ├── chatterbox.py, kokoro.py, orpheus.py, piper.py  #   one module per engine
│   │   └── __init__.py              #   build_engine() dispatch + re-exports
│   ├── webapp_config.py      # admin webapp config loader (bearer token, allowlist, CORS origins) + the wide-bind token guard
│   ├── static_versioning.py  # ?v=<hash> stamping for /admin/static assets
│   ├── hub_log.py            # in-memory log ring buffer (admin Hub tab streams it)
│   ├── hub_observability.py  # live request ring, per-backend counters, SSE fan-out
│   └── _respawn_watchdog.py  # detached watchdog for the hub's admin-triggered restart
├── app_web/                  # FastAPI sub-app at /admin (HTML/JS SPA — no build step)
│   ├── server.py             #   create_app() — middleware, routers, static mount
│   ├── js_bundle.py          #   vendored: bundles the ES modules with esbuild at start, expands the modulepreload marker
│   ├── middleware.py         #   bearer-token gate (loopback bypasses)
│   ├── url_tickets.py        #   single-use, path-bound tickets for URLs that cannot send a header (SSE, WebSocket); the bearer is never read from a query
│   ├── admin_forward.py      #   forward a request into the /admin sub-app in-process
│   ├── upstream_detail.py    #   readable reason out of a failed loopback answer, shared by routers
│   ├── routers/              #   misc / version / auth / hub / install /
│   │                         #   models / startup_profile / fleet_placement /
│   │                         #   fleet_maintenance / roles / playground / services /
│   │                         #   telemetry / code_usage / glossary / hosts / machines /
│   │                         #   diagnostics / worker_pools / data_structure
│   └── static/               #   index.html (+ sheets.html and settings_sheets.html, spliced in at serve time) + main.js + state.js + tabs.js + api.js +
│                             #   hub.js + models.js + model_ping.js (the Ping action) + serving_state.js + startup.js + fleet_placement.js +
│                             #   playground.js + playground_jev.js + code_usage.js/.css +
│                             #   confirm_dialog.js + data_structure.js + diagnostics.js + glossary.js + machines.js/.css + pools.js +
│                             #   machines_terminal.js + rows.js/.css + settings.js +
│                             #   langfuse.js + dormant.js + theme.js + poll.js (visible-only polls) + last_good.js (the last good services and models reads, painted on a relaunch) + config_chip.js (the models.yaml version in Settings › About) + script_loader.js (chart.js and xterm imported on first use) +
│                             #   usage.js + styles.css + panels.css +
│                             #   manifest.webmanifest + icon-*.png/favicon.ico (generated
│                             #   by scripts/gen_icons.py, committed)
│       └── _vendored/        #   project-scaffolding components: action-row / button /
│                             #   card / disclosure / empty-state / home-head /
│                             #   icon-button / icons (Lucide sprite) / modal / nav /
│                             #   poll (startPoll / singleFlight, unused until the burn-down) /
│                             #   row-menu / security-settings / segmented / select-native / switch /
│                             #   text-size / usage-log / xterm — SPA UI glyphs +
│                             #   primitives per design.md; chartjs (Chart.js
│                             #   4.4.7 UMD, byte-for-byte) — trend charts
├── tray/                     # Windows system-tray launcher (silent pythonw)
│   ├── tray.py               #   single-file pystray + hub lifecycle owner
│   ├── icon.py               #   Lucide hub glyph (share-2), rendered via resvg,
│   │                         #   tinted live by health state
│   ├── single_instance.py    #   .tray.pid lock validated with psutil
│   └── __main__.py           #   `python -m tray` entry, writes one-shot crash log
├── scripts/
│   ├── _lib.py                # shared download/extract/flatten helpers for the two
│   │                         #   vendor-binary install scripts
│   ├── smoke_test.py
│   ├── gen_icons.py          # thin caller onto project-scaffolding's shared brand_gen.py (hub master)
│   ├── bench_orpheus.py      # measure Orpheus llama-server throughput (tok/s, e2e)
│   ├── bench_voice.py        # STT+TTS bench on any hub (RTFx/WER/latency) — placement decisions
│   ├── bench_stream_asr.py   # streams a clip to the streaming ASR websocket at real time, prints partial and final latency
│   ├── canary_preflight.py   # ES→EN translate comparison on public FLEURS clips: Canary vs whisper_translate vs two-stage
│   ├── download_models.py    # huggingface_hub → models/
│   ├── detect_machine_specs.py   # populate config/machine_specs.yaml
│   ├── install_llama_cpp.py      # CUDA-Windows / Metal-macOS release
│   ├── install_whisper_cpp.py    # whisper.cpp CUDA-Windows release; macOS builds Metal from source → vendor/whisper.cpp/
│   ├── install_tts.py           # pip -r requirements-tts.txt + Piper/Kokoro assets + warm TTS
│   ├── install_comfyui.py       # ComfyUI clone + isolated venv + torch cu130 (sm_120 verified) → vendor/comfyui/
│   ├── portable_capture.py      # standalone psutil sampler, SSH-delivered to hub-less machines
│   ├── port_trace.ps1           # owner-run, elevated: arm/disarm the circular socket trace + its SYSTEM save task (docs/health-watch.md)
│   ├── static_ratchet.py         # vendored from project-scaffolding: fails on a NEW duplicate block / unused import
│   ├── static_ratchet_gate.py    #   the gate's wrapper: exit 3 (detector could not run) = NOT CONFIRMED, never a pass
│   ├── docs_ratchet.py           # vendored from project-scaffolding: fails on a NEW history marker in README/docs or a README past its size baseline
│   ├── docs_ratchet_gate.py      #   the gate's wrapper: exit 3 (a doc could not be read) = NOT CONFIRMED, never a pass
│   ├── structure_ratchet.py      # vendored from project-scaffolding: fails on a NEW oversized file/function/flat directory or a root folder outside the declared shape
│   ├── instruction_ratchet.py    # vendored from project-scaffolding: fails on a NEW prompt-audit rule hit or size-cap breach in CLAUDE.md / AGENTS.md / skills
│   ├── doc_refs_ratchet.py       # vendored from project-scaffolding: fails on a NEW doc reference to a repo path, module, relative link or loopback port that does not exist
│   ├── ux_surface_ratchet.py     # vendored from project-scaffolding: fails on a NEW surface root without a `data-surface` id, an id with no map entry, a stale or duplicate entry, a dangling link or a stale generated page
│   ├── ux_surface_map.py         #   vendored: reads docs/ux-surfaces.yaml, generates its never-committed page
│   ├── design_lint_ratchet.py    # vendored: fails on a new design contract finding or an in-app edit of a vendored UI file
│   ├── request_budget_ratchet.py # vendored from project-scaffolding: fails on a NEW fixed-rate poll, sub-2 s poll, undeclared fast server loop, handler directory walk, default-pool submit or missing timing middleware
│   ├── request_budget_scan.py    #   vendored: the JS and Python readers it loads
│   ├── windows_only_ratchet.py   # vendored from project-scaffolding: fails on a NEW test that uses a Windows-only module, attribute, environment variable or planted .exe install lookup without the `windows_only` marker
│   ├── probe_fake_ratchet.py     # vendored from project-scaffolding: fails on a process/port/listener probe module with no per-platform fake test, or changed with no change to a test reaching it
│   ├── install_standard_ratchet.py # vendored from project-scaffolding: fails on a NEW missing or stale installer module, unparseable migration table or lost playbook section
│   ├── glossary_ratchet.py     # vendored from project-scaffolding: fails on a new use of a word the glossaries avoid
│   ├── personal_data_ratchet.py # vendored from project-scaffolding: fails on a NEW local user path, personal email, owner handle or listed term in a tracked file
│   ├── classify_e2e.py           # vendored from project-scaffolding: maps the diff to an e2e tier via .fleet.toml [e2e]
│   ├── e2e_route.py              #   the gate's wrapper: an unreadable verdict runs the full suite, never less
│   └── verify-before-ship.ps1    # byte-compile + static/docs/comment/structure/instruction/doc-refs/dead-code ratchets + pytest + diff-routed Playwright on Chromium
├── assets/                   # files the service ships, committed
│   ├── stream-deck/local-llm-hub-144.png  # Elgato Stream Deck button
│   └── deploy/               # per-platform deploy trees; leaf names stay fixed (Compose project names)
│       ├── docker/                   # compose stacks for sidecar services
│       │   ├── langfuse/              # Langfuse v3 self-hosted stack: web/API+OTLP, worker, postgres,
│       │   │                         #   clickhouse, redis, minio — all bound to 127.0.0.1
│       │   └── searxng/               # self-hosted SearXNG meta-search (home-automation#321)
│       ├── mac/                       # macOS-host process supervision + ASR worker
│       │   ├── launchagent/           #   LaunchAgent template: boot-time start + keep-alive (#323)
│       │   ├── bin/hub-remote-ctl.sh  #   forced-command SSH dispatcher for the remote-ctl key (#181)
│       │   ├── bin/hub-results-pull.sh #  read-only forced-command dispatcher for the results-puller key
│       │   └── parakeet-worker/       #   Swift package: FluidAudio Parakeet CoreML ASR worker (+ CanaryWorker, a pre-flight-only sibling)
│       └── linux/                     # Linux-satellite process supervision
│           ├── systemd/                #   systemd unit: boot-time start + keep-alive (#323)
│           └── bin/hub-remote-ctl.sh   #   forced-command SSH dispatcher, systemd counterpart (#181, #368)
├── tests/                    # pytest unit/integration modules — one `test_*.py` per
│   │                         #   router/service; shared helpers + conftest at the top
│   ├── chat/                 # /v1/messages + /v1/chat/completions: routing, streaming,
│   │                         #   think stripping, tool use, headers, images
│   ├── audio/                # ASR proxy + failover, whisper args, TTS, glossary
│   ├── backends/             # backend process control, supervision, lifecycle, job objects
│   ├── routers/              # admin /admin/api routers and the auth middleware
│   ├── usage/                # Code-tab usage parsers, history and OTel receivers
│   ├── diagnostics/          # machine diagnostics capture, rules, report
│   ├── health/               # health-watch classifier, leaking-process probe, endpoint
│   ├── ratchets/             # pre-ship gate stages, e2e routing, static JS lints
│   ├── e2e_harness/          # unit tests of the e2e harness itself (the port-pool failure label)
│   ├── temp_guard/           # the per-run temp root conftest redirects TEMP to, its leak check and removal
│   └── e2e/                  # Playwright smoke tests: tab-level coverage
│                             #   for Code Usage, Fleet Placement, Machines, Roles, Telemetry;
│                             #   the test hub boots via _isolated_hub.py — cut off from live
│                             #   services and LAN peers, egress-guarded
├── vendor/
│   ├── llama.cpp/            # prebuilt llama-server binary (gitignored)
│   └── whisper.cpp/          # prebuilt whisper-server binary (gitignored)
├── models/                   # downloaded GGUFs (gitignored):
│                             #   Qwen3.5-4B (Q4_K_M), gemma-4-26B-A4B-it (IQ4_XS),
│                             #   gemma-4-E4B-it (fallback, still enabled),
│                             #   ggml-large-v3-turbo.bin (whisper turbo, transcribe),
│                             #   ggml-medium.bin (whisper medium, translate),
│                             #   plus any demoted candidates if brought up ad-hoc
└── docs/
    ├── start-here.md             # install and first run as numbered steps
    ├── quick-reference.md        # one page: processes, ports, state, restart matrix
    ├── project-structure.md
    ├── models-and-roles.md       # active rotation, roles, latest-only policy
    ├── multi-host.md             # cross-host proxying, placement, failover chains
    ├── model-lifecycle.md        # on-demand models, Linux satellite lifecycle
    ├── admin-console.md          # Hub / Settings / Machines tabs, machine identity
    ├── install.md                # install (and uninstall), update, migrate an existing install
    ├── running.md                # run modes, tray, tunnel, LAN access
    ├── api-usage.md              # client examples, headers, CORS, passthroughs
    ├── coding-agent-usage.md     # Code-tab usage accounting
    ├── limitations.md            # intentional limits of the hub
    ├── layout.md                 # this file
    ├── ux-surfaces.yaml          # the UX surface map: every surface of the admin app, one entry each (the single source)
    ├── architecture.mmd          # hand-authored internal-structure diagram (CLAUDE.md-bound, same-PR upkeep)
    ├── model-comparison.md       # per-model specs, quantisation, docs links
    ├── diagnostics.md            # on-demand machine diagnostics
    ├── health-watch.md           # resident leak/pressure watch + restart-or-reboot verdict
    ├── machines.md               # fleet machine inventory + Tailscale identities
    ├── whisper-asr.md            # whisper STT backend: glossary, boosting, tuning
    ├── whisper-turbo-vs-large-v3.md  # whisper model-size decision rationale
    ├── voice-benchmark.md        # cross-host STT+TTS placement benchmark
    ├── parakeet-asr-evaluation.md    # Parakeet CoreML ASR spikes
    ├── add-tts.md                # how the TTS backend (/v1/audio/speech) slotted in
    ├── image-generation.md       # Imagen via agy + local FLUX via ComfyUI
    ├── gemini-agy-backend.md     # agy (Antigravity CLI) backend reference
    ├── glm-performance-assessment.md / glm-5.2-evaluation.md  # local-model benchmarks
    ├── orpheus-throughput.md     # Orpheus llama-server throughput bench
    ├── code-usage-agentsview.md  # Code-tab usage parsing + the optional AgentsView source
    ├── clients-telemetry-contract.md  # X-Trace-Id / OTel contract clients must follow
    ├── telemetry-langfuse.md     # Langfuse OTel stack setup
    ├── fleet-maintenance.md      # reconcile drain markers
    ├── ci-e2e-decision.md        # which browser engines run the e2e suite, and where CI runs
    ├── e2e-loopback-ports.md     # how the e2e suite avoids draining the loopback port pool
    ├── frontier-workflow.md      # bi-weekly refresh + /swap-model workflow
    ├── webapp-architecture-notes.md / webapp-design-language.md  # admin SPA structure + design notes
    ├── playbook-cli-backend-migration.md  # reusable method when a vendor CLI changes
    ├── system-specs/             # detect_machine_specs.py output template (gitignored real output)
    │   └── system-specs.example.md
    └── frontier/                 # bi-weekly efficient-frontier research (brief lives in the skill)
        ├── local-findings.md     #   durable cross-run findings that survive a run's own report
        └── runs/
            ├── LATEST            #   flat file containing the latest run date
            └── <YYYY-MM-DD>/     #   one dir per run
                ├── report.md     #   didactic markdown report
                ├── frontier.json #   machine-readable run data
                └── frontier.html #   standalone interactive chart
```

