"""The per-run temp root helpers: removal survives read-only files, the leak check names strays."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from tests.unit.temp_guard.guard import leftovers, remove_tree


def test_remove_tree_deletes_read_only_files(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "objects").mkdir(parents=True)
    locked = root / "objects" / "pack.idx"
    locked.write_text("x", encoding="utf-8")
    os.chmod(locked, stat.S_IREAD)

    assert remove_tree(root) is True
    assert not root.exists()


def test_remove_tree_of_a_missing_path_is_a_success(tmp_path: Path) -> None:
    assert remove_tree(tmp_path / "never-created") is True


def test_leftovers_names_strays_and_skips_owned_and_tool_caches(tmp_path: Path) -> None:
    for name in (
        "password",
        "pinned-config",
        "pytest-of-someone",
        "node-compile-cache",
        "playwright-pytest-abc123",
        "stray-dir",
    ):
        (tmp_path / name).mkdir()
    (tmp_path / "stray-file.txt").write_text("x", encoding="utf-8")

    assert leftovers(tmp_path, ("password", "pinned-config")) == ["stray-dir", "stray-file.txt"]


def test_leftovers_of_a_clean_root_is_empty(tmp_path: Path) -> None:
    assert leftovers(tmp_path) == []


def test_remove_tree_closes_a_log_file_handler_held_under_it(tmp_path: Path) -> None:
    import logging

    root = tmp_path / "tree"
    root.mkdir()
    handler = logging.FileHandler(root / "auth.log", encoding="utf-8")
    logger = logging.getLogger("temp-guard-test")
    logger.addHandler(handler)
    try:
        assert remove_tree(root) is True
        assert logger.handlers == []
    finally:
        logger.removeHandler(handler)
        handler.close()
