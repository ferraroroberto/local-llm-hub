"""A tray restart stops the tray and the hub, and leaves the backend servers running.

``tray.bat`` is run as it is, with ``USERPROFILE`` pointed at a stand-in helper that records the
``-SpareMatch`` it is handed, so what is checked is what survives cmd's quoting. The live check then
gives that value to the real shared helper against a throwaway tree under a temp ``-VenvDir``, so no
real tray can be selected.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import psutil
import pytest

from src.no_window import NO_WINDOW
from src.process import backend_process as bp

_REPO = Path(__file__).resolve().parents[2]
# host-identity-exempt: the live check runs the installed shared helper that tray.bat calls
_HELPER = Path.home() / ".claude" / "tray" / "tray_lifecycle.ps1"
_POWERSHELL = Path(os.environ.get("SystemRoot", "")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"

pytestmark = [
    pytest.mark.windows_only,
    pytest.mark.skipif(sys.platform != "win32", reason="tray.bat and its helper are Windows-only"),
]

# Declares every parameter tray.bat passes, so an unknown one fails here as it would in the real helper.
_RECORDING_HELPER = """
param(
    [Parameter(Position = 0)] [string] $Action,
    [string] $AppName, [string] $ScriptDir, [string] $VenvDir, [string] $TrayMatch, [string] $Ports,
    [string] $TrayLaunch, [string] $VersionUrl, [string] $SpareMatch, [switch] $Restart
)
[IO.File]::WriteAllText($env:SPARE_CAPTURE, $SpareMatch)
"""


def _spare_match(tmp: Path) -> str:
    """The ``-SpareMatch`` value ``tray.bat --restart`` hands the helper, empty when it passes none."""
    helper = tmp / "profile" / ".claude" / "tray" / "tray_lifecycle.ps1"
    helper.parent.mkdir(parents=True)
    helper.write_text(_RECORDING_HELPER, encoding="utf-8")
    capture = tmp / "spare.txt"
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("USERPROFILE", "PSMODULEPATH")}
    env.update(USERPROFILE=str(helper.parents[2]), SPARE_CAPTURE=str(capture))
    done = subprocess.run(
        ["cmd.exe", "/c", str(_REPO / "tray.bat"), "--restart"],
        env=env, capture_output=True, text=True, errors="replace", timeout=60, check=False,
        creationflags=NO_WINDOW,
    )
    assert done.returncode == 0 and capture.exists(), done.stdout + done.stderr
    return capture.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def spare(tmp_path_factory: pytest.TempPathFactory) -> str:
    pattern = _spare_match(tmp_path_factory.mktemp("tray_bat"))
    assert pattern, "tray.bat --restart declares no -SpareMatch, so a restart stops the whole tray tree"
    return pattern


@pytest.mark.parametrize(
    "argv",
    [
        [str(bp.llama_server_binary()), "-m", "model.gguf", "--port", "1"],
        [str(bp.whisper_server_binary()), "--port", "1"],
        [r"<root>\a folder\vendor\llama.cpp\llama-server.exe", "-m", "model.gguf"],
        [r"<root>\.venv\Scripts\pythonw.exe", "-m", "src.tts_server", "--model-id", "piper"],
        [r"<root>\.venv\Scripts\python.exe", "-m", "src.parakeet_server", "--model-id", "parakeet"],
        [str(bp.comfyui_python()), str(bp.VENDOR_COMFYUI / "main.py"), "--port", "1"],
        [r"<root>\.venv-agentsview\Scripts\agentsview.exe", "serve"],
        [r"C:\Program Files\Docker\Docker\Docker Desktop.exe"],
    ],
)
def test_restart_spares_every_backend_command(spare: str, argv: list[str]) -> None:
    assert re.search(spare, subprocess.list2cmdline(argv), re.IGNORECASE)


@pytest.mark.parametrize(
    "command",
    [
        r"<root>\.venv\Scripts\pythonw.exe -m tray",
        r"<root>\.venv\Scripts\pythonw.exe -m src.server",
        r"<root>\.venv\Scripts\pythonw.exe -m src.run_backend hub",
        r"<root>\.venv\Scripts\python.exe -m scripts.install_llama_cpp",
        r"<root>\.venv\Scripts\python.exe tool.py <root>\vendor\llama.cpp\llama-server.exe",
    ],
)
def test_restart_does_not_spare_the_hub_or_its_helpers(spare: str, command: str) -> None:
    assert not re.search(spare, command, re.IGNORECASE)


# tray -> hub -> {a native model server, a TTS server, an ordinary helper}
_TREE = """
import json, os, subprocess, sys, time
from pathlib import Path

here = Path(__file__).parent
quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
if sys.argv[1] != "hub":
    subprocess.Popen([sys.executable, __file__, "hub"], **quiet)
else:
    nap = [sys._base_executable, "-c", "import time; time.sleep(120)"]
    pids = {
        "server": subprocess.Popen([str(here / "llama-server.exe"), "-n", "120", "127.0.0.1"], **quiet).pid,
        "tts": subprocess.Popen([*nap, "-m", "src.tts_server"], **quiet).pid,
        "helper": subprocess.Popen(nap, **quiet).pid,
        "hub": os.getpid(),
    }
    (here / "pids.tmp").write_text(json.dumps(pids))
    (here / "pids.tmp").replace(here / "pids.json")
time.sleep(120)
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.skipif(not _HELPER.exists(), reason="the shared fleet-config tray helper is not installed")
def test_restart_stops_the_hub_and_keeps_the_backends(tmp_path: Path) -> None:
    pattern = _spare_match(tmp_path)
    marker = f"restart-selection-{uuid.uuid4().hex}"
    script = tmp_path / "tree.py"
    script.write_text(textwrap.dedent(_TREE), encoding="utf-8")
    # A renamed PING.EXE is a long-running native process called llama-server.exe.
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", tmp_path / "llama-server.exe")
    port = _free_port()

    tray = subprocess.Popen(
        [sys.executable, str(script), marker],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
    )
    started: list[psutil.Process] = []
    try:
        pids_file = tmp_path / "pids.json"
        deadline = time.monotonic() + 30
        while not pids_file.exists():
            assert time.monotonic() < deadline, "the throwaway tree did not start"
            time.sleep(0.1)
        pids = json.loads(pids_file.read_text())
        root = psutil.Process(tray.pid)
        started = [root, *root.children(recursive=True)]
        procs = {name: psutil.Process(pid) for name, pid in pids.items()}

        # Nothing serves the version endpoint, so the helper's verification fails after the stop;
        # only which processes it stopped is under test.
        args = [
            str(_POWERSHELL), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(_HELPER), "launch", "-AppName", "restart selection test",
            "-ScriptDir", str(_REPO), "-VenvDir", str(tmp_path), "-TrayMatch", marker,
            "-Ports", str(port), "-TrayLaunch", "-c pass",
            "-VersionUrl", f"http://127.0.0.1:{port}/version", "-VerifyTimeoutSeconds", "1", "-Restart",
        ]
        if pattern:
            args += ["-SpareMatch", pattern]
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        done = subprocess.run(
            args, env=env, capture_output=True, text=True, errors="replace", timeout=120, check=False,
            creationflags=NO_WINDOW,
        )
        assert "Stopping previous" in done.stdout, done.stdout + done.stderr

        _, alive = psutil.wait_procs([procs["hub"], procs["helper"], root], timeout=10)
        assert not alive, f"the restart left the tray tree running: {alive}"
        assert procs["server"].is_running(), "the restart killed the model server\n" + done.stdout
        assert procs["tts"].is_running(), "the restart killed the TTS server\n" + done.stdout
    finally:
        # ``started`` was taken while the tree was whole: the survivors are orphans by now.
        for proc in started or [p for p in psutil.process_iter() if p.pid == tray.pid]:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
