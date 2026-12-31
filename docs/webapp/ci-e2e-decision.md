# CI and the e2e browser engines

> Fleet-wide decisions this repo follows are in the [architecture decision register](https://github.com/ferraroroberto/project-scaffolding/blob/main/docs/architecture-decisions.md); this document records only the decisions local to this repo.

The local gate runs the e2e suite on **Chromium only**. Full WebKit coverage comes from the Mac Mini nightly, which is this repo's one CI. No hosted workflow runs on a push or a pull request.

| Where | Engine | What runs |
| --- | --- | --- |
| Local gate (`scripts/verify-before-ship.ps1`) | Chromium | the e2e slice the diff routes to |
| Local gate, request-budget stage | WebKit | `tests/e2e/webapp/test_request_budget.py` only |
| Mac nightly (`[ci.nightly]` in `.fleet.toml`) | WebKit, iPhone projection | the whole `tests/e2e` suite, after the unit suite without its `windows_only` tests |

## Why

**Chromium in the gate.** Every change waits on the gate, so it runs one engine, the one that is stable on Windows. WebKit's Windows build hung or raced on selector state often enough that a red run said nothing about the change.

**WebKit on the Mac.** macOS WebKit is far closer to Safari than the Windows build, and a nightly run holds up no merge.

**No hosted Windows workflow.** This follows the [architecture decision register](https://github.com/ferraroroberto/project-scaffolding/blob/main/docs/architecture-decisions.md)'s record [The self-hosted Mac nightly is the fleet's one CI](https://github.com/ferraroroberto/project-scaffolding/issues/661). The local gate tests a change on Windows before it reaches `main`, and the nightly adds the clean-checkout run.

## What this does not cover

- No run proves a **clean Windows checkout**: the nightly's fresh `.venv` is on macOS, and the local gate runs in a checkout that has its own state.
- A `windows_only` test and any Windows-only browser behaviour are proven by the local gate alone.
- A red `main` shows up the following night, not on the pull request.

## Revisit if

A defect reaches `main` that only a clean Windows checkout would have caught.
