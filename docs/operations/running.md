# Running the hub

```bat
run_hub.bat                      :: FastAPI hub on :8000 (the admin
                                 :: webapp lives inside it at /admin)

:: One parameterized launcher, id from config/models.yaml
launchers\run_model.bat <id>               :: see config/models.yaml for ids, roles and placement
launchers\run_all.bat                      :: start every backend in `enabled:` for this host
```

(macOS / Linux: `./run_hub.sh`, `./launchers/run_all.sh`, etc. For
boot-time start + keep-alive on a headless Linux satellite, install the
systemd unit at `assets/deploy/linux/systemd/local-llm-hub.service` instead — see
[model-lifecycle.md](../models/model-lifecycle.md).)

Once the hub is running, open `http://127.0.0.1:8000/admin/` for the
admin webapp — five tabs (Hub / Models / Play / Code / Machines) covering every operational concern. The
header gear opens Settings, where a Small / Default / Large text-size control
(persisted in the browser) scales every tab. Going to `http://127.0.0.1:8000/`
redirects there.

## Tray launcher (Windows)

```bat
tray.bat
```

Starts a resident system-tray icon (silent — no terminal window) that:

- Auto-starts the hub on :8000. Hub startup then brings up, for every launch
  surface (tray, `run_hub.bat`, or `python -m src.run_backend hub`):
  - the **registry-derived model set** — every `startup: eager` row in
    `config/models.yaml` whose preferred chain host is this machine
    (`model_registry.desired_model_ids`; see `config/models.yaml` for the
    current eager set on this host); `startup: on_demand` rows load on
    first request instead;
  - the **services** configured in **`config/startup_profile.json`**
    (gitignored live file; see the committed
    **[template](../../config/startup_profile.example.json)**,
    services only): Docker + Langfuse if `docker` / `langfuse` are
    `true` (via the same `launch_stack()` the Services card's manual launch
    button uses), and AgentsView if `agentsview` is `true`. Toggle any service
    off from the admin SPA's **Settings › Service startup** (the gear), or hand-edit the
    JSON. Peer wake/sync is *not* a startup-profile toggle — it is owned by
    the fleet reconcile loop, driven by the registry-derived desired state.
    The Docker VM's memory is capped host-side by `%USERPROFILE%\.wslconfig`
    (`[wsl2] memory=16GB`) — see
    [Host prerequisite: WSL memory cap](telemetry-langfuse.md#host-prerequisite-wsl-memory-cap).
- Lets you toggle any other enabled local model on/off from the
  **🧠 Models** submenu (multiple may run concurrently).
- Surfaces the admin webapp via **🚀 Open admin** — same `:8000/admin/`
  URL, opened in your default browser. Live logs, per-backend counters,
  live request stream, sparklines, and a 🩺 health/install panel all
  live there.
- Surfaces the **local URL**, the **LAN URL**, and (when configured)
  the **Cloudflare tunnel URL** as one-tap clipboard copies — the
  Cloudflare one comes with `?token=<bearer>` appended, which only the page's own
  script reads: it stores the token and strips it from the address bar. The server
  ignores a token in the query, so that link is a sign-in shortcut for the admin page
  and opens no API on its own.

Drop a shortcut to `tray.bat` in the Windows Startup folder
(`shell:startup`) so the box behaves as an always-on local-LLM
endpoint after login. Routine tray activity is silent; if the tray
ever crashes, a single-shot `tray-crash.log` is written at the repo
root with the traceback (delete it any time — it's only recreated on
the next crash).

**Hub output.** A hub the tray started writes its stdout and stderr, tracebacks
included, to `data/logs/server.log`, with a marker line at each start (PID) and
exit (exit code, missing when the tray itself is killed). The file stays within
2 MB with three older files beside it (`server.log.1` to `.3`); the helper is
`src.logfiles.server_log` from `fleet-helpers`. A hub relaunched by the admin's
Restart writes to `data/logs/restart.log` instead, because it outlives the tray's
pipe; the Mac LaunchAgent writes to `data/logs/launchagent.log`. launchd never
rotates that file, so the hub checks it every minute and, past 8 MB, trims it in
place to its newest 4 MB (`src/health/launchagent_log.py`). The bound holds while
the hub runs.

**Quit.** The tray menu's Quit stops the hub and then every model server of
this checkout: the ones this hub started, one still loading, the ones left
running across a restart and any started from `launchers/`. The tray does it
itself (`src/process/quit_backends.py`), because it force-ends the hub and the
hub's own shutdown step never runs. Quit leaves running another app's server on
a shared port (voice-transcriber's `whisper-server`), AgentsView and Docker
Desktop. If the hub is one the tray did not start, Quit leaves it and its model
servers running and says so.

**Safe restart.** `tray.bat --restart` stops the tray and the hub, reclaims
the hub port **:8000** by PID (scoped to this repo's `.venv`) and starts
fresh. What the hub started to outlive it keeps its PID and port:
`llama-server`, `whisper-server`, the TTS and Parakeet servers, ComfyUI,
AgentsView and Docker Desktop (with its containers). The new hub inherits the
backends. The list is `SPARE_MATCH` in `tray.bat`, handed to the shared
fleet-config tray helper, which walks the tray's process tree and leaves each
match and its children running. So a change to a running backend's row,
arguments, server binary or shim code applies only after you Stop and Start it
on the Models tab. See [CLAUDE.md](../../CLAUDE.md#internal-architecture) for the reclaim
mechanics. One-line restart matrix:

| Touched | Restart |
| --- | --- |
| Hub code (`src/`, `app_web/`, `CLAUDE.md`-tracked config loaders) | `tray.bat --restart` |
| A model backend/TTS shim (llama-server row, whisper-server row, `src/tts_server.py`) | Stop/start that model from the Models tab or `launchers/run_model.bat <id>` — not a hub restart |

## Cloudflare tunnel (optional)

For phone-side access from outside the LAN, run cloudflared with a
named tunnel. The repo ships `config/cloudflared.sample.yml` — copy it
to `config/cloudflared.yml`, fill in your tunnel UUID + hostname, and
the tray will pick the hostname up automatically and surface
**📋 Copy Cloudflare URL** in its menu. The hub itself doesn't spawn
cloudflared (you own its lifecycle); the tray only *reads* the config.

The admin webapp's bearer token is generated on first tray boot and
persisted to `config/webapp_config.json`. Loopback callers bypass it;
anyone reaching the hub over the tunnel must present
`Authorization: Bearer <token>` (or `x-api-key`). A URL that cannot carry a header (the
admin page's live streams, terminal socket and Frontier report tab) opens on a single-use `?ticket=` the page
mints first; the server never reads the token from the query string.

The hub never serves the network without that token. When `hub.bind_host`
is not loopback and `auth_token` is empty (or the file cannot be read), the
hub binds `127.0.0.1` only and logs a ❌ saying so. The Windows tray mints a
token before it starts the hub; a Linux (`run_hub.sh`) or macOS install has
no tray, so set one before the first start:
`python -c "from src.webapp_config import ensure_auth_token; ensure_auth_token()"`,
then restart the hub.

**Setting the admin password.** Settings → Security → Password opens a Set
password sheet (new and confirm); the new password works at once, with no
restart. The terminal setter is the fallback when the page cannot be reached,
and writes the same file: run `python -m src.password set` from the
repo root (prompts twice, never echoed or logged) to store a salted
PBKDF2-SHA256 hash in `config/app_password.json` (its own gitignored file
beside `src/`); `python -m src.password status` reports whether a hash is
stored, without revealing it. Until that hash exists, login falls back to
the plaintext `auth_password` field in `config/webapp_config.json` — the
legacy value `config/webapp_config.sample.json` still ships empty by
default; once a hash is set, `auth_password` is ignored.

Login attempts are logged to `auth.log` in the app's runtime-data directory (`C:\sqlite\local-llm-hub` on Windows, see `src/runtime_data.py`), not in the checkout.

The password route is rate-limited per client address by the vendored
`src/login_lockout.py`: the first five wrong passwords are free, each further
one makes that client wait 2 s, doubling to a 300 s cap, and a locked client
gets `429` with `Retry-After`. The PC itself (a direct loopback connection with
no proxy header and no foreign `Origin`) is never limited. Behind a tunnel
every public request arrives over loopback, so a request is keyed on
`cf-connecting-ip` (else the first `X-Forwarded-For` hop), believed only when
the socket is loopback. Three wrong passwords in a row from one client send one
message, built by the vendored `src/login_alert.py`, to the fleet's `attention`
Telegram chat through `notify_send`, the same transport as the resource watch,
so this repo holds no bot token or chat id. The message names the app, the
address and the count, never a password or token. Without the transport script the vendored `src/notify` sender is used when `.env` sets `LOCAL_LLM_HUB_TELEGRAM_BOT_TOKEN` and `LOCAL_LLM_HUB_TELEGRAM_CHAT_ID`; with neither
the alert is logged as `unconfigured` at warning level, never dropped silently. State is in memory and a restart clears it.

A missing `config/webapp_config.json` means "nothing configured yet"
(defaults). An **unreadable or malformed** one is a different state and
is never treated as defaults: the hub and `/admin` admit loopback
callers only — no token and no `extra_allowlist`, so Tailscale peers are
refused too — `/admin/api/login` answers 503
`webapp config could not be loaded`, and the tray leaves the file
untouched instead of minting a token over it. Each surface logs a
`could not load webapp_config` warning. Fix the file, then restart the
tray/hub.

## Server adoption between launchers

The hub on :8000 (and each per-model port :808x) is single-owner — TCP
allows only one process to bind a port. To make `tray.bat`,
`run_hub.bat`, the parameterized `launchers/run_model.bat <id>`, and the
admin SPA's Hub/Models tabs coexist, every launcher follows the same
**adopt-or-spawn** rule:

- If the port is already reachable, the launcher *adopts* the running
  process (no second spawn, no error) and treats it as up. A model
  backend's port is adopted only when its holder is confirmed to be that
  model's server binary (docs/operations/serving-state.md).
- Each launcher only stops what it spawned itself. Closing the tray
  doesn't stop a hub that `run_hub.bat` started, and vice versa.
- The admin webapp's **🧠 Models** tab distinguishes managed vs.
  adopted processes and surfaces the foreign PID so you can decide
  whether to take over.

The admin webapp's **🛰 Hub** tab streams the hub log over SSE — even
for an adopted hub, since the log lines come from the *current*
process's in-memory ring rather than a captured stdout.

Equivalent Python entrypoints (run from the project root):

```bat
.venv\Scripts\python -m src.run_backend hub
.venv\Scripts\python -m src.run_backend qwen35_4b
.venv\Scripts\python -m src.run_backend gemma4_26b
.venv\Scripts\python -m src.run_backend whisper
.venv\Scripts\python -m src.run_backend whisper_translate
.venv\Scripts\python -m src.run_backend piper
.venv\Scripts\python -m src.run_backend chatterbox
.venv\Scripts\python -m src.run_backend orpheus

:: Fallback (still enabled, not autostarted)
.venv\Scripts\python -m src.run_backend gemma4_e4b
.venv\Scripts\python -m src.run_backend qwen   :: cross-enabled for proxy only — see config/models.yaml for the owning host

:: Demoted (ad-hoc only; not in tray autostart, not auto-installed)
.venv\Scripts\python -m src.run_backend glm
```

The hub binds on `0.0.0.0:8000`, so other machines on your LAN can
also reach it. The llama-server backends bind on loopback — they're
only reachable through the hub.

## LAN access

The hub binds on `0.0.0.0:8000`, so any machine on the same network
(another laptop, a VM, an agent like openclaw running next to you) can
use it.

1. **Start the hub** (either `run_hub.bat` / `.sh` at the repo root,
   or `tray.bat` on Windows — the tray autostarts the hub). Start any
   local backends you need from `launchers/run_model.bat <id>` or the
   admin webapp's **🧠 Models** tab.
2. **Find your LAN IP.** The admin webapp's **🛰 Hub** tab shows it
   as a clickable **LAN** link. From a terminal:

   ```bat
   ipconfig | findstr IPv4
   ```

3. **First run on Windows:** the firewall will prompt to allow Python
   through. Accept on **Private** networks only — never Public.
4. **Point the remote client at the LAN URL**, with the bearer token
   from `config/webapp_config.json` (loopback callers skip this; every
   non-loopback caller — including a LAN client — must present it):

   ```python
   from anthropic import Anthropic
   client = Anthropic(
       api_key="local-dummy",
       base_url="http://192.168.1.42:8000",   # your LAN IP here
       default_headers={"Authorization": "Bearer <token from config/webapp_config.json>"},
   )
   ```

**Security caveats.** The hub is **not** unauthenticated: loopback
callers bypass auth, but `ParentBearerTokenMiddleware`
(`app_web/middleware.py`) gates every non-loopback caller — including
`/v1/messages` and `/v1/chat/completions`, not just `/admin` — behind
the bearer token generated on first tray boot and persisted to
`config/webapp_config.json` (see *Cloudflare tunnel* above), unless the
caller's IP matches `extra_allowlist` in that same config (e.g. a
Tailscale peer). Anyone on the LAN who doesn't have the token still
can't reach it. That said, still only run this on trusted networks (home
LAN, office LAN you own): the token lives in a plaintext local file, and
a compromised LAN peer that reads it can spend your Claude quota and
burn your GPU. Do **not** port-forward the hub to the public internet,
and do not accept the firewall prompt on Public networks (cafés,
airports, hotel Wi-Fi).

