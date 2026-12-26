#!/bin/bash
# Forced-command dispatcher for the local-llm-hub-remote-ctl SSH key (#181).
#
# Installed on the Mac Mini and referenced from ~/.ssh/authorized_keys via a
# `command="~/local-llm-hub/assets/deploy/mac/bin/hub-remote-ctl.sh"` restriction on the
# dedicated automation-only key — that key has no shell access beyond what
# this script explicitly allows. OpenSSH preserves whatever command the
# client tried to run in $SSH_ORIGINAL_COMMAND even though it's never
# executed directly; this script reads that and dispatches on a strict
# two-value allowlist. Anything else is rejected — no general shell is ever
# reachable through this key.
set -euo pipefail

LABEL="com.ferraroroberto.local-llm-hub"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
REPO="$HOME/local-llm-hub"
VENV_PY="$REPO/.venv/bin/python"

# Pull to latest main + install any dependency delta into the repo venv, the
# interpreter the LaunchAgent runs. A failed install exits before the restart,
# so the running hub stays up on the code it has already loaded.
update_repo() {
  cd "$REPO"
  git pull --ff-only
  if ! "$VENV_PY" -m pip install -q -r requirements.txt; then
    echo "hub-remote-ctl: dependency install failed, hub not restarted" >&2
    exit 1
  fi
}

# bootout-then-bootstrap (not `kickstart -k`) so this works whether the job
# is currently loaded (a live, reachable hub — bootout+rebootstrap is a
# clean restart) or fully unloaded (a genuinely dead hub, e.g. after
# /admin/api/hub/stop's own bootout, or the LaunchAgent was never
# registered) — `kickstart` alone only operates on an already-loaded job
# and fails outright on the dead case this endpoint exists to recover from.
#
# launchd needs a beat to fully release the label after bootout — an
# immediate bootstrap right after can transiently fail with "Input/output
# error" (confirmed live). Retry a few times with a short pause instead of
# a single blind sleep.
restart_hub() {
  launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
  local attempt
  for attempt in 1 2 3 4 5; do
    sleep 1
    if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then
      return 0
    fi
  done
  echo "hub-remote-ctl: launchctl bootstrap failed after 5 attempts" >&2
  exit 1
}

# The Machines console's reboot/shutdown (#309) used to ride this key too, but
# as of #311 those run over the hub user's own general SSH (no per-peer key or
# forced-command deploy needed), so this dispatcher is back to the two
# hub-lifecycle verbs — bootstrap/sync — and nothing else.
case "${SSH_ORIGINAL_COMMAND:-}" in
  bootstrap)
    restart_hub
    ;;
  sync)
    update_repo
    restart_hub
    ;;
  *)
    echo "hub-remote-ctl: rejected command: ${SSH_ORIGINAL_COMMAND:-<empty>}" >&2
    exit 1
    ;;
esac
