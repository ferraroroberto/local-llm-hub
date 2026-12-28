# Project Instructions

This file is the project memory; agents that look for `AGENTS.md` reach it through that pointer.

## This repository
Local HTTP hub routing Anthropic- and OpenAI-shaped requests to multiple LLM/ASR backends, with a FastAPI + static-JS admin SPA at `/admin`. See `README.md` for setup, run and the doc index; [`docs/layout.md`](docs/layout.md) holds the file tree.

## Internal architecture

[`docs/architecture.mmd`](docs/architecture.mmd) is the repo's **only** component/runtime map (entry points, `src/server.py` routing to the subscription-CLI and llama-server backends, process managers, `app_web/` admin sub-app, observability, config) — hand-authored, untested. Update it in the same PR as any material structural change (backend added/removed, router moved, process manager relocated). [`docs/architecture/project-structure.md`](docs/architecture/project-structure.md) points here and keeps only the per-backend request-lifecycle sequences plus the LLM key-facts briefing (#475). Model **placement** (which host owns which row) is [`config/models.yaml`](config/models.yaml)'s alone — never restate it in a doc.

**Surface map.** A visible admin change updates its entry in [`docs/ux-surfaces.yaml`](docs/ux-surfaces.yaml) in the same PR and uses that id in the e2e `surface(page, "<id>")` call.

**Safe restart (never blanket-kill python):** canonical restart is **`.\.venv\Scripts\python.exe -m src.restart_check restart --port 8000 --version-path /admin/api/version`**, the same from any shell: it runs this checkout's `tray.bat --restart` by absolute path and exits non-zero unless a different process serves `HEAD` (never the bare `tray.bat --restart`, which is found by no shell here, and never Git Bash `cmd.exe /c "tray.bat --restart"`, which exits 0 having restarted nothing; by hand only `.\tray.bat --restart` in PowerShell or `./tray.bat --restart` in Git Bash) — the bat stops the tray subtree except the backend servers (`SPARE_MATCH` in `tray.bat`), reclaims hub port **:8000** by PID scoped to this repo's `.venv`, then starts fresh. It never stops a model, TTS or audio server or reclaims its port (`:8090` whisper is mutex-shared with `voice-transcriber`); the new hub inherits them. Fallback by hand only: find the owner with `Get-NetTCPConnection -LocalPort 8000`, stop that PID, relaunch via `tray.bat`. **Build confirmation:** `GET http://127.0.0.1:8000/health` returning 200 is *liveness* only — its payload (`{"status": "ok"}`) is identical across a restart. For build identity poll `GET http://127.0.0.1:8000/admin/api/version` and check `git_sha` changed — the auth-exempt endpoint `tray.bat`, `src/config_write.py` and `src/fleet/remote_stats.py`'s `peer_health()` already use.

## Model placement and fallback chains

A placement or fallback-chain change (hosts, `startup`, `idle_unload_minutes`) goes through the admin API on the write host (the one named by `hub.config_write_host` in `config/models.yaml`; every other hub answers 403), never through an issue, a branch or a PR:

```
PUT /admin/api/models/{id}/placement
{"hosts": ["<host>", {"id": "<host>", "cpu": true}], "startup": "eager" | "on_demand", "idle_unload_minutes": N}
```

- The endpoint validates first (known hosts, every chain member lists the model in its `enabled:`, eager non-`cpu` members within each host's VRAM ceiling), then edits `config/models.yaml`, commits as the config bot, pushes to the **public** `origin/main` and syncs the peer hubs. A rejected edit changes nothing, and a failed push rolls the file and commit back.
- It needs this checkout on a clean `main` (409 otherwise), and each accepted change restarts a peer hub (git pull plus restart). An edit that matches the current placement is a no-op.
- `config/models.yaml` is the git-synced source of truth for the peers and holds only model and machine names; addresses live in the gitignored `config/machines.local.yaml`. Never propose gitignoring or hand-editing `models.yaml` for placement.
- Say plainly in the summary that a commit was pushed to the public repo.

Detail: [`docs/operations/multi-host.md`](docs/operations/multi-host.md) ("Editable placement").

## Verification gate

`scripts/verify-before-ship.ps1` runs byte-compile, **static ratchet**, **docs ratchet**, **comment ratchet**, **structure ratchet**, **instruction ratchet**, **doc-refs ratchet**, **dead-code ratchet**, **conventions ratchet**, **runtime write ratchet**, **usage track ratchet**, **ux surface ratchet**, **design lint ratchet**, **request budget ratchet**, **windows only ratchet**, **probe fake ratchet**, **install standard ratchet**, **port host ratchet**, **clean tree ratchet**, **glossary ratchet**, **personal data ratchet**, **security ratchet**, the repo-specific `mmd history check` and `readme model placement check`, unit tests (`pytest -q --ignore=tests/e2e`, bracketed by the runtime write probe's snapshot and probe), **test value ratchet**, then e2e (`pytest tests/e2e -q --browser chromium`: Chromium only by decision, `docs/webapp/ci-e2e-decision.md`; one isolated hub per session), routed by the diff: `scripts/e2e_route.py` runs the vendored `scripts/classify_e2e.py` against `.fleet.toml [e2e]` and the gate runs nothing (docs/backend-only, with the router's reason printed), the static target, one surface's slice, or the full suite. Anything the router cannot read (non-zero exit, timeout, no or unknown `E2E_TIER`, a run tier with no target), an unclassified path or an empty diff runs the full suite and says why; it never runs less. After the routed e2e step, unless the tier is the static target, the **request budget on webkit** stage (`scripts/tools/webkit_budget_check.py`, vendored) reruns `tests/e2e/webapp/test_request_budget.py` on WebKit, the Mac nightly's engine: exit 0 passes, 4 (WebKit not installed) and 5 (no budget test) print `[NOT RUN]`, anything else fails the gate.

**Ratchets** (vendored scripts, config `.fleet.toml [<name>_ratchet]`; static and docs run only through `python -m scripts.gates.static_ratchet_gate` / `python -m scripts.gates.docs_ratchet_gate`, the others directly). The rule, its exit codes and how to fix a hit are in `docs/<name>-ratchet.md`.

- `[test_value_ratchet]`: `docs/ratchets/testing/test-value-ratchet.md`. The **test value ratchet** runs after the unit tests, on `new-test-value` alone; a new test module commits its baseline entry (`--update-baseline --allow-additions`).
- `[static_ratchet]`: `docs/ratchets/code/static-ratchet.md`. Node is a prerequisite; `vendor/`, `data/`, `models/` and `_vendored/` are excluded.
- `[comment_ratchet]`: `docs/ratchets/code/comment-ratchet.md`.
- `[docs_ratchet]`: `docs/ratchets/writing/docs-ratchet.md`. Generated `docs/frontier/runs/` reports are excluded.
- `[structure_ratchet]`: `docs/ratchets/code/structure-ratchet.md`. Shape `service` plus `extra_roots`; the flat `src/` sits just under its 40-module limit, so a new module goes in a subpackage (`docs/layout.md`).
- `[instruction_ratchet]`: `docs/ratchets/writing/instruction-ratchet.md`.
- `[doc_refs_ratchet]`: `docs/ratchets/writing/doc-refs-ratchet.md`. Another service's port or another repo's path named on purpose goes in `allow_refs`.
- `[dead_code_ratchet]`: `docs/ratchets/code/dead-code-ratchet.md`.
- `[conventions_ratchet]`: `docs/ratchets/code/conventions-ratchet.md`. Local readings: command-line entry points are exempt from `logging-not-print`; `must-use` keeps `os.replace` in `src/atomic_write.py` and `sqlite3.connect` in `src/fsio/runtime_files.py`; `secret-compare` and `git-wrapper` are off because the hub has no shared helper for either.
- `[runtime_write_ratchet]`: `docs/ratchets/safety/runtime-write-ratchet.md`.
- `[usage_track_ratchet]`: `docs/ratchets/web/usage-track-ratchet.md`.
- `[ux_surface_ratchet]`: `docs/ratchets/web/ux-surface-ratchet.md`. Vendored components stamp their own ids (`app.update-banner`, `shared.login`); each vendored row menu `attach` call site stamps the id on what it returns.
- `[design_lint_ratchet]`: `docs/ratchets/web/design-lint-ratchet.md`.
- `[request_budget_ratchet]`: `docs/ratchets/web/request-budget-ratchet.md`. Local: blocking work goes to a named pool in `src/concurrency/pools.py` through `run_on`, never `asyncio.to_thread`; the admin sub-app mounts the `request_timing` middleware.
- `[windows_only_ratchet]`: `docs/ratchets/testing/windows-only-ratchet.md`.
- `[probe_fake_ratchet]`: `docs/ratchets/testing/probe-fake-ratchet.md`. Report a `MAC_NIGHTLY: unverified` line as it is, never as part of the pass.
- `[install_standard_ratchet]`: `docs/ratchets/machine/install-standard-ratchet.md`.
- `[port_host_ratchet]`: `docs/ratchets/machine/port-host-ratchet.md`.
- `[clean_tree_ratchet]`: `docs/ratchets/machine/clean-tree-ratchet.md`. The smoke is the e2e suite's isolated hub, never the live one.
- `[personal_data_ratchet]`: `docs/ratchets/safety/personal-data-ratchet.md`.
- `[glossary_ratchet]`: `docs/ratchets/writing/glossary-ratchet.md`.
- `[security_ratchet]`: `docs/ratchets/safety/security-ratchet.md`. semgrep, pip-audit and gitleaks are isolated tools on `PATH`.

Two checks are owned by this repo:
- **mmd history check:** `scripts/gates/mmd_history_check.py`, zero tolerance, no baseline: no `docs/**/*.mmd` diagram carries an issue reference, the docs ratchet only reading `.md`.
- **readme model placement check:** `scripts/gates/readme_model_placement_check.py`, zero tolerance, no baseline: `README.md`'s Setup section never restates two or more per-model `(~N GB)` sizes in one paragraph — that placement/rotation list lives only in `config/models.yaml`.

**Measured runtime** (Windows, quiet box, 2026-10-15): about 6 min 30 s (390 s) end to end: unit tests about 302 s, e2e about 79 s. Test counts are deliberately not recorded here (they go stale every PR): `pytest --collect-only -q --ignore=tests/e2e | tail -1` prints the unit count, `pytest tests/e2e --collect-only -q --browser chromium | tail -1` the e2e node count. Whenever the e2e step runs it writes `data/e2e-junit.xml` (git-ignored, `[e2e] junit_xml` in `.fleet.toml`), which `/e2e-audit` reads for per-test seconds; a skipped step leaves the previous file untouched. The e2e figure above is the full suite; re-measure and update these numbers when the suite changes.

**Design inventory.** Each e2e surface is tagged with the vendored `surface(page, "<tab>.<surface>")` hook (`tests/e2e/_surface.py`, inert unless `DESIGN_SURFACE_CAPTURE` is set) at the first test that opens it, after that test's assertions, directly in the test body (the hook deselects any test whose own source never calls it). A new surface takes one such call; `/design-review measure local-llm-hub --e2e` walks them on a disposable hub and reports any overlay still not walked.

## CI expectations

- No hosted workflow, so a PR has no check to wait for. The one CI is the Mac Mini nightly (`project-scaffolding`'s `nightly-mac` workflow, configured by `[ci.nightly]` in `.fleet.toml`): the unit suite without the `windows_only` tests, then the whole e2e suite on WebKit with the iPhone projection, from a clean checkout and a fresh `.venv`.
- **Advisory, never a merge gate:** the local gate is the per-change contract. The nightly checks `main` once it has moved since its last green night, and every Sunday; the hub files a `ci-red-main` issue for a red night. It runs no `windows_only` test and no Windows engine, so only the local gate proves those. It has no iOS Simulator smoke: `[ci.nightly]` declares no `views`.

## UX surface
*The design-conformance gate the `/issue-{start,finish,yolo}` skills read (convention: `project-scaffolding#83`). Live, parseable block — the admin PWA is the FastAPI + static app under `app_web/static/`, mounted at `/admin`.*

- design spec applies: yes        # `no` would make the gate a permanent no-op; this repo serves a real admin PWA
- paths:
  - app_web/static/**/*.css
  - app_web/static/**/*.{js,html}
- key views:                      # single tabbed SPA served at `/admin/`
  - /admin/    (Hub · Models · Playground · Code · Machines tabs, plus the Settings dialog)

## Naming

Before naming anything, read the fleet glossary (`docs/fleet-glossary.md`) and this repo's `GLOSSARY.md`. The glossary ratchet (`fleet_ratchets.glossary_ratchet`) in the gate fails a new use of a word either lists under _Avoid_.
