"""The LaunchAgent log stays bounded while its writer keeps the file open."""

from __future__ import annotations

from pathlib import Path

from src.health import launchagent_log


def test_the_log_is_trimmed_under_a_writer_that_keeps_appending(tmp_path: Path) -> None:
    log = tmp_path / "launchagent.log"
    with log.open("ab", buffering=0) as held:  # how launchd hands the descriptor to the hub
        for number in range(100):
            held.write(b"line %03d\n" % number)
        assert launchagent_log.trim(log, max_bytes=500, keep_bytes=100)
        held.write(b"after the trim\n")

    lines = log.read_bytes().split(b"\n")
    assert log.stat().st_size <= 500
    assert lines[0].startswith(b"line ") and len(lines[0]) == 8  # starts on a whole line
    assert lines[-3:] == [b"line 099", b"after the trim", b""]
    assert b"\0" not in log.read_bytes()


def test_a_log_within_the_bound_or_absent_is_left_alone(tmp_path: Path) -> None:
    log = tmp_path / "launchagent.log"
    assert not launchagent_log.trim(log)
    log.write_bytes(b"short\n")
    assert not launchagent_log.trim(log)
    assert log.read_bytes() == b"short\n"
