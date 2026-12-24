"""Guards for small behaviours that must have exactly one implementation.

The static ratchet only sees copy-paste blocks; these parallel implementations
drift silently (a missing timeout, different thresholds), so each is pinned here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_install_scripts_download_through_lib_only():
    # urlretrieve has no timeout: a stalled fetch would hang an install forever.
    offenders = [
        p.name for p in (ROOT / "scripts").glob("*.py") if "urlretrieve" in p.read_text("utf-8")
    ]
    assert offenders == []


def test_duration_formatter_defined_only_in_api_js():
    pattern = re.compile(r"function\s+fmt\w*(?:Duration|Uptime|Age)\w*\s*\(")
    offenders = [
        p.name for p in (ROOT / "app_web" / "static").rglob("*.js")
        if p.name != "api.js" and pattern.search(p.read_text("utf-8"))
    ]
    assert offenders == []


def test_parse_tokens_matches_streaming_framing():
    from src.tts_engines import OrpheusEngine
    from src.tts_engines.orpheus import _SNAC_CODEBOOK

    text = "<custom_token_4>" + "".join(
        f"<custom_token_{code + 10 + (pos % 7) * _SNAC_CODEBOOK}>"
        for pos, code in enumerate([5, 6, 7, 8, 9, 10, 11, 12])
    )
    assert OrpheusEngine._parse_tokens(text) == list(OrpheusEngine._iter_token_ids([text]))
    assert OrpheusEngine._parse_tokens(text) == [5, 6, 7, 8, 9, 10, 11, 12]


class _FakeServer:
    """Stands in for ``safe_outbound.fetch``: serves ``body`` in ranged slices, or fails after ``fail_after`` bytes."""

    def __init__(self, body: bytes, fail_after: int | None = None):
        self._body = body
        self._fail_after = fail_after
        self.calls: list[tuple[str, str]] = []

    def __call__(self, url, *, headers=None, timeout=10.0, max_body=0, **_kw):
        from src.safe_outbound import Response

        wanted = (headers or {}).get("Range", "")
        self.calls.append((url, wanted))
        first, last = (int(n) for n in wanted.removeprefix("bytes=").split("-"))
        if self._fail_after is not None and first >= self._fail_after:
            raise OSError("connection reset")
        piece = self._body[first:last + 1]
        assert len(piece) <= max_body
        total = len(self._body)
        return Response(
            206, {"content-range": f"bytes {first}-{first + len(piece) - 1}/{total}"}, piece, url,
        )


def test_download_skips_existing_and_replaces_atomically(tmp_path, monkeypatch):
    from scripts import _lib

    dest = tmp_path / "sub" / "f.bin"
    server = _FakeServer(b"payload")
    monkeypatch.setattr(_lib, "safe_fetch", server)

    _lib.download("http://x/f", dest, skip_existing=True)
    assert dest.read_bytes() == b"payload"
    assert [url for url, _ in server.calls] == ["http://x/f"]
    assert not dest.with_suffix(".bin.tmp").exists()

    _lib.download("http://x/f", dest, skip_existing=True)
    assert len(server.calls) == 1


def test_download_reassembles_several_ranged_chunks(tmp_path, monkeypatch):
    from scripts import _lib

    body = bytes(range(256)) * 10
    server = _FakeServer(body)
    monkeypatch.setattr(_lib, "safe_fetch", server)
    monkeypatch.setattr(_lib, "_DOWNLOAD_CHUNK", 1000)
    dest = tmp_path / "f.bin"

    _lib.download("http://x/f", dest)

    assert dest.read_bytes() == body
    assert [rng for _, rng in server.calls] == ["bytes=0-999", "bytes=1000-1999", "bytes=2000-2999"]


def test_download_accepts_a_server_that_ignores_range(tmp_path, monkeypatch):
    from scripts import _lib
    from src.safe_outbound import Response

    monkeypatch.setattr(_lib, "safe_fetch", lambda url, **_kw: Response(200, {}, b"whole", url))
    dest = tmp_path / "f.bin"

    _lib.download("http://x/f", dest)

    assert dest.read_bytes() == b"whole"


def test_download_refusal_is_an_install_error_and_leaves_no_file(tmp_path, monkeypatch):
    from scripts import _lib
    from src.safe_outbound import OutboundRefused

    def _refuse(url, **_kw):
        raise OutboundRefused("private_address", "10.0.0.5")

    monkeypatch.setattr(_lib, "safe_fetch", _refuse)
    dest = tmp_path / "f.bin"

    with pytest.raises(_lib.InstallError, match="private_address"):
        _lib.download("http://internal/f", dest)
    assert not dest.exists()


def test_download_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    from scripts import _lib

    dest = tmp_path / "f.bin"
    monkeypatch.setattr(_lib, "safe_fetch", _FakeServer(b"x" * 3000, fail_after=1000))
    monkeypatch.setattr(_lib, "_DOWNLOAD_CHUNK", 1000)

    with pytest.raises(OSError):
        _lib.download("http://x/f", dest)
    assert not dest.exists()
    assert not dest.with_suffix(".bin.tmp").exists()


def test_fetch_release_sends_a_user_agent_and_decodes_json(monkeypatch):
    from scripts import _lib
    from src.safe_outbound import Response

    seen: dict = {}

    def _fake(url, *, headers=None, **_kw):
        seen["headers"] = headers
        return Response(200, {}, b'{"tag_name": "b1"}', url)

    monkeypatch.setattr(_lib, "safe_fetch", _fake)

    assert _lib.fetch_release("https://api.github.com/x") == {"tag_name": "b1"}
    assert seen["headers"]["User-Agent"]


def test_fetch_release_reports_a_non_200_as_an_install_error(monkeypatch):
    from scripts import _lib
    from src.safe_outbound import Response

    monkeypatch.setattr(_lib, "safe_fetch", lambda url, **_kw: Response(403, {}, b"", url))

    with pytest.raises(_lib.InstallError, match="HTTP 403"):
        _lib.fetch_release("https://api.github.com/x")


class _FakeResp:
    def __init__(self, status: int, json_body=None, text: str = ""):
        self.status_code = status
        self.is_success = status < 400
        self.text = text
        self._json = json_body

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


@pytest.mark.parametrize(
    ("resp", "expected"),
    [
        (_FakeResp(500, {"error": {"message": "envelope"}, "detail": "d"}), "envelope"),
        (_FakeResp(400, {"detail": "plain detail"}), "plain detail"),
        (_FakeResp(502, {"detail": ""}, text='{"detail": ""}'), '{"detail": ""}'),
        (_FakeResp(503, text="raw text"), "raw text"),
        (_FakeResp(504), "HTTP 504"),
        (_FakeResp(400, ["not", "a", "dict"], text="list body"), "list body"),
    ],
)
def test_upstream_detail(resp, expected):
    from app_web.upstream_detail import upstream_detail

    assert upstream_detail(resp) == expected
