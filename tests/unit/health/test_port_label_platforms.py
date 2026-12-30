"""Port holder labels from the process names Windows, macOS and Linux report.

Interpreters are recognised by their Windows, macOS and Linux names, versioned
ones included; any other process is never opened.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.health.ports import port_label


def test_a_win32_interpreter_is_labelled_from_backslash_paths(tmp_path):
    root = tmp_path / "fake-repo"
    (root / ".git").mkdir(parents=True)
    proc = SimpleNamespace(cwd=lambda: str(root),
                           cmdline=lambda: [r"C:\py\pythonw.exe", r"C:\sample\fake-repo\tray\tray.py"])

    assert port_label.process_label(7, "pythonw.exe", lambda _pid: proc) == "fake-repo: tray.py"


@pytest.mark.parametrize("platform, name", [
    ("darwin", "Python"), ("darwin", "python3.14"), ("darwin", "node"),
    ("linux", "python3"), ("linux", "python3.13t"), ("linux", "node"),
])
def test_a_posix_interpreter_is_labelled_from_forward_slash_paths(tmp_path, platform, name):
    root = tmp_path / "fake-repo"
    (root / ".git").mkdir(parents=True)
    proc = SimpleNamespace(cwd=lambda: str(root),
                           cmdline=lambda: [f"/usr/local/bin/{name}", "/srv/fake-repo/server.py"])

    assert port_label.process_label(7, name, lambda _pid: proc) == "fake-repo: server.py"


@pytest.mark.parametrize("platform, name", [
    ("darwin", "Python Launcher"), ("linux", "python3-config"), ("linux", "nodemon"),
])
def test_a_name_that_only_resembles_an_interpreter_is_never_opened(platform, name):
    def opened(_pid):
        raise AssertionError(f"a {platform} process must not be opened for {name}")

    assert port_label.process_label(7, name, opened) is None


@pytest.mark.parametrize("platform,name,args,expected", [
    ("win32", "pythonw.exe", ["C:/sample/job.py", "--token=x"], "job.py"),
    ("darwin", "Python", ["-m", "src.server"], "-m src.server"),
    ("linux", "python3.14", ["-c", "secret()"], "-c"),
    ("linux", "llama-server", ["--port", "8088"], None),
])
def test_entry_point_names_what_an_interpreter_runs_and_nothing_else(platform, name, args, expected):
    assert port_label.entry_point(name, args) == expected
