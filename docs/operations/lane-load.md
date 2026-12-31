# Lane load

What each lane, each gate stage inside it, and each scheduled Job uses of this machine: CPU, memory, disk and process count, now and over time. It answers "what is pinning the machine" with a lane and a stage instead of a wall of `python.exe`.

Reach it from the admin app's **Machines** tab, in the **Diagnostics** dialog: **Load by lane now** and **Load by lane over time**.

## How a process gets its lane

`src/diagnostics/ownership.py` is the one ownership lookup, shared with the [process list](health-watch.md#process-list-and-resource-report). It walks a process up its parents to the agent session that started it. The sampler asks it once, when a process is first seen, and keeps the answer: a shell that starts a tool and exits would otherwise leave the tool without an owner.

| Row | What it holds |
| --- | --- |
| Lane with an issue | Every process of an agent session working on that issue, and any process running from that issue's worktree |
| Lane without an issue | An agent session with no known issue, one row per session |
| Job (`job`) | Every process under the root of a Job the launcher is running, an agent session it started included. `job_id` names the Job |
| App | A process outside any lane or Job whose app is known |
| Other programs (`other`) | The whole parent chain was read, nothing fleet is on it, and the program has no name in the attribution rules |
| Unknown owner (`unknown`) | The owner could not be established. It is never folded into a lane |

A session's issue comes from the first of these that answers:

1. the fleet's active-issue marker that names the session's own pid;
2. a gate the session ran in an issue's worktree;
3. the folder the session started in.

A tool that only names another checkout on its command line does not move the lane.

## Jobs

app-launcher owns the scheduled Jobs. Every sample reads its `GET /api/jobs/running`, which lists each running Job's root process by pid and start time, and gives that Job everything under the root. The launcher's own `run-job` process above the root stays app-launcher's.

`jobs` in the answer says how good that reading is:

| `jobs.state` | Meaning |
| --- | --- |
| `ok` | The list was read and is complete |
| `partial` | The launcher has running Jobs whose process it could not confirm; `unconfirmed` counts them |
| `unknown` | The list could not be read, with the `reason`. It is asked again 15 seconds later |
| `off` | `APP_LAUNCHER_BASE_URL` is empty: this machine has no launcher |

While the list is `partial` or `unknown`, a Job that was already listed stays attributed for as long as its root runs, and anything else under a `run-job` process counts as an unknown owner, never as an app.

The launcher is reached at `https://127.0.0.1:8445`. Set `APP_LAUNCHER_BASE_URL` in `.env` when it listens elsewhere, or over plain HTTP because it has no password.

## Gate stages

While a gate runs, fleet-config's gate wrapper keeps a marker file with the gate's pid and, when the gate's runner publishes it, the current `stage`. Every process under that pid counts for the stage as well as for the lane, so the stage rows are a breakdown of the lane and are never added to it. A gate that publishes no stage shows as `stage unknown`.

Both markers are read from the hooks-state folder (`~/.claude/hooks/state`, or `CLAUDE_HOOKS_STATE_DIR`). Without them a lane has no issue and no stages, never wrong ones.

## Reading the numbers

- **CPU is a share of the whole machine.** 100% is every logical core busy: on 16 cores, a lane using 4 fully reads 25%. Each reading carries `cores_used` and `cores`.
- **Peak CPU** over a window is on the CPU figure's hover, and `peak_cpu_percent` in the endpoint.
- **Memory** is private memory, as in the process list.
- **Disk** is the read and write byte count Windows keeps per process. It includes reads served from the file cache and pipe traffic, so it can be higher than what reached the drive.
- **`unseen`** is what the machine used beyond the processes that were read, mostly processes that started and ended between two samples. It is given to no lane.
- **`owners`** splits the whole machine by owner type: `lane`, `job`, `app`, `other`, `unknown`, `unseen` and `idle`. Together they are 100%, within rounding.
- Over a window, CPU is the average **while the lane was running**; `cpu_seconds` is the total and `measured_s` says how much of the window was sampled.

## Endpoints

| Endpoint | Answers |
| --- | --- |
| `GET /admin/api/diagnostics/lanes` | The last sample: `lanes` (each with its `stages`), `others` (Jobs, apps and the rest), `machine`, `unseen`, `owners`, `jobs`, and `sampler`, the sampler's own CPU cost. From memory |
| `GET /admin/api/diagnostics/lanes/totals?hours=24` | Sums, averages and peaks per lane, stage, Job and app over the window |
| `GET /admin/api/diagnostics/lanes/history?key=<key>&hours=24` | One row's timeline, a point per minute. `stage=<name>` narrows it to one stage; `raw=true` gives every sample, for at most 6 hours |

`state` is `ok`, `unknown` with a `reason` (no sample yet, a stale one, no history in the window) or `unsupported`.

## Storage and settings

The history lives in the diagnostics database: every sample for a day, one-minute sums for `lane_history_days`. Samples are written once a minute, so a hub restart loses less than a minute. Two settings in `config/diagnostics_settings.json`, also accepted by `PUT /admin/api/diagnostics/settings`, take effect at the next sample; a setting left out of the request keeps its value.

| Setting | Default | Range |
| --- | --- | --- |
| `lane_interval_s` | 5 | 2 to 30 |
| `lane_history_days` | 30 | 1 to 3650 |

## Cost and limits

The sampler reads the kernel's process table in one call and opens a process only when it is new. On the hub PC (16 cores, about 450 processes, several lanes running) it used **0.4% of one core, 0.03% of the machine**; the first sample after a start takes about 0.8 s because every process is new. The live figure is in `sampler`.

It is read-only: it never stops, signals or restarts anything. It runs on 64-bit Windows only, because the other systems have no one-call process table and reading every process one by one costs too much at this pace.
