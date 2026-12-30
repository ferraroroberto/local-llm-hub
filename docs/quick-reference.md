# Quick reference: how the Local LLM Hub works

The hub is one HTTP server that takes Anthropic-shaped and OpenAI-shaped requests and routes each by its `model` name: to a subscription CLI, to a model server on this PC, or to another machine's hub that owns the model. It also proxies speech-to-text, text-to-speech and image generation, and serves an admin webapp at `/admin/`. Installing it: [start-here.md](start-here.md).

## Processes

| Process | Started by | Does |
|---|---|---|
| Tray | `tray.bat` | Owns the hub's lifecycle, toggles models, opens `/admin` |
| Hub | the tray, or `run_hub.bat` | Routes requests, serves the admin webapp, loads and unloads models, runs the health watches |
| `claude`, `agy` | the hub, per request | Answer `claude-*` and `gemini-*` on your subscription |
| `llama-server` | the hub, the Models tab, or `launchers\run_model.bat <id>` | One open-weight chat model each |
| `whisper-server`, Parakeet server | same | Speech-to-text |
| TTS server (`src.tts_server`) | same | Text-to-speech |
| ComfyUI | same | Local image generation |
| Langfuse, SearXNG | `launchers/start_langfuse.bat`, `launchers/start_searxng.bat` (Docker); the hub can start Langfuse | Telemetry store, web search |
| AgentsView | the hub, when enabled | Optional source for the Code tab |

A model row marked `startup: eager` comes up with the hub; `on_demand` loads on its first request and can unload when idle ([model-lifecycle.md](models/model-lifecycle.md)). Quitting the tray stops the hub and its model servers. A restart leaves the model servers running, and the new hub inherits them ([running.md](operations/running.md#tray-launcher-windows)).

## Ports

| Port | Serves | Notes |
|---|---|---|
| `:8000` | Hub: API and `/admin/` | Binds every interface; set by `hub.port` in `config/models.yaml`. Non-loopback callers need the token |
| `:8081`, `:8082`, `:8086`, `:8087`, `:8088` | `llama-server` chat models | Reached through the hub |
| `:8090`, `:8091`, `:8094` | `whisper-server` | `:8090` is shared with voice-transcriber: whichever starts first owns it |
| `:8098` | Parakeet speech-to-text | macOS only |
| `:8092`, `:8093`, `:8095`, `:8096` | Text-to-speech servers | `:8093` also runs a `llama-server` child on `:18093` |
| `:8188`, `:8190` | ComfyUI image models | |
| `:3000` | Langfuse | Docker |
| `:8085` | SearXNG | Docker |
| `:8080` | AgentsView | Its default; configurable |

Which model uses which port, and which machine owns it, is [`config/models.yaml`](../config/models.yaml)'s answer alone.

## Where state lives

| State | Location | Kept across an update |
|---|---|---|
| Model registry, roles, machine rows | `config/models.yaml` (tracked) | comes from git |
| Token, allowlist, CORS origins | `config/webapp_config.json` | yes, setup only adds missing keys |
| Secrets and sign-in password | `.env`, `config/app_password.json` | yes, never committed |
| Private machine addresses, tunnel | `config/machines.local.yaml`, `config/cloudflared.yml` | yes |
| Settings the admin writes | `config/startup_profile.json`, `config/worker_pools.json`, `config/diagnostics_settings.json`, `config/fleet_maintenance.json` | yes |
| Vocabulary and voices | `config/aliases.local.json`, `config/transcription_glossary*.json`, `config/tts_voices/` | yes |
| Code-tab history, telemetry files | `data/` | yes |
| Usage, diagnostics and watch databases, sign-in log (`auth.log`), restart status | the runtime-data folder outside the repository (`LOCAL_LLM_HUB_DATA_DIR` or `FLEET_DATA_ROOT` moves it; default in [install.md](install.md#migrate)) | yes |
| Downloaded binaries and weights | `vendor/`, `models/` | yes, but not copied by a migration |

The hub's log is held in memory and streamed on the **Hub** tab. A tray crash writes `tray-crash.log` in the repository root.

## Restart matrix

| You changed | Restart |
|---|---|
| Python under `src/`, `app_web/` or `tray/` | `.\tray.bat --restart` |
| Files under `app_web/static/` | `.\tray.bat --restart` (the hub stamps asset versions when it starts) |
| `config/models.yaml`, `config/webapp_config.json`, `.env` | `.\tray.bat --restart`; also Stop and Start a running model whose row changed |
| A model server: its row, its binary, `src/tts_server.py`, an engine under `src/tts_engines/` | Stop and Start that model on the Models tab, not a hub restart |
| `requirements.txt` | `.\setup.bat`, then `.\tray.bat --restart` |
| Docs only | nothing |

`tray.bat --restart` needs the shared tray helper from a fleet-config checkout. The build the running hub serves is `git_sha` at `http://127.0.0.1:8000/admin/api/version`; compare it with `git rev-parse --short HEAD` before calling a change live. `/health` only says that something is listening.

## Go deeper

- Request flow at a glance: [architecture-overview.md](architecture/architecture-overview.md); component map: [architecture.mmd](architecture.mmd); per-backend sequences: [project-structure.md](architecture/project-structure.md).
- Models, roles and aliases: [models-and-roles.md](models/models-and-roles.md).
- Other machines, placement and failover: [multi-host.md](operations/multi-host.md).
- Launchers, tray, adoption of running servers, tunnel, LAN: [running.md](operations/running.md).
- The admin webapp: [admin-console.md](webapp/admin-console.md).
- Install, update, migrate, uninstall: [install.md](install.md).
- What the hub does not do: [limitations.md](operations/limitations.md).
- Where code goes: [layout.md](layout.md).
