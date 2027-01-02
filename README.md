# Local LLM Hub

A tiny local HTTP hub that routes `POST /v1/messages` (Anthropic shape) and
`POST /v1/chat/completions` (OpenAI shape) to several backends by `model` name,
plus a local whisper.cpp ASR pair and a text-to-speech pair, both reachable
through the hub's `/v1/audio/*` proxy (observable) or directly on their own
ports. Audio runs both directions: speech→text via `/v1/audio/transcriptions`
(or with partial results over the `/v1/audio/transcriptions/stream`
WebSocket) and text→speech via `/v1/audio/speech`. Every dictation is also saved in
voice-transcriber's history under the calling app's name
([details](docs/clients/api-usage.md)). Image **generation** is available
OpenAI-shape at `POST /v1/images/generations`, from either Google Imagen (via
the Antigravity CLI) or a FLUX model running locally on the GPU.

Point any client — the official `anthropic` or `openai` SDKs, openClaw, a curl
one-liner — at `http://127.0.0.1:8000` and swap backends by changing the
`model` string. Claude requests bill your subscription; local model requests
never leave the machine.

## Documentation index

[`config/models.yaml`](config/models.yaml) alone is authoritative for which
host owns which model and which roles point where; the docs describe the
mechanisms.

- **Start here** — install and first run as numbered steps, for a person or a coding agent: [docs/start-here.md](docs/start-here.md).
- **Quick reference** — one page on processes, ports, where state lives and the restart matrix: [docs/quick-reference.md](docs/quick-reference.md).
- **Models and roles** — subscription routes, self-hosted rotation, the role table, the refresh workflow and the latest-only policy: [docs/models/models-and-roles.md](docs/models/models-and-roles.md). Side-by-side specs: [docs/models/model-comparison.md](docs/models/model-comparison.md).
- **Architecture** — request flow at a glance: [docs/architecture/architecture-overview.md](docs/architecture/architecture-overview.md); component map: [docs/architecture.mmd](docs/architecture.mmd); per-backend request lifecycles: [docs/architecture/project-structure.md](docs/architecture/project-structure.md).
- **Multi-host fleet** — cross-host proxying, the Mac Mini, registry-derived placement, ordered failover chains: [docs/operations/multi-host.md](docs/operations/multi-host.md).
- **Model lifecycle** — on-demand load/idle-unload and the Linux systemd satellite: [docs/models/model-lifecycle.md](docs/models/model-lifecycle.md). The declared per-model serving state (loading, ready, failed, unknown) and why it is declared: [docs/operations/serving-state.md](docs/operations/serving-state.md).
- **Admin console** — Hub, Settings (including the worker pool sizes and the data structure of the hub's SQLite files), Machines (including a hosted Actions runner), machine identity, diagnostics: [docs/webapp/admin-console.md](docs/webapp/admin-console.md).
- **UX surface map** — every tab, sheet, dialog, menu, Settings row, empty and error state and key of the admin app in one checklist, with a diagram per area: [docs/ux-surfaces.yaml](docs/ux-surfaces.yaml); `python -m fleet_ratchets.ux_surface_map` writes the readable page, which is never committed.
- **Health watch** — per-machine leak and pressure verdict with a restart-or-reboot fix, a 30 s port-exhaustion watch that names the process holding the ports, plus a one-minute RAM, free-space and per-disk latency watch with Telegram alerts and a weekly stall summary, a daily Docker data disk size watch, and a report of what a log and temp cleanup would remove: [docs/operations/health-watch.md](docs/operations/health-watch.md).
- **Machine actions** — stop one flagged process, or recover WSL or Docker, from this machine or the tailnet: dry run, single-use confirm, protection list, audit log: [docs/operations/machine-actions.md](docs/operations/machine-actions.md).
- **Lane load** — what each lane and gate stage uses of the machine (CPU, memory, disk), now and over 30 days: [docs/operations/lane-load.md](docs/operations/lane-load.md).
- **Mac results** — the nightly Mac screenshots pulled over a read-only SSH key and sent to the owner's chat, once per run, plus a red `main` filed as an issue, a flake ledger and a morning digest line: [docs/models/mac-results.md](docs/models/mac-results.md).
- **E2E harness** — how the Playwright suite stays off the loopback ephemeral-port pool and names a drained one: [docs/webapp/e2e-loopback-ports.md](docs/webapp/e2e-loopback-ports.md).
- **Install** — a new PC, an update, moving an existing install (what to carry over) and uninstall: [docs/install.md](docs/install.md).
- **Running** — launchers, tray, Cloudflare tunnel, server adoption, LAN access: [docs/operations/running.md](docs/operations/running.md).
- **API usage** — Python/curl examples, token counting, audio and image calls, headers, CORS, the TypeSafe passthrough: [docs/clients/api-usage.md](docs/clients/api-usage.md).
- **Coding-agent usage** — the Code tab's usage accounting and the cached per-day, per-agent `GET /admin/api/code/usage/history`: [docs/clients/coding-agent-usage.md](docs/clients/coding-agent-usage.md). The per-turn session database behind the Sessions card (context %, session length and cost over time): [docs/clients/session-database.md](docs/clients/session-database.md). The usage history feeds a weekly per-agent digest and a token-budget alert on Telegram (`config/usage_digest.json`).
- **Telemetry** — Langfuse stack with 30-day retention, the Docker data disk cap and compaction recipe, and the client trace contract: [docs/operations/telemetry-langfuse.md](docs/operations/telemetry-langfuse.md), [docs/clients/clients-telemetry-contract.md](docs/clients/clients-telemetry-contract.md).
- **Speech and images** — [docs/audio/whisper-asr.md](docs/audio/whisper-asr.md), [docs/audio/add-tts.md](docs/audio/add-tts.md), [docs/audio/image-generation.md](docs/audio/image-generation.md).
- **Translate pre-flight** — Canary-1b-v2 on the Mac ANE vs `whisper_translate` vs the two-stage default, on public Spanish clips: [docs/audio/canary-translate-preflight.md](docs/audio/canary-translate-preflight.md).
- **Search** — self-hosted SearXNG: [docs/models/searxng.md](docs/models/searxng.md).
- **Limitations** — what the hub intentionally does not do: [docs/operations/limitations.md](docs/operations/limitations.md).
- **Repository layout** — annotated file tree: [docs/layout.md](docs/layout.md).

## Scope & usage policy

This is a **personal playground** for running your own experiments
against your own Claude Code and Google AI Pro subscriptions and your
own local GPU on devices you personally own. It is **not** a hosted
service, a multi-tenant proxy, or a way to share subscription access.

To stay clearly within Anthropic's and Google's terms, please use it
only as intended:

- ✅ **Do** use it locally to call Claude or Gemini from your own
  scripts, agents, and tools on devices you personally own.
- ✅ **Do** use it on a trusted LAN to reach your own second machine
  or VM (e.g. a local agent runtime).
- ✅ **Do** route non-cloud traffic to the local qwen/gemma backends
  as much as you like — those are your own weights on your own silicon.
- ❌ **Don't** share the endpoint with other people — for Claude or
  Gemini, that would be sharing subscription access, which neither
  Anthropic's [Consumer Terms](https://www.anthropic.com/legal/consumer-terms)
  nor Google's [Additional Terms](https://policies.google.com/terms/generative-ai)
  allow.
- ❌ **Don't** port-forward it to the public internet or host it
  behind a domain.
- ❌ **Don't** build a product, commercial service, or large automated
  pipeline on top of the Claude or Gemini paths — for anything beyond
  personal experimentation use the paid Anthropic API or Vertex AI /
  Gemini API, which their respective usage policies and commercial
  terms are designed for.
- ❌ **Don't** hammer `claude -p` or the `agy` CLI in tight loops; keep
  volume at human-in-the-loop speeds so you don't abuse the service or
  get rate-limited. The Antigravity CLI quota follows your Google AI
  Pro / Ultra plan and is shared with the Antigravity IDE, so heavy hub
  use can also starve your IDE assistant. The local backends are
  rate-limited only by your GPU.

If your use case goes beyond "me, tinkering on my own machine,"
switch to the Anthropic API for Claude. When in doubt, check
[anthropic.com/legal](https://www.anthropic.com/legal/) or email
Anthropic support. This repo is provided as-is, with no
guarantee that it complies with Anthropic's terms for any particular
use.


## Setup

Install and first run, from a fresh clone to a first request, are numbered steps
in [docs/start-here.md](docs/start-here.md).

## Run

```bat
run_hub.bat        :: FastAPI hub on :8000 (the admin webapp lives inside it at /admin)
tray.bat           :: Windows system-tray launcher: starts the hub, toggles models, opens /admin
launchers\run_model.bat <id>   :: one model backend, id from config/models.yaml
launchers\run_all.bat          :: every backend enabled for this host
```

On macOS / Linux use `./run_hub.sh` and `./launchers/run_all.sh`. Open
`http://127.0.0.1:8000/admin/` for the admin webapp (Hub / Models / Play /
Code / Machines tabs). Launcher details, the tray, the Cloudflare tunnel and
LAN access: [docs/operations/running.md](docs/operations/running.md).

**Auth beyond loopback.** A hub whose `hub.bind_host` is not loopback serves the network only with a bearer token in `config/webapp_config.json` (`auth_token`). With no token, or an unreadable file, it binds `127.0.0.1` instead and logs a ❌ naming the fix. The Windows tray mints a token on boot; a Linux or macOS install sets one by hand before the hub can be reached from another machine.

**Restart.** `tray.bat --restart` stops the tray and the hub, reclaims the hub
port `:8000` by PID (scoped to this repo's `.venv`) and starts fresh. The
backend servers keep running and the new hub inherits them
([what stays up](docs/operations/running.md#tray-launcher-windows)).

| Touched | Restart |
| --- | --- |
| Hub code (`src/`, `app_web/`, config loaders) | `tray.bat --restart` |
| A model backend or TTS shim (llama-server row, whisper-server row, `src/tts_server.py`) | Stop/start that model from the Models tab or `launchers/run_model.bat <id>` — not a hub restart |

## Test

The verification gate runs byte-compile, the ratchets, unit tests and the Chromium e2e suite.
The e2e stage is routed by the diff: a docs-only change skips it and prints why, and anything
the router cannot read runs the full suite. No hosted workflow runs; the CI is a nightly on the
Mac Mini ([docs/webapp/ci-e2e-decision.md](docs/webapp/ci-e2e-decision.md)).

```powershell
.\scripts\verify-before-ship.ps1
```

The last stdout line of a gate run is `GATE-RESULT: PASS` or `GATE-RESULT: FAIL`; never pipe the gate when its exit code matters (`... | tail` reports `tail`'s status, so a red run reads green), and treat a run with no such line as not passed.

Every pytest run (unit and e2e) puts its temp files in one per-run folder under the system temp folder (`tests/conftest.py`, `tests/unit/temp_guard/`) and removes it on exit. A folder a test leaves directly in that root fails the run and is named on stderr, so a test that needs scratch space uses `tmp_path` and one that spawns a process waits for it to exit.

Unit tests alone (fast, no real `claude` / GPU calls):

```bat
.venv\Scripts\python -m pytest -q --ignore=tests/e2e
```

The gate also runs the repo's ratchets (baselines that only shrink, so debt never grows). [CLAUDE.md](CLAUDE.md#verification-gate) is the one list of what each ratchet fails on, how to run one alone and how to shrink its baseline; static needs Node for `npx jscpd` and `ruff` from `requirements-dev.txt`.

End-to-end smoke test (requires hub + whichever backends you care
about running):

```bat
.venv\Scripts\python scripts\smoke_test.py
```

It iterates every enabled model from the registry, skips backends
whose port isn't reachable, and reports per-model pass/fail.

## Observability

The hub emits OpenTelemetry traces + metrics via OTLP/HTTP into Langfuse's
`/api/public/otel` receiver on `:3000`, authenticated by the project key
pair, in a local Langfuse stack started by `launchers/start_langfuse.bat`. The admin SPA's
**Hub** tab shows stack health, a per-model leaderboard, and a
live trace feed with deep-links into the Langfuse UI for inspection.

Default mode captures raw prompts and completions — fine on a personal
localhost hub, but flip `OTEL_HASH_PROMPTS=true` (in `.env`) any time
the hub binds beyond loopback. `OTEL_SDK_DISABLED=true` turns
telemetry off entirely.

## License

[MIT](LICENSE). Use it, fork it, break it — just keep the copyright
notice. Note that the license covers *this code* only; your use of the
underlying `claude` CLI is still governed by Anthropic's terms (see
[Scope & usage policy](#scope--usage-policy) above) and the model
weights follow their own licenses
([Gemma terms](https://ai.google.dev/gemma/terms),
[Whisper / OpenAI MIT](https://github.com/openai/whisper/blob/main/LICENSE),
[Parakeet Ultra](https://huggingface.co/moondream/parakeet-ultra) (CC-BY-4.0:
post-trained by Moondream from NVIDIA's
[parakeet-tdt-0.6b-v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3),
CoreML build by [FluidInference](https://huggingface.co/FluidInference/parakeet-ultra-coreml);
runs through [FluidAudio](https://github.com/FluidInference/FluidAudio), Apache-2.0),
plus [Qwen](https://huggingface.co/Qwen) /
[GLM](https://huggingface.co/zai-org) for the demoted candidates).
