# Machine actions

A machine that stays up for weeks sometimes needs one hung process stopped, or Docker or WSL started afresh. These actions do that remotely, without a reboot. The [health watch](health-watch.md) finds the trouble and stays read-only; nothing here ever runs on its own.

Each hub acts only on the machine it runs on.

## The actions

| `action` | `target` | What it does | Counts toward the daily cap |
| --- | --- | --- | --- |
| `stop-process` | `pid`, `started_at` | Stops one process that `GET /admin/api/machines/flags` lists as stuck, runaway or orphaned. Its children keep running | no |
| `wsl-terminate` | `distro` | Terminates one WSL distribution. Docker's own is refused: use `docker-restart` | yes |
| `wsl-shutdown` | none | `wsl --shutdown`: every distribution, and Docker with them | yes |
| `docker-restart` | none | Stops and starts Docker Desktop through the hub's own Docker control. A clean stop that fails is forced, because a hung engine is what this is for | yes |
| `container-restart` | `container` (name or id) | Restarts one container | yes |
| `docker-prune` | none | Removes stopped containers, dangling images and unused build cache. Never a volume | no |

The Docker and WSL actions work on Windows. Elsewhere they are refused as not available.

## Dry run, then confirm

1. `POST /admin/api/machines/actions/dry-run` with `{"action": …, "target": {…}}` changes nothing. It answers `takes_down` (everything the action ends, each container by name), `notes`, `readings` (for a prune, `frees_up_to_bytes`) and a `confirm`.
2. `POST /admin/api/machines/actions/run` with the same `action` and `target` plus that `confirm` carries it out. A Docker restart can take a few minutes to answer, and it finishes even when the caller hangs up.

A confirm works once, for that action and target, for 2 minutes. Any use spends it, a refused one included, and a hub restart voids it. The plan is built again before acting: when what it takes down has changed, the action is refused and needs a new dry run. One action runs at a time.

`outcome` rests on a reading taken after the action, never on the command's own answer:

| `outcome` | Meaning |
| --- | --- |
| `confirmed` | The re-read shows it: the process is gone, the distribution is stopped, the container has a new start time |
| `not confirmed` | The re-read does not show it, or could not be made |
| `failed` | The action did not happen, and `detail` says why |

A refusal is an HTTP error whose `detail` holds `refused` (its class) and `reason`.

## Protection list

The list is code (`src/health/actions/protection.py`) and has no setting. `stop-process` refuses:

| `refused` | What is protected |
| --- | --- |
| `app-launcher` | App Launcher and App Launcher Lite, with both session hosts |
| `hub` | This hub and hub-lite, their model and audio servers, and whatever listens on a configured model port |
| `agent-session` | Every agent session, its terminal, and everything it started. A leftover whose parents are all gone is recognised by the session variables it inherited |
| `messaging-session` | Messaging channel sessions |
| `remote-access` | Tailscale, cloudflared and SSH |
| `windows` | Operating-system processes, and everything that runs from the Windows folder |
| `docker-wsl` | Docker and WSL processes, which only the actions above may end |
| `fleet-app` | Every other fleet app: shown in the report, closed through the app itself |
| `unknown-owner` | A process whose path, command line, working folder, environment or parents could not be read |
| `not-flagged` | A process that no check flags now |

Any process that shares a process tree with one of the first five classes is refused with it, because the terminal above a session and the console helper beside it take the session down. An orphan has no parent to ask, so it may be stopped only when everything about the process itself was read.

The process is identified by pid and start time. Both are checked again just before the stop, so a pid that passed to another process is refused.

A WSL distribution that holds an agent session, Tailscale, cloudflared or SSH is not terminated. One that does not answer may be, and the dry run says that what runs inside could not be read.

## Who may call

The actions admit a caller on this machine, a device on the owner's tailnet (through `tailscale serve` or on the machine's tailnet address), or the hub token. Two rules of the rest of the admin API do not apply here: an unset token and the address allowlist admit nobody.

A public tunnel reaches the hub over loopback just like `tailscale serve`, so `app_web/action_access.py` tells them apart by the headers each one sets itself:

- `tailscale serve` replaces `X-Forwarded-For` with the calling device's one tailnet address. A Funnel request is public and carries `Tailscale-Funnel-Request`, so it is refused.
- cloudflared always adds `cf-` headers, so a tailnet address forged through it is refused.
- An address outside the tailnet blocks, or more than one address, is refused.
- A request a browser makes for any page but the hub's own is refused, tailnet or not.

A tunnel that forwards raw TCP adds no header at all, and the hub cannot tell its callers from local ones. Never expose the hub port that way.

## Audit log and daily cap

An entry with the action, target, what it takes down and the caller is written to SQLite (`machine_actions.sqlite3` in the runtime-data folder; override with `LLM_HUB_MACHINE_ACTIONS_DB_PATH`) before anything happens. When it cannot be written, the action is refused. The outcome closes the entry afterwards. Entries are kept for a year, and `GET /admin/api/machines/actions` lists the newest 50; one that was never closed reads `not confirmed`.

After 3 Docker or WSL restarts in 24 hours the hub refuses more and sends one alert through the resource watch's transport, at most one per its cooldown. The count comes from the audit log, so a hub restart does not reset it. An attempt that failed counts too.

## Layout

| Module | Role |
| --- | --- |
| `src/health/actions/protection.py` | The protection list (pure) |
| `src/health/actions/process_stop.py` | Reads the machine around one process, and stops it |
| `src/health/actions/docker_wsl_actions.py` | The Docker and WSL plans, actions and re-reads |
| `src/health/actions/runner.py` | The path every action takes: dry run, confirm, audit, action, re-read |
| `src/health/actions/confirms.py`, `audit.py` | Single-use confirms; the audit log and the cap |
| `app_web/action_access.py` | Who may call |
| `app_web/routers/fleet/machine_actions.py` | The three endpoints |
