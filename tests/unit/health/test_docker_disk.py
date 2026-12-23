"""Docker data disk watch: the VHDX header read, the judgement and the verdict merge.

The VHDX is a synthetic file holding only the header structures the reader
walks, and ``wsl.exe`` is a fake runner, so no test touches the real disk.
"""

from __future__ import annotations

import copy
import struct
import uuid
from pathlib import Path
from typing import List, Optional

import pytest

from src.health import settings, watch
from src.health.probes import docker_disk

GB = 1 << 30
DF = ("Filesystem 1-blocks Used Available Capacity Mounted on\n"
      f"/dev/sde 1081101176832 140792045568 885316775936 14% {docker_disk.MOUNT}\n")


def _cfg(**over):
    # No cap by default, so the tests below judge against the virtual size unless one names a cap.
    cfg = {**copy.deepcopy(settings.DEFAULTS["docker_disk"]), "cap_gb": None}
    cfg.update(over)
    return cfg


def _vhdx(path: Path, virtual_bytes: int, file_bytes: int = 0) -> Path:
    """A file with a VHDX signature, region table and metadata naming ``virtual_bytes``."""
    meta_offset = 0x100000
    data = bytearray(max(file_bytes, meta_offset + 0x10000))
    data[0:8] = b"vhdxfile"
    table = docker_disk._REGION_TABLE_OFFSET
    data[table:table + 4] = b"regi"
    struct.pack_into("<I", data, table + 8, 1)
    struct.pack_into("<16sQII", data, table + 16, docker_disk._METADATA_REGION.bytes_le, meta_offset, 0x10000, 1)
    data[meta_offset:meta_offset + 8] = b"metadata"
    struct.pack_into("<H", data, meta_offset + 10, 2)
    other = uuid.UUID("CAA16737-FA36-4D43-B3B6-33F0AA44E76B")
    struct.pack_into("<16sII", data, meta_offset + 32, other.bytes_le, 0x1000, 4)
    struct.pack_into("<16sII", data, meta_offset + 64, docker_disk._VIRTUAL_DISK_SIZE.bytes_le, 0x2000, 8)
    struct.pack_into("<Q", data, meta_offset + 0x2000, virtual_bytes)
    path.write_bytes(bytes(data))
    return path


class FakeWsl:
    def __init__(self, running: Optional[str], df: Optional[str]) -> None:
        self.running, self.df, self.calls = running, df, []

    def __call__(self, args: List[str]) -> Optional[str]:
        self.calls.append(args)
        return self.running if args[0] == "-l" else self.df


def _sample(file_gb: Optional[float], virtual_gb: Optional[float], used_gb: Optional[float] = None,
            inside: str = "ok", ts: float = 1_800_000_000.0) -> dict:
    def b(v):
        return None if v is None else int(v * GB)
    return {"ts": ts, "path": "C:/fake/docker_data.vhdx", "file_bytes": b(file_gb),
            "virtual_bytes": b(virtual_gb), "used_bytes": b(used_gb), "inside_state": inside}


def test_reads_virtual_size_from_the_vhdx_metadata(tmp_path: Path) -> None:
    assert docker_disk.read_virtual_size(_vhdx(tmp_path / "d.vhdx", 1 << 40)) == 1 << 40


def test_virtual_size_of_a_file_that_is_not_a_vhdx_is_none(tmp_path: Path) -> None:
    other = tmp_path / "d.vhdx"
    other.write_bytes(b"not a disk" * 100)
    assert docker_disk.read_virtual_size(other) is None
    assert docker_disk.read_virtual_size(tmp_path / "missing.vhdx") is None


def test_parses_wsl_running_list_and_df() -> None:
    assert docker_disk.parse_running("Ubuntu\r\ndocker-desktop\r\n")
    assert not docker_disk.parse_running("Ubuntu\r\n")
    assert docker_disk.parse_df(DF) == (1081101176832, 140792045568)
    assert docker_disk.parse_df("garbage") is None


def test_sample_skips_the_inside_read_when_docker_is_off(tmp_path: Path) -> None:
    fake = FakeWsl(running="Ubuntu\n", df=DF)
    out = docker_disk.take_sample(_vhdx(tmp_path / "d.vhdx", 1 << 40), fake)
    assert out["inside_state"] == "not_running" and out["used_bytes"] is None
    assert out["virtual_bytes"] == 1 << 40
    assert len(fake.calls) == 1  # never wakes the distro just to measure it


def test_sample_reads_the_use_inside_while_docker_runs(tmp_path: Path) -> None:
    out = docker_disk.take_sample(_vhdx(tmp_path / "d.vhdx", 1 << 40), FakeWsl("docker-desktop\n", DF))
    assert out["inside_state"] == "ok" and out["used_bytes"] == 140792045568


def test_failed_inside_read_while_docker_runs_is_unreadable_not_ok(tmp_path: Path) -> None:
    out = docker_disk.take_sample(_vhdx(tmp_path / "d.vhdx", 1 << 40), FakeWsl("docker-desktop\n", None))
    assert out["inside_state"] == "unreadable"
    verdict = docker_disk.judge(out, _cfg())
    assert "WSL read failed" in verdict["reason"]


@pytest.mark.parametrize("file_gb, level", [(500, "ok"), (716.8, "watch"), (766, "watch"), (921.6, "act")])
def test_levels_at_70_and_90_percent_of_the_virtual_size(file_gb: float, level: str) -> None:
    out = docker_disk.judge(_sample(file_gb, 1024, used_gb=131), _cfg())
    assert out["level"] == level
    assert (out["finding"] is None) == (level == "ok")
    if level != "ok":
        assert out["finding"]["fix"] == docker_disk.FIX
    assert out["block"]["cap_source"] == "virtual_size"
    assert out["block"]["reclaimable_gb"] == round(file_gb - 131, 1)


@pytest.mark.parametrize("file_gb, level", [(139, "ok"), (140, "watch"), (179, "watch"), (180, "act")])
def test_shipped_200_gb_cap_warns_at_140_and_acts_at_180(file_gb: float, level: str) -> None:
    cfg = settings.load(settings.DEFAULT_PATH)["docker_disk"]
    assert cfg["cap_gb"] == 200
    out = docker_disk.judge(_sample(file_gb, 1024), cfg)
    assert out["level"] == level and out["block"]["cap_source"] == "config"


def test_configured_cap_overrides_the_virtual_size() -> None:
    out = docker_disk.judge(_sample(300, 1024), _cfg(cap_gb=400))
    assert out["level"] == "watch" and out["block"]["cap_source"] == "config"
    assert out["block"]["percent_of_cap"] == 75.0


def test_unreadable_file_size_is_unknown_never_ok() -> None:
    out = docker_disk.judge(_sample(None, None), _cfg())
    assert out["level"] == "unknown" and out["finding"]["level"] == "unknown"


def test_unreadable_virtual_size_without_a_cap_is_unknown() -> None:
    out = docker_disk.judge(_sample(100, None), _cfg())
    assert out["level"] == "unknown"
    assert "cap_gb" in out["reason"]


def test_stale_reading_turns_unknown_and_merges_into_the_machine_verdict(tmp_path: Path) -> None:
    w = docker_disk.DockerDiskWatch(run=FakeWsl("docker-desktop\n", DF),
                                    vhdx_of=lambda cfg: _vhdx(tmp_path / "d.vhdx", 1 << 40))
    out = w.tick({"docker_disk": _cfg(watch_percent=0)})
    assert out["level"] == "watch"
    now = out["block"]["sampled_at"]
    assert w.health_block(now)["findings"][0]["level"] == "watch"
    stale = w.health_block(now + 86400 * 2 + 1)
    assert stale["findings"][0]["level"] == "unknown"


def test_machine_verdict_carries_the_docker_disk_finding(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    w = docker_disk.DockerDiskWatch(run=FakeWsl("Ubuntu\n", None),
                                    vhdx_of=lambda cfg: _vhdx(tmp_path / "d.vhdx", 1 << 30, file_bytes=0x200000))
    monkeypatch.setattr(docker_disk, "WATCH", w)
    w.tick({"docker_disk": _cfg(cap_gb=0.0025)})  # a 2 MiB file against a 2.56 MiB cap: 78 %
    verdict = watch.HealthWatch().current()
    assert any(f["metric"] == "docker_disk_percent" and f["level"] == "watch" for f in verdict["findings"])
    assert verdict["docker_disk"]["cap_source"] == "config"


def test_disabled_watch_adds_nothing(tmp_path: Path) -> None:
    w = docker_disk.DockerDiskWatch(run=FakeWsl("Ubuntu\n", None),
                                    vhdx_of=lambda cfg: _vhdx(tmp_path / "d.vhdx", 1 << 40))
    w.tick({"docker_disk": _cfg(enabled=False)})
    assert w.health_block() is None
