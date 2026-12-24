"""Shared helpers for the vendor-binary install scripts.

``install_llama_cpp.py`` and ``install_whisper_cpp.py`` both download a
GitHub release archive, extract it into a ``vendor/`` directory, and
collapse a single-subdir extraction — near line-for-line duplicates before
this module existed. Consolidated here so a fix to the
release-fetch/download/extract/flatten logic and the Linux CUDA build hint
lands once instead of twice.

Not a package ``__init__`` — a plain sibling module. Each install script
inserts its own directory onto ``sys.path`` before importing this (works
whether the script runs directly as ``python scripts/install_*.py`` or is
imported as ``scripts.install_*`` from ``src/install.py``'s admin "Fix"
dispatch).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.fsio.runtime_files import copy_file, make_dirs, move, open_for_write, save_text  # noqa: E402,F401
from src.safe_outbound import OutboundRefused
from src.safe_outbound import fetch as safe_fetch

log = logging.getLogger(__name__)


class InstallError(RuntimeError):
    pass


def no_window_flags() -> int:
    """CREATE_NO_WINDOW on Windows — this also runs from the windowless hub
    when triggered via the admin SPA's "Fix" button."""
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def detect_cuda_arch() -> str:
    """The host GPU's CUDA compute capability as a bare arch (e.g. ``61`` for a
    GTX 1070's sm_61), from ``nvidia-smi --query-gpu=compute_cap``. Empty string
    if nvidia-smi is absent/unreadable — the caller supplies a default. Used by
    the Linux from-source build hints, where the vendored-release path
    upstream ships for Windows/macOS has no Linux equivalent.
    """
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10, creationflags=no_window_flags(),
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[0].strip().replace(".", "")
    except Exception:  # noqa: BLE001 — best-effort probe
        pass
    return ""


# GitHub's API refuses a request with no User-Agent; http.client sends none of its own.
_USER_AGENT = "local-llm-hub-installer"
# A releases listing is a few hundred KB; the cap only has to stop a runaway answer.
_RELEASE_MAX_BYTES = 16 * 1024 * 1024
# Each ranged request of a download buffers one chunk, so memory stays flat for a multi-hundred-MB archive.
_DOWNLOAD_CHUNK = 8 * 1024 * 1024
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")


def fetch_release(url: str) -> Any:
    """GET a GitHub releases API ``url`` and return the decoded JSON: one
    release object, or a list of them for a listing URL."""
    log.info("querying %s ...", url)
    try:
        resp = safe_fetch(
            url,
            headers={"Accept": "application/vnd.github+json", "User-Agent": _USER_AGENT},
            timeout=30,
            max_body=_RELEASE_MAX_BYTES,
        )
    except OutboundRefused as exc:
        raise InstallError(f"release lookup refused: {exc}") from exc
    if resp.status != 200:
        raise InstallError(f"release lookup answered HTTP {resp.status} for {url}")
    return json.loads(resp.body)


def _ranged_chunks(url: str):
    """Yield ``(chunk, total)`` pieces of ``url`` through the checked fetch, one ranged request each.

    ``total`` is 0 when the server does not say. A server that ignores ``Range`` answers 200 with the
    whole body; that is accepted while it fits in one chunk and refused (``body_too_large``) beyond it.
    """
    start = 0
    while True:
        try:
            resp = safe_fetch(
                url,
                headers={"Range": f"bytes={start}-{start + _DOWNLOAD_CHUNK - 1}", "User-Agent": _USER_AGENT},
                timeout=120,
                max_body=_DOWNLOAD_CHUNK,
            )
        except OutboundRefused as exc:
            raise InstallError(f"download refused: {exc}") from exc
        if resp.status == 200 and start == 0:
            yield resp.body, len(resp.body)
            return
        if resp.status != 206:
            raise InstallError(f"download answered HTTP {resp.status} at byte {start} of {url}")
        match = _CONTENT_RANGE.fullmatch(resp.headers.get("content-range", ""))
        if match is None or int(match.group(1)) != start:
            raise InstallError(f"download answered an unusable Content-Range at byte {start} of {url}")
        total = 0 if match.group(3) == "*" else int(match.group(3))
        yield resp.body, total
        start += len(resp.body)
        if not resp.body or (total and start >= total) or (not total and len(resp.body) < _DOWNLOAD_CHUNK):
            return


def server_binary(vendor_dir: Path, stem: str) -> Path:
    """``<vendor_dir>/<stem>[.exe]`` — the vendored server binary's path."""
    return vendor_dir / (f"{stem}.exe" if sys.platform == "win32" else stem)


def linux_cuda_build_hint(
    *,
    name: str,
    git_url: str,
    binary: str,
    vendor_dir: Path,
    ref: str = "",
    extra_cmake_flags: str = "",
) -> str:
    """A reproducible from-source CUDA build recipe for a Linux satellite.

    Upstream ships no prebuilt Linux CUDA server binary for either project;
    gaming's sm_61 build was compiled by hand. Rather than ship an
    untested automated compile, surface the exact commands with the arch
    defaulted to this host's detected GPU (override via
    ``LOCAL_LLM_HUB_CUDA_ARCH``). ``ref`` pins a git tag to clone;
    ``extra_cmake_flags`` is appended (with a leading space) to the configure
    line. The automated build itself remains a deliberate follow-up.
    """
    arch = os.environ.get("LOCAL_LLM_HUB_CUDA_ARCH") or detect_cuda_arch() or "61"
    # The build tree lives under the user's home, not the shared temp folder
    # another account could pre-create.
    src = f"$HOME/src/{name}"
    branch = f"--branch {ref} " if ref else ""
    return (
        f"no prebuilt {name} asset for Linux — build from source with CUDA.\n"
        f"target GPU arch: sm_{arch} (override via LOCAL_LLM_HUB_CUDA_ARCH). "
        "Reproducible build (run on the satellite; not yet automated — #368):\n"
        f"  git clone {branch}--depth 1 {git_url} {src}\n"
        f"  cmake -S {src} -B {src}/build "
        f"-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES={arch}{extra_cmake_flags}\n"
        f"  cmake --build {src}/build --config Release -j --target {binary}\n"
        f"  cp {src}/build/bin/{binary} {vendor_dir}/"
    )


def download(url: str, dest: Path, *, skip_existing: bool = False) -> None:
    """Fetch ``url`` to ``dest`` via a ``.tmp`` sibling renamed on success, so a
    failed or interrupted transfer never leaves a truncated ``dest`` behind.
    ``skip_existing`` leaves a non-empty ``dest`` alone (idempotent re-installs).
    """
    if skip_existing and dest.exists() and dest.stat().st_size > 0:
        log.info("already present: %s", dest)
        return
    make_dirs(dest.parent)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    log.info("downloading %s", url)
    log.info("       -> %s", dest)
    seen = 0
    try:
        next_report = 0
        with open_for_write(tmp, "wb") as f:
            for chunk, total in _ranged_chunks(url):
                f.write(chunk)
                seen += len(chunk)
                if total and seen >= next_report:
                    pct = 100 * seen / total
                    log.info("  %6.1f / %6.1f MB (%5.1f%%)", seen/1_048_576, total/1_048_576, pct)
                    next_report = seen + total // 20
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    log.info("  done: %.1f MB", seen/1_048_576)


def extract(archive: Path, dest_dir: Path) -> None:
    make_dirs(dest_dir)
    log.info("extracting %s -> %s", archive.name, dest_dir)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as zf:
            # security-exempt: a release file of the pinned project; zipfile drops ../ and drive parts of a member's name
            zf.extractall(dest_dir)
    elif archive.name.endswith(".tar.gz"):
        with tarfile.open(archive, "r:gz") as tf:
            # security-exempt: a release file of the pinned project; the data filter refuses paths and links that lead out
            tf.extractall(dest_dir, filter="data")
    else:
        raise InstallError(f"unknown archive type: {archive}")


def flatten_if_nested(target: Path) -> None:
    """Some releases extract into a single subdir; collapse it into target."""
    entries = [p for p in target.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        for child in inner.iterdir():
            move(child, target / child.name)
        inner.rmdir()


def lift_into(src_dir: Path, dest_dir: Path) -> None:
    """Move every child of ``src_dir`` up into ``dest_dir``, overwriting.

    For archives that extract the server binary into a ``build/bin/`` or
    ``bin/`` subdirectory: the whole directory travels so sibling DLLs and
    dylibs stay next to the binary.
    """
    log.info("flattening %s -> %s", src_dir, dest_dir)
    for child in list(src_dir.iterdir()):
        target = dest_dir / child.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        move(child, target)
