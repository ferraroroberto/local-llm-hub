"""The admin shell's ES-module bundle: preload links, entry script and the chunk route.

``app_web/js_bundle.py`` is vendored and proven in project-scaffolding; these tests pin this app's
wiring of it — the shell is rendered before it is stamped, and the chunk route answers ahead of
the ``/static`` mount.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app_web import server as admin_server
from app_web.js_bundle import JsBundleHost
from app_web.routers._helpers import STATIC_DIR
from src.static_versioning import rewrite_index_html
from src.webapp_config import WebappConfig


def _fake_esbuild(static_dir: Path, out_dir: Path, entry: str) -> None:
    """Writes what esbuild writes for an entry that imports one shared chunk."""
    out_dir.mkdir(parents=True)
    (out_dir / "main.js").write_text('import "./chunk-AAAA.js";\n', encoding="utf-8")
    (out_dir / "chunk-AAAA.js").write_text("export const a = 1;\n", encoding="utf-8")
    out = "../cache/x"
    (out_dir / "meta.json").write_text(json.dumps({"outputs": {
        f"{out}/main.js": {"entryPoint": "main.js", "imports": [
            {"kind": "import-statement", "path": f"{out}/chunk-AAAA.js"}]},
        f"{out}/chunk-AAAA.js": {"imports": []},
    }}), encoding="utf-8")


def _client(tmp_path: Path, *, built: bool) -> TestClient:
    app = admin_server.create_app()
    app.state.webapp_config = WebappConfig(auth_token="")
    host = JsBundleHost(STATIC_DIR, tmp_path / "cache", app.state.asset_fleet_hash,
                        run=_fake_esbuild, url_prefix="/admin/static/")
    if built:
        host.start().join(30)
        assert host.bundle is not None
    app.state.js_bundle = host
    return TestClient(app)


def _links(html: str) -> list[str]:
    return re.findall(r'<link rel="modulepreload" href="([^"]+)">', html)


def _entry_src(html: str) -> str:
    return re.search(r'<script type="module" src="([^"]+)">', html).group(1)


def test_unbundled_shell_preloads_the_source_graph_in_one_round_trip(tmp_path):
    client = _client(tmp_path, built=False)
    html = client.get("/").text
    fleet = client.app.state.asset_fleet_hash
    links = _links(html)
    assert f"/admin/static/main.js?v={fleet}" in links
    assert len(links) > 2, links
    assert all(link.startswith("/admin/static/") and link.endswith(f"?v={fleet}") for link in links), links
    assert _entry_src(html) == f"/admin/static/main.js?v={fleet}"
    assert "@modulepreload" not in html


def test_bundled_shell_preloads_the_chunks_and_runs_the_bundle_entry(tmp_path):
    client = _client(tmp_path, built=True)
    html = client.get("/").text
    fleet = client.app.state.asset_fleet_hash
    assert _links(html) == [
        f"/admin/static/js-bundle/main.js?v={fleet}",
        f"/admin/static/js-bundle/chunk-AAAA.js?v={fleet}",
    ]
    assert _entry_src(html) == f"/admin/static/js-bundle/main.js?v={fleet}"


def test_shell_etag_differs_once_the_bundle_lands(tmp_path):
    client = _client(tmp_path, built=False)
    before = client.get("/").headers["etag"]
    client.app.state.js_bundle.start().join(30)
    assert client.get("/").headers["etag"] != before


def test_chunk_route_serves_a_built_file_immutable_and_404s_the_rest(tmp_path):
    client = _client(tmp_path, built=True)
    hit = client.get("/static/js-bundle/chunk-AAAA.js")
    assert hit.status_code == 200
    assert hit.headers["content-type"].startswith("text/javascript")
    assert hit.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/static/js-bundle/missing.js").status_code == 404


def test_chunk_route_answers_404_while_no_bundle_is_built(tmp_path):
    assert _client(tmp_path, built=False).get("/static/js-bundle/main.js").status_code == 404


def test_rewrite_index_html_stamps_bundle_files_with_the_fleet_hash():
    hashes = {"main.js": "abcd1234"}
    html = '<link rel="modulepreload" href="/admin/static/js-bundle/chunk-AAAA.js">'
    assert rewrite_index_html(html, hashes) == (
        '<link rel="modulepreload" href="/admin/static/js-bundle/chunk-AAAA.js?v=abcd1234">')
