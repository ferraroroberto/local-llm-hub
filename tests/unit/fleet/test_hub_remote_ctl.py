"""Both peer dispatchers run `sync` as pull, install, restart.

Each script runs for real under bash with a throwaway ``HOME``: git, launchctl
and sudo are shell functions, the repo venv's python is a stub, and every one
appends to a call log.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.fleet import remote_bootstrap
from src.fleet.ssh_exec import SshResult
from src.no_window import NO_WINDOW

_DEPLOY = Path(__file__).resolve().parents[3] / "assets" / "deploy"
_PLATFORMS = ("mac", "linux")

_STUBS = """\
git() { echo "pull" >> "$CALL_LOG"; }
sudo() { echo "restart" >> "$CALL_LOG"; }
launchctl() { if [ "$1" = bootstrap ]; then echo "restart" >> "$CALL_LOG"; fi; }
sleep() { :; }
"""

_VENV_PYTHON = """\
#!/bin/sh
echo "install $*" >> "$CALL_LOG"
exit "${PIP_EXIT:-0}"
"""


def _bash() -> str:
    if sys.platform != "win32":
        return "bash"
    # Git's bash by path: a bare "bash" on Windows can resolve to the WSL launcher.
    git = shutil.which("git")
    for parent in Path(git or "").parents:
        candidate = parent / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
    pytest.skip("Git Bash not found")


def _sync(platform: str, tmp_path: Path, pip_exit: int) -> tuple[subprocess.CompletedProcess, list[str]]:
    venv_python = tmp_path / "local-llm-hub" / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(_VENV_PYTHON, encoding="utf-8", newline="\n")
    venv_python.chmod(0o755)
    stubs = tmp_path / "stubs.sh"
    stubs.write_text(_STUBS, encoding="utf-8", newline="\n")
    log = tmp_path / "calls.log"
    env = {
        **os.environ,
        "HOME": tmp_path.as_posix(),
        "BASH_ENV": stubs.as_posix(),
        "CALL_LOG": log.as_posix(),
        "PIP_EXIT": str(pip_exit),
        "SSH_ORIGINAL_COMMAND": "sync",
    }
    script = _DEPLOY / platform / "bin" / "hub-remote-ctl.sh"
    result = subprocess.run(
        [_bash(), script.as_posix()],
        env=env, capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW,
    )
    return result, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("platform", _PLATFORMS)
def test_sync_installs_between_the_pull_and_the_restart(platform, tmp_path):
    result, calls = _sync(platform, tmp_path, pip_exit=0)

    assert result.returncode == 0, result.stderr
    assert calls == ["pull", "install -m pip install -q -r requirements.txt", "restart"]


@pytest.mark.parametrize("platform", _PLATFORMS)
def test_a_failed_install_does_not_restart_the_hub(platform, tmp_path):
    result, calls = _sync(platform, tmp_path, pip_exit=1)

    assert result.returncode != 0
    assert "dependency install failed, hub not restarted" in result.stderr
    assert "restart" not in calls


def test_the_ssh_call_waits_long_enough_for_an_install(monkeypatch):
    """A plain remote command's 15s would report a running or failing install as
    a timeout instead of the dispatcher's own message."""
    seen = {}

    def fake_run_ssh(user_at_host, command, **kwargs):
        seen.update(kwargs, command=command)
        return SshResult(returncode=0, stdout="", stderr="")

    owner = SimpleNamespace(ssh_user="hub")
    monkeypatch.setattr(remote_bootstrap, "run_ssh", fake_run_ssh)
    monkeypatch.setattr(remote_bootstrap, "resolve_dialable", lambda host_id: (owner, "peer", None))
    monkeypatch.setenv("LOCAL_LLM_HUB_SSH_KEY", "key")

    assert remote_bootstrap._run_remote_command("peer-hub", "sync") == {"ok": True}
    assert seen["timeout"] >= 120
