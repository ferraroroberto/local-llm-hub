"""Port holder labels from the process names Windows, macOS and Linux report.

Only the Windows interpreter names are recognised, so a macOS or Linux holder
carries no label and its process is never opened.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.health import port_label


def test_a_win32_interpreter_is_labelled_from_backslash_paths(tmp_path):
    root = tmp_path / "fake-repo"
    (root / ".git").mkdir(parents=True)
    proc = SimpleNamespace(cwd=lambda: str(root),
                           cmdline=lambda: [r"C:\py\pythonw.exe", r"C:\work\fake-repo\tray\tray.py"])

    assert port_label.process_label(7, "pythonw.exe", lambda _pid: proc) == "fake-repo: tray.py"


@pytest.mark.parametrize("platform, name", [
    ("darwin", "Python"), ("darwin", "python3.14"), ("darwin", "node"),
    ("linux", "python3"), ("linux", "node"),
])
def test_a_posix_interpreter_name_has_no_label(platform, name):
    def opened(_pid):
        raise AssertionError(f"a {platform} process must not be opened for {name}")

    assert port_label.process_label(7, name, opened) is None
