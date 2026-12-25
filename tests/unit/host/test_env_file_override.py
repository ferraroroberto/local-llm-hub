"""The ``LOCAL_LLM_HUB_HOST`` override in ``.env`` picks the same row for every entry point.

Only the hub process loads ``.env`` into its environment; the installer, the
tray and ``run_backend`` do not, so the resolver itself has to read the file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src import host_profile, install, model_registry, run_backend


@pytest.fixture
def two_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_config) -> Path:
    """A default row and a second row, no override set anywhere; returns the ``.env`` path."""
    write_config({
        "hub": {"port": 8000},
        "hosts": {
            "alpha": {"platform": "win32", "default": True, "enabled": ["one"]},
            "beta": {"platform": "darwin", "enabled": ["two"]},
        },
        "models": {
            "one": {"display_name": "one", "backend": "openai", "port": 8081},
            "two": {"display_name": "two", "backend": "openai", "port": 8082},
        },
    })
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.delenv("LOCAL_LLM_HUB_HOST", raising=False)
    env_file = tmp_path / ".env"
    monkeypatch.setattr(host_profile, "ENV_PATH", env_file, raising=False)
    return env_file


def test_env_file_alone_picks_the_row_for_every_entry_point(
    two_rows: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_rows.write_text("LOCAL_LLM_HUB_HOST=beta\nUNRELATED_KEY=x\n", encoding="utf-8")
    monkeypatch.delenv("UNRELATED_KEY", raising=False)

    assert host_profile.resolve().id == "beta"
    assert run_backend.resolve_host().id == "beta"
    assert "host=beta" in install._check_host_profile().detail
    # What the tray menu lists.
    assert [m.id for m in model_registry.local_models()] == ["two"]
    # Only the override is read; the rest of the file stays out of the process.
    assert "UNRELATED_KEY" not in host_profile.os.environ


def test_environment_variable_beats_env_file(
    two_rows: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_rows.write_text("LOCAL_LLM_HUB_HOST=beta\n", encoding="utf-8")
    monkeypatch.setenv("LOCAL_LLM_HUB_HOST", "alpha")

    assert host_profile.resolve().id == "alpha"


def test_unknown_row_in_env_file_names_the_file_not_the_value(two_rows: Path) -> None:
    two_rows.write_text("LOCAL_LLM_HUB_HOST=no-such-row\n", encoding="utf-8")

    with pytest.raises(RuntimeError) as caught:
        host_profile.resolve()

    assert ".env" in str(caught.value)
    assert "no-such-row" not in str(caught.value)
