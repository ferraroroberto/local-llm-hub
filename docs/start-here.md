# Start here: install and run the Local LLM Hub

This page takes a new Windows PC from a fresh clone to a hub that answers a request, one step at a time. Each step has a command, a check that it worked, and what to do if it did not. Run the commands in PowerShell, from the repository root once you have cloned it. How the hub works once it runs: [quick-reference.md](quick-reference.md). Updating and moving an existing install: [install.md](install.md).

## 1. Check the prerequisites

You need Windows 10 or 11, `git`, Python 3.11 or newer, and Claude Code (`claude`) for the `claude-*` models. The local models also need an NVIDIA GPU on this PC.

```powershell
git --version
py -3 --version
claude --version
```

- **Check:** each command prints a version, and Python is 3.11 or newer.
- **If it fails:** install the missing tool, open a new terminal and run the check again. Without the `py` launcher, `python --version` on `PATH` is enough.

Two tools are needed only for their own feature: the Antigravity CLI (`agy`, step 4) for the `gemini-*` models, and `ffmpeg` on the PC that receives browser-recorded audio (WebM or Ogg uploads to `/v1/audio/transcriptions`; wav and mp4 never need it).

## 2. Clone and set up

```powershell
git clone https://github.com/ferraroroberto/local-llm-hub.git
cd local-llm-hub
.\setup.bat
```

- **Check:** the run ends with `Setup complete: every required item is ok.` and `$LASTEXITCODE` is `0`. An optional feature listed as `off` is expected here.
- **If it fails:** the report names the failing item (`missing` or `unknown`). Fix that item and run `.\setup.bat` again; a second run changes nothing that is already done. What setup creates and never overwrites: [install.md](install.md#install).

## 3. Sign in to Claude Code (human)

```powershell
claude auth login
claude auth status
```

- **Check:** `claude auth status` shows `"loggedIn": true`.
- **If it fails:** run `claude auth login` again and finish the sign-in in the browser it opens. The hub relays `claude-*` requests to this CLI on your subscription.

## 4. Optional: sign in to the Antigravity CLI (human)

Only for the `gemini-*` models. Install `agy` from [antigravity.google](https://antigravity.google), start it once, sign in with your Google account, then quit it.

```powershell
agy
agy models
```

- **Check:** `agy models` lists the Gemini models your account offers.
- **If it fails:** check that `agy --version` runs in a new terminal, then sign in again. Without `agy` the `gemini-*` requests return 502 and the rest of the hub works. Backend details: [gemini-agy-backend.md](models/gemini-agy-backend.md).

## 5. Choose this PC's host row (human)

[`config/models.yaml`](../config/models.yaml) has one row per machine under `hosts:`, and the row's `enabled:` list decides which local models this PC downloads and serves. A Windows PC that matches no row by name gets the Windows row marked `default: true`.

```powershell
& .\.venv\Scripts\python.exe -m src.install
```

- **Check:** the `Host profile resolves` line names the row you want and lists its models. The command takes about half a minute and exits `1` while downloads are still `missing`, which step 7 fixes.
- **If it fails:** to pick another row, set `LOCAL_LLM_HUB_HOST=<row id>` in `.env` (copy `.env.example` if you have none) and run the check again. An environment variable of the same name wins over `.env`. To change what a row downloads, edit its `enabled:` list; that file is tracked, so commit your change before the next update ([install.md](install.md#update)).

## 6. Optional: secrets in `.env` (human)

Nothing in `.env` is needed to boot. [`.env.example`](../.env.example) names each key and what it unlocks (Langfuse telemetry, the TypeSafe passthrough, Copilot billing, remote-machine keys). You type the values.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

- **Check:** this prints the names of the keys that are set, never their values: `Get-Content .env | Where-Object { $_ -match '^[A-Z_]+=.' } | ForEach-Object { ($_ -split '=')[0] }`
- **If it fails:** a key you expected is not listed when its line is still commented out with `#` or has no value. A feature without its key reports itself as not configured.

## 7. Download the backends and model weights

Skip this step if you only use the `claude-*` and `gemini-*` models. It downloads what the host row enables: `llama.cpp` and `whisper.cpp` under `vendor/`, weights under `models/`, and the text-to-speech and image pieces when those roles are enabled. It is many gigabytes.

```powershell
& .\.venv\Scripts\python.exe -m src.install --fix
```

- **Check:** it ends with `overall: ok` or `overall: warn` and `$LASTEXITCODE` is `0`. A `warn` on a port in use is normal while the hub runs.
- **If it fails:** the rows still marked `missing` or `error`, and any `fix failed:` line, name what is left. Run the command again; it keeps what is already downloaded. Text-to-speech packages and GPU torch: [add-tts.md](audio/add-tts.md#dependencies--kept-off-the-base-install). The same checks and fix buttons are in **Settings › Health & install** in the admin webapp.

## 8. Start the hub

```powershell
.\tray.bat
```

The tray icon starts the hub on port 8000 and the models the host row starts eagerly. If Windows asks to let Python through the firewall, allow **Private** networks only (human).

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
(Invoke-RestMethod http://127.0.0.1:8000/admin/api/version).git_sha
git rev-parse --short HEAD
```

- **Check:** `status` is `ok`, and the two commit ids match. `http://127.0.0.1:8000/admin/` opens the admin webapp.
- **If it fails:** wait a few seconds and ask again. If the tray stopped, read `tray-crash.log` in the repository root. If the tray runs but nothing answers, quit it and run `.\run_hub.bat`, which prints the hub's errors in its window. A different commit id means another process holds port 8000: `Get-NetTCPConnection -LocalPort 8000` names it.

## 9. Send the first request

```powershell
$body = '{"model":"claude_haiku","max_tokens":20,"messages":[{"role":"user","content":"Reply with the single word ok"}]}'
(Invoke-RestMethod http://127.0.0.1:8000/v1/messages -Method Post -ContentType application/json -Body $body).content[0].text
```

- **Check:** it prints the model's reply, `ok`.
- **If it fails:** the error body says why. A CLI error means step 3 is not done; the **Hub** tab of the admin webapp streams the hub log. To try every enabled model, local ones included, run `& .\.venv\Scripts\python.exe scripts\smoke_test.py`.

## 10. Optional: record the machine's specs

A coding agent working in this repository reads `config/machine_specs.yaml` to recommend model sizes that fit your hardware. The hub runs without it. The file is git-ignored; its schema is [`config/machine_specs_example.yaml`](../config/machine_specs_example.yaml).

```powershell
& .\.venv\Scripts\python.exe scripts\detect_machine_specs.py
```

- **Check:** `Test-Path config\machine_specs.yaml` prints `True`.
- **If it fails:** copy the example to `config\machine_specs.yaml` and edit it by hand. On macOS or Linux the interpreter is `./.venv/bin/python`.

## 11. Optional: sign-in from other devices (human)

Calls from this PC need no credential. Other devices present the bearer token the tray created in `config/webapp_config.json`, or sign in to the admin webapp with a password you set here.

```powershell
& .\.venv\Scripts\python.exe -m src.password set
& .\.venv\Scripts\python.exe -m src.password status
```

- **Check:** `status` reports that a password hash is stored.
- **If it fails:** run `set` again; it prompts twice and both entries must match. LAN access, the Cloudflare tunnel and the security limits: [running.md](operations/running.md#lan-access).

## Next

- How the hub works behind the screens: [quick-reference.md](quick-reference.md).
- Calling it from Python or `curl`: [api-usage.md](clients/api-usage.md).
- Start at log on, update, migrate, uninstall: [install.md](install.md).
- macOS and Linux machines run the hub as satellites: [multi-host.md](operations/multi-host.md), [model-lifecycle.md](models/model-lifecycle.md).

## For an agent

Work the steps in order and run each success check before the next step: 1 prerequisites, 2 clone and set up, 3 Claude sign-in, 4 Antigravity sign-in, 5 host row, 6 `.env`, 7 downloads, 8 start, 9 first request, 10 machine specs, 11 password. Steps 4, 6, 7, 10 and 11 are optional; ask the owner which apply. Stop and ask the owner at every step marked **human**: step 3 (Claude sign-in), step 4 (Google sign-in), step 5 (which host row this PC is), step 6 (secret values), step 8 (the firewall prompt) and step 11 (the password). Ask before step 7, which downloads many gigabytes. Never invent a secret, never write a value into `.env` the owner has not given, and never delete a file to get past a failed step.
