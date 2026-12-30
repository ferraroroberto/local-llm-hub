# Telemetry & observability — OpenTelemetry + Langfuse

The hub emits OpenTelemetry traces, metrics, and log-record correlation
via OTLP/HTTP into Langfuse's `/api/public/otel` receiver on `:3000`,
authenticated by the project key pair, in a local Langfuse stack. Trace
data is portable (Langfuse is the durable store; the OTel side is
vendor-neutral so the hub can repoint at Phoenix / Grafana / Honeycomb
later with one env var change). Everything below is local-only and
personal-scale by design — default-on prompt capture, single-host
Langfuse.

## Host prerequisite: WSL memory cap

Docker Desktop runs the Langfuse stack and SearXNG inside a WSL 2 VM. With no
`%USERPROFILE%\.wslconfig`, that VM may grow to half of host RAM, and it never
gives the memory back to Windows. Almost all of it is Linux page cache and
kernel slab, not memory the containers use. On the reference machine it grew to
35 GB and then 62 GB while the containers' anonymous memory was about 3 GB. MinIO
holds most of it, because Langfuse writes many small event objects to it
(`LANGFUSE_S3_EVENT_UPLOAD_*` in `assets/deploy/docker/langfuse/docker-compose.yml`).

Cap the VM with `%USERPROFILE%\.wslconfig`:

```ini
[wsl2]
memory=16GB
```

### Sizing

The cap is sized from measured anonymous memory, the part the kernel cannot
reclaim, plus headroom. Page cache and slab are reclaimable, so they fill
whatever cap is set and do not need room of their own.

| Container | Anonymous memory (cgroup `anon`), 2026-10-04 |
|---|---|
| `langfuse-clickhouse-1` | 475 MiB |
| `langfuse-langfuse-web-1` | 475 MiB |
| `langfuse-langfuse-worker-1` | 344 MiB |
| `langfuse-minio-1` | 317 MiB |
| `langfuse-postgres-1` / `redis-1` / `searxng` | 19 / 5 / 12 MiB |
| **Total** | **about 1.7 GiB** |

An earlier reading, taken while ClickHouse was busy, was about 3 GB. 16 GB is
about 5x that peak, so merges and Langfuse spikes have headroom. Leave
`processors` and `swap` at their defaults. With the 16 GB cap in place the VM
sat at 15.5 GB two days later, which is the expected steady state: MinIO's page
cache (11 GiB `file` plus 1.4 GiB `kernel`) fills the cap rather than growing
past it.

Raise the value if `docker inspect -f '{{.State.OOMKilled}}' <container>` ever
reports `true`.

### Optional: `autoMemoryReclaim`

Microsoft's [`.wslconfig` reference][wslconfig] lists
`[experimental] autoMemoryReclaim` with the values `disabled`, `gradual` and
`dropCache`, and `dropCache` is the default, so reclaim is already on. It is
not part of the proposed file. The `memory` cap is what bounds the VM; reclaim
only changes how quickly cache goes back to Windows. Add it only if, after a
day under the cap, `vmmemWSL` sits at the cap while the containers' `anon`
memory is far lower and Windows is short of RAM:

```ini
[experimental]
autoMemoryReclaim=gradual
```

`gradual` returns cached memory slowly, which is gentler on MinIO's working set
than `dropCache`. Revert to the default by deleting the key.

### Apply

This is a machine-level change that stops every WSL 2 distro on the host,
Langfuse and SearXNG included, until they are restarted. Do it deliberately,
not unattended.

1. Save the file as `%USERPROFILE%\.wslconfig` (sizes need a unit: `16GB`,
   `512MB`; a missing or malformed file is silently ignored).
2. `wsl --shutdown`, then wait until `wsl --list --running` reports no running
   distributions (Microsoft's 8-second rule).
3. Start Docker Desktop again. The containers come back through their restart
   policies; re-running `launchers/start_langfuse.bat` is idempotent and safe.
4. Check health:

   ```powershell
   docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}"   # limit column = 15.62GiB, not ~62 GiB
   docker ps --format "table {{.Names}}\t{{.Status}}"                   # all 7 Up, those with healthchecks healthy
   docker ps -q | % { docker inspect -f '{{.Name}} OOMKilled={{.State.OOMKilled}}' $_ }   # all false
   Get-Process vmmemWSL | Select-Object @{n='WS_GB';e={[math]::Round($_.WorkingSet64/1GB,1)}}
   ```

   Then confirm the hub sees the stack: `GET /admin/api/services/status`
   (or the Hub tab's Services card) reports Docker up and Langfuse reachable,
   SearXNG answers on its port, and `GET /admin/api/version` still returns the
   hub's build. Make one request through the hub and confirm the trace appears
   in Langfuse (`http://localhost:3000`).
5. If `http://localhost:3000` returns empty replies although `docker ps` shows
   the web container up, `docker restart langfuse-langfuse-web-1` re-publishes
   the port (a stale port forward after the VM restart).
6. If `http://localhost:3000` hangs but `http://127.0.0.1:3000` answers, the
   name resolves to IPv6 first. The hub dials `127.0.0.1` by default
   (`LANGFUSE_HOST`), so keep that value rather than `localhost`.

The hub itself, whisper and the llama-server backends run on the host and are
not touched by this.

### Rollback

1. Delete `%USERPROFILE%\.wslconfig` (or comment out the `memory=` line).
2. `wsl --shutdown`, wait for `wsl --list --running` to report nothing, start
   Docker Desktop, and repeat the health checks above. `docker stats` should
   show the default limit again (50% of host RAM).

[wslconfig]: https://learn.microsoft.com/en-us/windows/wsl/wsl-config

## Retention

Langfuse data ages out after `LANGFUSE_RETENTION_DAYS` days, 30 by default. To change it, set the value in `assets/deploy/docker/langfuse/.env`, the file compose reads its variables from (see `.env.example` there), then run `launchers/start_langfuse.bat` again. The value reaches three places, all declared in `assets/deploy/docker/langfuse/docker-compose.yml`. Each is re-applied on every `up`, so it survives `compose down/up` and an image upgrade:

| What | How it ages out |
|---|---|
| Traces, observations, scores and the event-file index (`traces`, `observations`, `scores`, `blob_storage_file_log` in ClickHouse) | A table TTL set by the one-shot `langfuse-retention` service (`retention/clickhouse-retention.sh`). It waits for Langfuse's migrations, sets the TTL on each table, and skips any table whose TTL already matches. |
| Raw ingestion event uploads (`events/` in the MinIO `langfuse` bucket) | An S3 lifecycle expiry rule imported by the one-shot `minio-retention` service (`retention/minio-retention.sh`). |
| ClickHouse's own diagnostic logs (`query_log`, `trace_log`, `metric_log`, `asynchronous_metric_log`, `part_log`, `processors_profile_log`, `opentelemetry_span_log`) | A TTL in `clickhouse/system-log-ttl.xml`, mounted into ClickHouse's `config.d`. |

The diagnostic logs are most of ClickHouse's disk use: before retention they held about 35 GB, against about 3 GB for the Langfuse tables. When ClickHouse first starts with the TTL config, it renames a log table that has no TTL to `<name>_0` and starts a new one. `langfuse-retention` gives those renamed tables the same TTL, so they empty out on the same window and are never deleted by hand.

Langfuse's own data-retention setting is not used. On a self-hosted stack it is an Enterprise Edition feature: its code is in the worker's `ee/` tree, and Langfuse's data-retention page lists Self Hosted as Enterprise Edition.

Check that retention is active on the live stack:

```powershell
docker logs langfuse-langfuse-retention-1        # one line per table, then "ClickHouse retention: 30 days"
docker logs langfuse-minio-retention-1           # the rule table, then "MinIO retention: events/ expire after 30 days"
docker exec langfuse-clickhouse-1 clickhouse-client -q "SELECT database, name, extract(engine_full, 'TTL [^S]*') FROM system.tables WHERE engine_full LIKE '%TTL%'"
docker exec langfuse-clickhouse-1 clickhouse-client -q "SELECT min(timestamp) FROM traces"   # no older than the window, once the TTL has run
```

A deletion makes room inside the Docker data disk, but the disk file on the host does not shrink by itself. See [Docker data disk](#docker-data-disk).

## Docker data disk

Docker Desktop keeps every image, container and volume in one dynamic virtual disk, `docker_data.vhdx`, by default in `%LOCALAPPDATA%\Docker\wsl\disk\` ([it can be elsewhere](#finding-the-disk-file)). The file grows as Docker writes, and it does not return the blocks Docker frees. It can therefore sit hundreds of GB above what the disk holds: on the reference machine it reached 766 GB while about 131 GB was in use inside.

Everything in this section is a machine-level setting, so it is the owner's to apply. The hub only measures. The facts below were checked against the installed versions: Docker Desktop 4.95.0 on the WSL 2 backend, and WSL 2.7.3.

### The cap

- **The file's hard ceiling is the virtual disk's size, 1 TiB here.** A dynamic VHDX cannot grow past its virtual size. The watch reads that size from the file's own header (MS-VHDX metadata). The ceiling is larger than the free space on C:, so the disk alone can fill the system drive.
- **Docker Desktop has no disk limit for the WSL 2 backend.** Docker's settings reference lists "Disk usage limit" (Resources > Advanced) for Mac, Linux and Windows Hyper-V only. For WSL 2 it covers memory, CPU and swap. On this machine `%APPDATA%\Docker\settings-store.json` holds no disk-size key.
- **Lowering the virtual size has no supported route.** Docker documents none for WSL 2, and Microsoft's WSL disk-space page says shrinking a virtual disk "is much more complicated" than growing it. Do not resize the VHDX by hand.

So the cap is kept by three things together: retention (data stops growing without bound), compaction (below; it gives the freed space back) and the size watch (it says when compaction is due). If C: must never hold the disk at all, move it: **Settings > Resources > Advanced > Disk image location** in Docker Desktop is the supported way, to any drive with room for the full 1 TiB ceiling. Moving it copies the file, so compact first.

### Finding the disk file

A disk moved through Disk image location is at `<that location>\DockerDesktopWSL\disk\docker_data.vhdx`, not under `%LOCALAPPDATA%`. This sets `$disk` to the real path in either case, from the folder WSL has registered for the `docker-desktop` distro, and prints the path and the file's size in GB. The compaction and reset steps use `$disk`, so run it in the same PowerShell window as they do.

```powershell
$base = (Get-ChildItem HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss | Get-ItemProperty | Where-Object DistributionName -eq 'docker-desktop').BasePath -replace '^\\\\\?\\'
$disk = Join-Path (Split-Path $base) 'disk\docker_data.vhdx'
$disk
(Get-Item $disk).Length / 1GB
```

### Sparse disk

- `wsl --manage <distro> --set-sparse true` exists in WSL 2.7.3 (`wsl --help`), but it acts on a registered distro's disk. The only registered distro here is `docker-desktop`, whose disk is `wsl\main\ext4.vhdx` (0.1 GB). `docker_data.vhdx` is not a distro, so the switch does not reach it.
- `.wslconfig` `[experimental] sparseVhd=true` applies only to newly created VHDs, according to Microsoft's `.wslconfig` reference. Whether Docker creates its data disk through that path is not documented, and it has not been tested here.
- Docker's 4.59.0 release notes say it "temporarily disabled VHDX compaction for the WSL data disk". No later note seen re-enables it.
- `fsutil sparse queryflag` reports that the file is not sparse. Do not set the NTFS sparse flag by hand: no supported setting backs it.

So there is no supported sparse switch for the existing data disk on these versions, and freed space comes back only through compaction.

### Compacting the Docker data disk

Run this once, after retention has removed the old data: start the stack with retention, then wait a day for the TTLs to run. Run it again whenever the size watch reaches `watch`. It stops every container and every WSL distro until Docker Desktop is started again, so choose a quiet moment.

1. Optional, while Docker still runs: free the deleted blocks inside the disk, so the compaction can find them. The hub has not run this command:

   ```powershell
   wsl -d docker-desktop -e fstrim -v /mnt/docker-desktop-disk
   ```

2. Quit Docker Desktop: tray icon, then **Quit Docker Desktop**.
3. `wsl --shutdown`, then wait until `wsl --list --running` lists nothing.
4. In an **elevated** PowerShell, set `$disk` with [Finding the disk file](#finding-the-disk-file), then compact (the `Optimize-VHD` cmdlet comes from the Hyper-V module, which is installed here):

   ```powershell
   Optimize-VHD -Path $disk -Mode Full
   ```

   Without the Hyper-V module, use `diskpart` from an elevated prompt instead, with the path `$disk` printed:

   ```text
   select vdisk file="<the path $disk printed>"
   attach vdisk readonly
   compact vdisk
   detach vdisk
   exit
   ```

5. Start Docker Desktop. The containers come back through their restart policies, and running `launchers/start_langfuse.bat` again is safe. Then run the health checks under [Apply](#apply).
6. Compare the file's size before and after: `(Get-Item $disk).Length / 1GB`.

If the file barely shrinks, see [Resetting Langfuse](#resetting-langfuse).

### The size watch

The hub's health watch reads the disk once a day: the file's size on the host, the virtual size from the file's header, and, while Docker runs, the ext4 use inside the disk (`wsl -d docker-desktop -e df`). The file at 70 % of the cap is `watch` and at 90 % is `act`: the cap is 200 GB (`docker_disk.cap_gb` in `config/health_watch.json`), so the file warns at 140 GB and escalates at 180 GB, well before the 1 TiB ceiling. The result appears in the Machines row, in `GET /admin/api/machines/health` (`docker_disk` block and a `docker_disk_percent` finding), and as a warning line in the hub log. With `cap_gb` null the cap is the virtual size instead. The file is read from `%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx` unless `docker_disk.vhdx_path` names another: Docker Desktop does not write a moved disk image location into its settings file, so a machine whose disk moved sets `vhdx_path` in `config/health_watch.local.json`, a git-ignored file merged over the shared one (the hub reads it on the next sample). Sizes are in GB of 2^30 bytes, the unit Windows Explorer shows. A file it cannot read, or a virtual size it cannot read with no `cap_gb` set, is `unknown`, never fine. The inside read only adds detail (how much a compaction would return): when it fails the reason says so, and the size verdict stands on the two file reads. The watch is read-only and never compacts, trims or prunes anything.

## Resetting Langfuse

Use this when the Docker data disk has grown out of control and compaction does not give the space back. On the reference machine the file was still 682 GB after an `fstrim` and two `Optimize-VHD -Mode Full` runs. Both paths below delete data and are the owner's to run; the hub runs neither. They come from the compose file and Docker's documentation, and have not been run end to end on the reference machine.

### Full Docker purge

**Lost.** Everything Docker Desktop stores, for every project on the machine, not only this one:

- every volume, other projects' included. For Langfuse that is the login, organisation, project, API keys and prompts (Postgres) and all traces and scores (ClickHouse, MinIO);
- every cached image, container, network and build cache.

**Kept.** Docker Desktop's settings, and the files on the host: both `.env` files (the repo's and `assets/deploy/docker/langfuse/`), the compose files, `%USERPROFILE%\.wslconfig` and SearXNG's `settings.yml`. Other projects' stacks have to be started again from their own compose files.

Run these in PowerShell from the repo root.

1. With Docker Desktop running, list what the purge removes, and copy out anything another project needs. Then run [Finding the disk file](#finding-the-disk-file) and note the size.

   ```powershell
   docker ps -a
   docker volume ls
   docker image ls
   ```

2. In Docker Desktop, open **Troubleshoot** (from the Docker tray menu, or the icon near the top right of the Dashboard), choose **Clean / Purge data** (Docker's documentation calls it **Clean up data**) and confirm. Do not choose **Reset to factory defaults**: that resets the settings too.

3. Wait until Docker Desktop reports that it is running. Check that **Settings > Resources > Advanced > Disk image location** still shows your folder, then check the size at that location:

   ```powershell
   (Get-Item $disk).Length / 1GB
   ```

   Expect a small fraction of the size from step 1. If it is still about the same, the purge did not recreate the disk: do not delete the file by hand, [compact it](#compacting-the-docker-data-disk) instead.

4. Start both stacks. The first run downloads the images again. MinIO's is [`cgr.dev/chainguard/minio`](#minio-image), from Chainguard's registry rather than Docker Hub.

   ```powershell
   .\launchers\start_langfuse.bat
   .\launchers\start_searxng.bat
   ```

   Then wait until Langfuse answers with status `OK` (the first start runs its database migrations):

   ```powershell
   Invoke-RestMethod http://127.0.0.1:3000/api/public/health
   ```

5. Open `http://localhost:3000`, sign up, create an organisation and a project, and create an API key pair in the project's settings.

6. Put the two new keys in the repo root's `.env` yourself, replacing the old values of `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`. Do not paste them anywhere else.

   ```powershell
   notepad .env
   ```

7. Restart the hub so it reads the new keys:

   ```powershell
   .\.venv\Scripts\python.exe -m src.restart_check restart --port 8000 --version-path /admin/api/version
   ```

8. Straight after the restart, read the telemetry line from the hub's log. `curl.exe` follows the live log, so it is stopped after 4 seconds:

   ```powershell
   curl.exe -s -N --max-time 4 http://127.0.0.1:8000/admin/api/hub/log/tail | Select-String 'OTel initialised'
   ```

   The line must show `auth=yes`. `auth=MISSING` means a key is absent from `.env`. No line at all confirms nothing: it has scrolled out of the last 200 lines, so look in the Hub tab's **Server log** or repeat step 7.

9. Send one test request and find its trace. The model name does not exist, so the hub answers `400` without loading a model or spending tokens, and still writes a trace:

   ```powershell
   $body = '{"model":"reset-check","max_tokens":1,"messages":[{"role":"user","content":"reset check"}]}'
   try { Invoke-RestMethod http://127.0.0.1:8000/v1/messages -Method Post -ContentType 'application/json' -Body $body } catch { $_.Exception.Response.StatusCode.value__ }
   ```

   Within a minute a new trace marked as an error appears under **Tracing** in the new Langfuse project. `auth=yes` only says both keys are set; this trace is what shows they are right. If none appears, check the two keys and repeat from step 7.

The retention services set the TTLs again on this first start; confirm with the commands under [Retention](#retention).

### Keeping the keys

This removes only the three trace and log volumes, so the login, project, API keys, prompts, images and other projects' data stay. The space it frees stays inside the disk file until [compaction](#compacting-the-docker-data-disk), so it does not help where compaction fails, as on the reference machine.

```powershell
.\launchers\stop_langfuse.bat
docker volume rm langfuse_langfuse_clickhouse_data langfuse_langfuse_clickhouse_logs langfuse_langfuse_minio
```

Compact the disk, then run `.\launchers\start_langfuse.bat`, which creates the volumes empty and applies retention again. The keys do not change, so the hub needs no restart; check with step 9 above. Do not use `docker compose down -v`: it drops the Postgres volume too.

## MinIO image

The `minio` and `minio-retention` services run `cgr.dev/chainguard/minio`, the image Langfuse's own compose file uses; `minio/minio` is no longer on Docker Hub. The compose file pins it by digest, so moving to a newer MinIO means changing that digest.

The image defaults to a non-root user, and the compose file runs the server as root (`user: "0:0"`). A volume written as root cannot be opened by the non-root user: MinIO exits with `Unable to write to the backend`.

## Quick start

```bat
:: 1. Start the stack (Docker Desktop must be running; pulls ~3 GB the first time)
launchers/start_langfuse.bat

:: 2. Open http://localhost:3000, create a user + project, copy the
::    public + secret keys.

:: 3. Drop the keys into .env at repo root:
::      LANGFUSE_PUBLIC_KEY=pk-lf-...
::      LANGFUSE_SECRET_KEY=sk-lf-...
::    The OTLP exporter uses these to authenticate against Langfuse's
::    /api/public/otel/v1/traces receiver; without them every span is
::    rejected and the Hub trace sheet's Langfuse links land on
::    "Trace not found". The hub logs `auth=MISSING` at startup if either
::    is absent — easy to spot.

:: 4. Start the hub (or restart if it was already running so OTel picks up env)
run_hub.bat

:: 5. Open the admin SPA -> Hub (Activity, and Services > Langfuse)
::    http://127.0.0.1:8000/admin/
```

The admin's **Hub** tab carries it all (there is no separate Telemetry
pane): Services › **Langfuse** opens the stack health,
Telemetry export state, Hide personal data, endpoint, Open Langfuse UI and the offline hint; the
**Activity** feed lists every request with a trace sheet (prompt and
completion preview, thumbs score, Open in Langfuse); **By model** is the
per-model leaderboard from the hub's in-memory ring (so it works even when
Langfuse is offline). A `#telemetry` link opens Hub Activity.

## Accessing Langfuse from mobile / LAN / Tailscale / Cloudflare

The Hub trace sheet's **Open in Langfuse** link (and **Open Langfuse UI** in
the Langfuse sheet and Settings › About) build the URL the **browser** will
hit using this rule, in order:

1. If `LANGFUSE_PUBLIC_URL` is set in `.env`, use it verbatim. Right for
   anything that isn't `<same-host>:3000` — Tailscale Serve, Cloudflare
   Tunnel, a custom domain in front of a reverse proxy.
2. Otherwise reuse the hostname the SPA itself was loaded from and swap
   the port for `langfuse_port` (default `3000`). Works automatically
   across **localhost / LAN** because the hub and Langfuse share the
   machine — the hostname your browser used to reach `:8000` also
   reaches `:3000`.

For **Tailscale on mobile** the bare `<host>:3000` path *also* works in
principle, but Windows Firewall blocks inbound TCP 3000 by default
(only :8000 has a pre-existing exception from the hub's first-launch
prompt). Two ways to get past it:

### A. Open Windows Firewall for TCP 3000 (one-time, needs admin)

```powershell
New-NetFirewallRule `
  -DisplayName "Langfuse local (docker) — TCP 3000" `
  -Direction Inbound -Protocol TCP -LocalPort 3000 `
  -Action Allow -Profile Private,Domain
```

Same posture as the hub's :8000 rule. After that, your phone hits
`http://<hub-pc>:3000/...` over Tailscale and Langfuse responds. Leave
`LANGFUSE_PUBLIC_URL` empty — the SPA's same-host port-swap is enough.

### B. Tailscale Serve in front of Langfuse (recommended)

No admin needed, runs over Tailscale's identity-aware proxy, and you
get a real TLS cert for free. Run **once** on the host machine:

```powershell
tailscale serve --bg --https=3000 http://localhost:3000
```

This exposes Langfuse at `https://<your-tailnet-host>.ts.net:3000/` to
every device on your tailnet. Verify with:

```powershell
tailscale serve status
# https://<your-host>.ts.net:3000 (tailnet only)
# |-- / proxy http://localhost:3000
```

Then set the public URL in `.env` so the Hub's Langfuse links
land at the Tailscale URL instead of the local one:

```
LANGFUSE_PUBLIC_URL=https://<your-host>.ts.net:3000
```

…and restart the hub. Tear the serve back down with
`tailscale serve --https=3000 off`.

### Cloudflare Tunnel

Same `LANGFUSE_PUBLIC_URL` slot — point it at the tunneled hostname.
Cloudflare needs its own ingress rule for Langfuse (the hub's tunnel
already covers :8000). One-line snippet for `cloudflared.yml`:

```yaml
ingress:
  - hostname: langfuse.example.com
    service: http://localhost:3000
  - hostname: hub.example.com
    service: http://localhost:8000
  - service: http_status:404
```

Then `LANGFUSE_PUBLIC_URL=https://langfuse.example.com`.

### Login is per-browser

Langfuse's sign-in session is stored as a cookie scoped to whichever
hostname you logged in on. The first time you open the deep-link on a
new device (or via a new hostname — `<hub-pc>.ts.net` vs `localhost`),
Langfuse will show its sign-in screen rather than the trace. Sign in
once; the cookie persists.

### Lost your Langfuse UI password

The UI login password is **not stored in plaintext anywhere** — not in
`.env`, not in the compose file. It's a bcrypt hash in the `users` table
of the `langfuse-postgres-1` container, so it can't be recovered, only
reset. The `postgres:16` image ships `pgcrypto`, whose `crypt()` /
`gen_salt('bf', 12)` produce the exact `$2a$12$…` bcrypt format Langfuse
verifies against:

```bat
docker exec langfuse-postgres-1 psql -U postgres -d postgres -c "CREATE EXTENSION IF NOT EXISTS pgcrypto; UPDATE users SET password = crypt('NEW_PASSWORD', gen_salt('bf', 12)) WHERE email='you@example.com';"
```

Success prints `UPDATE 1`; then log in at `http://localhost:3000` with
the new password. Avoid a single quote `'` in the password — it breaks
the SQL quoting. This touches **only** the UI login: the
`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` API keys in `.env` are
unaffected, so the hub keeps emitting traces throughout.

## What's captured

Every routed request creates an OTel span tree:

```
Root span: POST /v1/messages                                1620 ms
  gen_ai.system = llama_cpp
  gen_ai.request.model = qwen3.5-4b
  gen_ai.request.max_tokens = 512
  gen_ai.usage.input_tokens = 248
  gen_ai.usage.output_tokens = 312
  client.id = voice-transcriber               (from X-Client-Id)
  gen_ai.prompt = "..."                        (full text by default)
  gen_ai.completion = "..."
  +-- Child: HTTP POST 127.0.0.1:8088/v1/chat/completions  1580 ms
        gen_ai.response.time_to_first_token_ms = 142   (streaming only)
        gen_ai.response.tokens_per_second = 217.4      (streaming only)
        events: [first_token @ +142 ms, last_token @ +1580 ms]
  +-- Child: claude_cli.invoke                            1450 ms   (Claude path)
        claude_cli.exit_code = 0
        claude_cli.argv_hash = 3a5b8c
  +-- Child: gemini_cli.invoke                            2100 ms   (Gemini path)
        gemini_cli.model_switched = true
        events: [model_switch]
```

### Failed calls

Every request to a model-call route (`/v1/messages`, `/v1/chat/completions`,
`/v1/audio/*`, `/v1/images/*`, `/v1/systemone`) leaves exactly one admin
request-ring entry and one trace, whatever the outcome: a rejected caller
(401), a bad body (400/422), a backend that is down, slow or failing, and a
stream that broke after its 200 was sent. `ObservatoryMiddleware` in
`src/hub_observability.py` is the single writer of both, so no failure path
can skip one. The ring entry carries the trace id from the start, so the
Activity row links to Langfuse even when the route never ran.

A failure carries an **error class**, on the ring entry (`error_class`) and
on the root span (`hub.error.class`, `error.type`), so the conditions read
apart:

| Class | Condition |
|---|---|
| `bad_request` | the hub refused the request (unknown model, bad body, unservable field) |
| `unauthorized` | the bearer gate refused a non-loopback caller |
| `backend_not_loaded` | an on-demand backend failed to come up, or none is enabled |
| `backend_down` | nothing accepts connections on the backend's port, or the CLI is not installed |
| `timeout` | the backend or CLI ran past its deadline |
| `upstream_error` | the backend answered with an error, a CLI exited non-zero, or the reply was malformed |
| `client_disconnect` | the caller went away mid-stream |
| `internal_error` | an unhandled exception in the hub |

A failed span also gets `langfuse.observation.level = ERROR`, the error text
as `langfuse.observation.status_message`, and an `ERROR` span status. The
error text follows the prompt rule below: with `OTEL_HASH_PROMPTS=true` raw
exception text (which can echo the prompt, a vendor error body or a CLI's
stderr) is dropped and the ring and span show only the class label and the
status, e.g. `backend timed out (HTTP 502)`.

Metrics (exported every 15 s):

| Name | Type | Labels |
|---|---|---|
| `gen_ai.client.operation.duration` | histogram (ms) | `gen_ai.request.model`, `gen_ai.system`, `error.type` |
| `gen_ai.client.token.usage` | counter | same + `gen_ai.token.type` (input/output) |
| `hub.requests.total` | counter | `route`, `client` |
| `hub.upstream.errors.total` | counter | `gen_ai.system`, `error.type` |

## Trace ID contract

Two ways for a client to correlate the call later (for feedback,
debugging, or cross-system tracing):

- **W3C `traceparent`** — pass it on the request and the hub uses it
  natively. Standard OpenTelemetry propagation; works out of the box.
- **`X-Trace-Id`** — any UUID4, hyphenated or not, or a 32-char hex
  string. The hub maps your value deterministically (BLAKE2b → 16
  bytes) onto an OTel trace ID, so two requests with the same
  `X-Trace-Id` land in the same Langfuse trace.

Every response carries `X-Trace-Id: <32 hex>` set to the actual OTel
trace ID. Read it after the call to attach feedback later — see
[`clients-telemetry-contract.md`](../clients/clients-telemetry-contract.md) for a
copy-paste Python example.

## Prompt / completion capture (PII)

By default the hub stores **raw prompt + completion text** as span
attributes — this is a personal-localhost hub, debug value is high.

Flip to BLAKE2b hashes any time you bind beyond loopback or
share-screen something you might not want fully captured:

```bat
set OTEL_HASH_PROMPTS=true
```

(Or set it in `.env`.) Restart the hub. The Langfuse sheet's "Hide personal data"
(Hub › Services › Langfuse) flips to `on` so you can tell at a glance.

## Disabling telemetry entirely

```bat
set OTEL_SDK_DISABLED=true
```

Hub keeps serving traffic; spans + metrics become no-ops; the
Langfuse sheet shows "Telemetry off" but the in-memory leaderboard
(Hub › Activity › By model) still works (it doesn't depend on OTel).

## Feedback / scores

The Hub trace sheet's 👍 / 👎 buttons POST to
`/admin/api/trace/{trace_id}/feedback`. The hub forwards to Langfuse's
`score()` API in a background task (returns 202 in <50 ms).

Same endpoint works for clients — see the client contract doc.

## Claude Code OTel metrics receiver

Everything above is the hub acting as an OTel **exporter** (hub → Langfuse).
This section is the opposite direction: the hub also runs a small OTLP-
metrics **receiver** so Claude Code's own telemetry export — which is the
only channel that sees sub-agent (Task tool) API calls, since Claude Code
never writes those to its JSONL session transcripts — can feed the
admin SPA's Code tab (Filters & sort sheet › **Sub-agents (telemetry)**).

### Enable on the host

Put the variables in `~/.claude/settings.json`'s `env` block — Claude Code
applies that to **every** session it starts, regardless of how the process
was launched:

```json
{
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_METRICS_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://127.0.0.1:8000/v1/metrics"
  }
}
```

> **Why not `setx` user-level env vars?** That was the original setup and
> it silently stopped capturing on 2026-07-11: sessions bridged through
> claude.ai/code (web/desktop remote-control) run under a process tree that
> does **not** inherit the user-level `OTEL_*` vars, so telemetry no-ops for
> exactly the sessions that also write no local JSONL usage — a double blind
> spot. The `settings.json` `env` block closes it because Claude Code itself
> injects those values at session start. (`setx` still works for plain
> terminal sessions; keeping both set is harmless.) Applies to *new*
> sessions — one already running won't pick the change up until restarted.

Deliberately scoped to the metrics signal only — not
`OTEL_LOGS_EXPORTER`/`OTEL_TRACES_EXPORTER`, which pull in prompt/tool-
content-adjacent event capture and need
`CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`. These vars are independent of the
hub's own exporter above (`src/observability.py` hardcodes its Langfuse
endpoint from `LANGFUSE_HOST` rather than reading the standard
`OTEL_EXPORTER_OTLP_*` vars), so there's no interaction between the two
pipelines.

### What's captured — and what isn't

- `POST /v1/metrics` (`src/routes/server_otel_receiver.py`) accepts an OTLP/HTTP
  protobuf `ExportMetricsServiceRequest` — same posture as the hub's other
  `/v1/*` routes: a loopback caller bypasses auth, but `ParentBearerTokenMiddleware`
  (`app_web/middleware.py`) gates every other caller behind the bearer token
  (or an `extra_allowlist` match) per `docs/operations/running.md`'s security section.
- Only `claude_code.token.usage` and `claude_code.cost.usage` are kept
  (`src/usage/claude_code_otel.py`). Both are `Sum` metrics exported with
  **delta** temporality (verified empirically against a real Claude Code
  export) — each received data point already is the incremental delta since
  the last export, so ingestion just adds values directly.
- **Data-minimization:** the raw export also carries identity attributes
  (`user.id`, `user.email`, `user.account_uuid`, `user.account_id`,
  `organization.id`, `session.id`, `terminal.type`). None of these are
  stored or logged — only `model`, `query_source` (`main`/`subagent`/
  `auxiliary`), (for the token metric) `type`, and (when set — see below)
  `project.name` are persisted, to
  `data/telemetry/claude_code_otel_usage.jsonl` (gitignored).
- **Best-effort delivery.** If the hub is down/restarting when Claude Code
  flushes its telemetry batch, that batch is lost — same as any OTLP push
  pipeline. Claude Code doesn't retry a failed export.
- **Per-model, not per-individual-subagent.** Which model ran is visible;
  which *named* sub-agent it was is not — that finer attribution is tracked
  upstream in [upstream Claude Code issue tracker](https://github.com/anthropics/claude-code/issues/22625).
- The Code tab's **Sub-agents (telemetry)** source is intentionally **not**
  summed into the Code tab's JSONL-sourced headline totals — the two sources
  are labelled and shown separately to avoid double-counting main-agent
  activity both would otherwise report.
- Rows are broken out **per day** as well as per model/source, since
  each ingested point carries its own timestamp.

### Attributing a session to a project

Unlike the Code tab — where "project" is just the JSONL session file's own
directory — Claude Code's OTel metrics carry no project/cwd attribute by
default. Verified empirically that setting `OTEL_RESOURCE_ATTRIBUTES` before
launching `claude` **does** flatten a custom attribute onto every data
point's own attributes (not just the resource level), so it round-trips
through this receiver correctly.

**This is automatic, not manual.** `fleet-config` (the repo that owns
`~/.claude`, hooks, skills, and the global `CLAUDE.md` on this machine) wires
a `claude` PowerShell function into `$PROFILE` that derives `project.name`
from the current git repo and sets `OTEL_RESOURCE_ATTRIBUTES` before every
invocation — no per-repo setup needed. See
[`fleet-config`'s `docs/agents/otel-project-attribution.md`](https://github.com/ferraroroberto/fleet-config/blob/main/docs/agents/otel-project-attribution.md)
for the actual mechanism, why it lives there rather than here (it's host/shell
infrastructure with exactly one consumer — this repo's receiver — not a
generic requirement), and how to verify/troubleshoot it.

The hook only fires in an interactive PowerShell session where `$PROFILE`
has loaded (a fresh shell after install). For a one-off invocation outside
that scope — a script, a scheduled task, a shell that doesn't load the
profile — set it by hand instead:

```bat
set OTEL_RESOURCE_ATTRIBUTES=project.name=my-repo-name
claude
```

Sessions that hit neither path show "—" in the panel's Project column.

## Architecture

```
   voice-transcriber       openClaw          curl / SDK
        |                     |                    |
        |  HTTP + traceparent + X-Trace-Id         |
        v                     v                    v
 +------------------------------------------------------+
 |  FastAPI hub (src/server.py)                         |
 |  - TraceIdHeaderMiddleware    (X-Trace-Id <-> OTel)  |
 |  - FastAPIInstrumentor        (root span per req)    |
 |  - GenAI attrs on handlers    (gen_ai.* semconv)     |
 |  +-> src/claude_cli.py        claude_cli.invoke span |
 |  +-> src/gemini_cli.py        gemini_cli.invoke span |
 |  +-> src/openai_upstream.py   httpx auto-span + TTFT |
 |  +-> whisper proxy            whisper.proxy span     |
 +-------------------+----------------------------------+
                     | OTLP/HTTP (localhost:3000/api/public/otel)
                     v
 +------------------------------------------------------+
 |  Langfuse (docker compose, localhost:3000)           |
 |    Postgres + Clickhouse + Redis + MinIO             |
 +------------------------------------------------------+
                     ^
                     | langfuse.score() (background task)
                     |
 +------------------------------------------------------+
 |  POST /admin/api/trace/{id}/feedback                 |
 +------------------------------------------------------+
```

## Files

| Path | Role |
|---|---|
| `assets/deploy/docker/langfuse/docker-compose.yml` | Local Langfuse v3 stack |
| `launchers/start_langfuse.bat` / `.sh` | Idempotent stack-start shortcut |
| `assets/deploy/docker/langfuse/retention/` | One-shot retention services: ClickHouse TTLs, MinIO event expiry |
| `assets/deploy/docker/langfuse/clickhouse/system-log-ttl.xml` | TTL for ClickHouse's own diagnostic logs |
| `src/health/probes/docker_disk.py` | Docker data disk size watch |
| `.env.example` | Schema for OTel + Langfuse env vars |
| `src/observability.py` | OTel bootstrap, GenAI helpers, metric instruments |
| `src/trace_id_middleware.py` | X-Trace-Id contract (in / out) |
| `app_web/routers/ops/telemetry.py` | Health, trace feed, metrics, feedback endpoint |
| `app_web/static/hub/langfuse.js` | SPA Langfuse helpers: health, UI and trace addresses, trace preview, feedback (the Hub's Langfuse and trace sheets) |
| `docs/clients/clients-telemetry-contract.md` | Client-side recipe |
| `src/routes/server_otel_receiver.py` | `POST /v1/metrics` — Claude Code's OTLP metrics receiver |
| `src/usage/claude_code_otel.py` | Parse/persist/rollup for the Claude Code OTel receiver |
| `data/telemetry/claude_code_otel_usage.jsonl` | Persisted usage log (gitignored) backing the Code tab's Sub-agents (OTel) source |

## Limitations / known gaps

- **`/v1/messages` streams Anthropic SSE** — `claude` and local
  `llama-server` (OpenAI-shape) backends emit real incremental SSE, so
  TTFT/TPS land for both. The `gemini` backend still runs the request to
  completion first and replays the result as buffered SSE
  (`iter_buffered_anthropic_sse`), so its TTFT equals its last-token time.
- **Claude `usage` is best-effort** — `claude -p` returns it sometimes;
  when absent we leave `gen_ai.usage.*` unset rather than fake zeros.
- **Gemini `usage` is always zero** — the `agy` CLI does not surface
  token counts at all.
- **Single-host Langfuse** — distinguished by `service.instance.id`
  (hostname-PID). Multiple hubs pointing at one Langfuse works fine.
