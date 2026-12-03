"""A web app's ES modules as a few responses, and every one of them asked for at once.

A browser finds a module's imports only once the module has arrived, so a
graph six imports deep costs six round trips before its last file is even
requested; on a phone link that depth, not the bytes, sets when the page
draws. This module removes both costs, written once so no app re-derives it:

* **Bundle.** At server start the entry's graph is bundled with a pinned
  esbuild (``npx esbuild@<pinned>``) into one entry plus shared chunks; every
  module some code loads with ``import()`` stays its own chunk. Contributors
  run no build step. A build is cached on disk under its key (the app's fleet
  hash plus the recipe), so a restart with no asset change reads the cache.
  When Node or esbuild is missing, or the build fails, the page loads the
  separate modules: a failed build costs speed, never function.
* **Preload.** A marker line in the shell (``index.html``)::

      <!-- @modulepreload main.js -->
      <!-- @modulepreload views/board.js -main.js -->

  becomes one ``<link rel="modulepreload">`` per file in the entry's static
  import closure, minus the closure of each ``-``-prefixed entry. With the
  bundle loaded the links name the bundle's chunks, read from esbuild's
  metafile; without it they name the source modules, so even the unbundled
  page asks for its whole graph in one round trip.

Every served bundle file carries ``?v=<fleet hash>`` on its chunk imports: a
module loaded under two URLs is two module instances. Stamp the shell after
``render_shell`` with the app's own ``stamp_html`` so the preload links and
the entry script carry the same ``?v=`` the imports do.

Vendor-verbatim, stdlib only. Wiring in a FastAPI app (docs/webapp-pwa-conventions.md)::

    JS_BUNDLE = JsBundleHost(STATIC_DIR, runtime_root / "js-bundle", fleet_hash)
    JS_BUNDLE.start()                      # background thread; never blocks start-up

    @app.get(f"/static/{BUNDLE_DIR}/{{name}}")
    def js_bundle_file(name: str) -> Response:
        hit = JS_BUNDLE.file(name)
        if hit is None:
            return Response(status_code=404)
        return Response(hit[0], media_type=hit[1], headers={"Cache-Control": IMMUTABLE})

    shell = stamp_html(JS_BUNDLE.render_shell(read_index()))
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import NamedTuple

_log = logging.getLogger(__name__)

# Kept local rather than importing an app's own helper, so the file vendors byte-identical.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

ENTRY = "main.js"
BUNDLE_DIR = "js-bundle"
# Pinned exactly: the bundle's shape is part of the build, so an upgrade is a reviewed change.
ESBUILD_VERSION = "0.24.0"
ESBUILD_FLAGS: tuple[str, ...] = (
    "--bundle",
    "--splitting",
    "--format=esm",
    "--sourcemap",
    "--minify-whitespace",
    "--minify-syntax",
    "--log-level=error",
)
# First use downloads esbuild into the npm cache; a cached run takes about 2 s.
BUILD_TIMEOUT_S = 120

_METAFILE = "meta.json"
_COMPLETE_MARKER = ".complete"
_MEDIA_TYPES = {".js": "text/javascript", ".map": "application/json"}

# The whole line is the marker, so a marker inside a script or attribute is never expanded.
_MARKER_RE = re.compile(r"^([ \t]*)<!-- @modulepreload ([^>]+?) -->[ \t]*$", re.MULTILINE)
# A relative `... from './x.js'` (import or re-export) or a bare `import './x.js'`; `import('./x.js')`,
# a lazy load, never matches. A commented-out import still matches: its only cost is one extra
# preload of a file that exists, which is cheaper than a JS tokenizer here.
_STATIC_IMPORT_RE = re.compile(
    r"""(?:\bfrom|(?:^|[;}])[ \t]*import)\s*['"](\.\.?/[^'"?]+\.js)(?:\?v=[^'"]*)?['"]""",
    re.MULTILINE,
)

Runner = Callable[[Path, Path, str], None]
Closure = Callable[[str], list[str]]


class BundleError(RuntimeError):
    """The bundler could not produce a bundle (no Node, a failed or timed-out build)."""


class JsBundle(NamedTuple):
    """A built bundle: its served files and the chunk graph its metafile records."""

    # Served file name -> (body, media type).
    files: dict[str, tuple[bytes, str]]
    # Static-dir-relative source entry -> the output file it became.
    entries: dict[str, str]
    # Output file -> the output files it imports statically.
    imports: dict[str, list[str]]

    def closure(self, module: str) -> list[str]:
        """The output files a browser fetches before ``module`` can run, entry first.

        Empty when ``module`` is not an entry of the bundle (neither the entry
        nor a module some code loads with ``import()``).
        """
        start = self.entries.get(posixpath.normpath(module))
        order: list[str] = []
        queue = [start] if start else []
        while queue:
            name = queue.pop(0)
            if name in order:
                continue
            order.append(name)
            queue += self.imports.get(name, [])
        return order


# --- modulepreload -----------------------------------------------------------


def static_import_closure(static_dir: Path, entry: str) -> list[str]:
    """``entry`` and every module it reaches through static imports, static-dir
    relative, in the order a browser discovers them (breadth first).

    A module missing on disk is left out rather than failing the page: the
    browser's own import then reports it.
    """
    seen: set[str] = set()
    order: list[str] = []
    queue = [posixpath.normpath(entry)]
    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        try:
            body = (static_dir / rel).read_text(encoding="utf-8")
        except OSError:
            continue
        order.append(rel)
        base = posixpath.dirname(rel)
        for spec in _STATIC_IMPORT_RE.findall(body):
            queue.append(posixpath.normpath(posixpath.join(base, spec)))
    return order


def expand_preloads(shell: str, static_dir: Path, closure: Closure | None = None,
                    url_prefix: str = "/static/") -> str:
    """``shell`` with every modulepreload marker replaced by its links.

    ``closure`` maps an entry to the static-dir-relative files it loads; the
    default follows the source modules' static imports. The links are
    unstamped: the app's ``stamp_html`` adds the ``?v=`` its imports carry.
    """
    resolve = closure or partial(static_import_closure, static_dir)

    def _sub(match: re.Match[str]) -> str:
        indent, spec = match.group(1), match.group(2).split()
        exclude: set[str] = set()
        for name in spec:
            if name.startswith("-"):
                exclude.update(resolve(name[1:]))
        modules: list[str] = []
        for name in spec:
            if not name.startswith("-"):
                modules += [m for m in resolve(name) if m not in exclude and m not in modules]
        return "\n".join(f'{indent}<link rel="modulepreload" href="{url_prefix}{m}">' for m in modules)

    return _MARKER_RE.sub(_sub, shell)


def bundle_closure(bundle: JsBundle) -> Closure:
    """The preload closure over ``bundle``'s chunks, as static-dir-relative paths."""
    return lambda module: [f"{BUNDLE_DIR}/{name}" for name in bundle.closure(module)]


def link_js_bundle(shell: str, entry: str = ENTRY, url_prefix: str = "/static/") -> str:
    """``shell`` with its ``entry`` module script pointed at the bundle's entry."""
    entry_re = re.compile(
        r"""(<script type="module" src=")""" + re.escape(url_prefix + entry) + r"""(?:\?v=[^"]*)?(")""")
    out_entry = posixpath.basename(entry)
    return entry_re.sub(lambda m: f"{m.group(1)}{url_prefix}{BUNDLE_DIR}/{out_entry}{m.group(2)}", shell)


# --- bundle build ------------------------------------------------------------


def bundle_key(fleet_hash: str, entry: str = ENTRY) -> str:
    """The cache key of a build: the sources' fleet hash plus how they are bundled."""
    recipe = "\n".join([fleet_hash, entry, ESBUILD_VERSION, *ESBUILD_FLAGS])
    return hashlib.sha256(recipe.encode("utf-8")).hexdigest()[:16]


def run_esbuild(static_dir: Path, out_dir: Path, entry: str) -> None:
    """Bundle ``static_dir/entry`` into ``out_dir`` with the pinned esbuild."""
    npx = shutil.which("npx")
    if npx is None:
        raise BundleError("npx not found on PATH (Node.js is not installed)")
    cmd = [npx, "--yes", "--prefer-offline", f"esbuild@{ESBUILD_VERSION}", entry,
           *ESBUILD_FLAGS, f"--outdir={out_dir}", f"--metafile={out_dir / _METAFILE}"]
    try:
        # DEVNULL stdin: an inherited open-but-empty pipe leaves npx waiting until the timeout.
        done = subprocess.run(cmd, cwd=static_dir, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=BUILD_TIMEOUT_S,
                              creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise BundleError(f"esbuild did not finish within {BUILD_TIMEOUT_S} s") from exc
    except OSError as exc:
        raise BundleError(f"could not run npx: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()[-2000:]
        raise BundleError(f"esbuild exited {done.returncode}: {detail}")


def _build_into_cache(static_dir: Path, cache_root: Path, key: str, entry: str, run: Runner) -> Path:
    """The cache folder holding the build for ``key``, building it first when absent."""
    dest = cache_root / key
    if (dest / _COMPLETE_MARKER).is_file():
        return dest
    # runtime-write-exempt: cache_root is the caller's runtime-data folder, never a code folder
    os.makedirs(cache_root, exist_ok=True)
    tmp = cache_root / f"{key}.tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        run(static_dir, tmp, entry)
        for required in (posixpath.basename(entry), _METAFILE):
            if not (tmp / required).is_file():
                raise BundleError(f"esbuild wrote no {required}")
        # runtime-write-exempt: inside the caller's runtime-data cache folder
        (tmp / _COMPLETE_MARKER).write_text(key, encoding="utf-8")
        if not (dest / _COMPLETE_MARKER).is_file():
            shutil.rmtree(dest, ignore_errors=True)
            try:
                os.replace(tmp, dest)
            except OSError:
                # Another process starting from the same sources finished first.
                if not (dest / _COMPLETE_MARKER).is_file():
                    raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for stale in cache_root.iterdir():
        if stale.name != key and ".tmp-" not in stale.name:
            shutil.rmtree(stale, ignore_errors=True)
    return dest


def _stamp_chunks(body: str, names: list[str], fleet_hash: str) -> str:
    """Every ``"./<output>.js"`` specifier in ``body`` with ``?v=<fleet hash>``, bare imports included."""
    for name in names:
        body = body.replace(f'"./{name}"', f'"./{name}?v={fleet_hash}"')
    return body


def _map_sources_to_static(body: str, out_dir: Path, static_dir: Path, url_prefix: str) -> str:
    """A source map whose ``sources`` name the served static paths, not the cache folder's."""
    doc = json.loads(body)
    sources = []
    for src in doc.get("sources", []):
        try:
            rel = (out_dir / src).resolve().relative_to(static_dir.resolve()).as_posix()
            sources.append(f"{url_prefix}{rel}")
        except ValueError:
            sources.append(src)
    doc["sources"] = sources
    return json.dumps(doc)


def _chunk_graph(meta_text: str) -> tuple[dict[str, str], dict[str, list[str]]]:
    """``(entries, imports)`` from esbuild's metafile, keyed by output file name.

    The metafile names outputs relative to esbuild's working folder; a bundle
    is one flat folder, so the base name is the output's served name.
    """
    outputs = json.loads(meta_text).get("outputs", {})
    entries: dict[str, str] = {}
    imports: dict[str, list[str]] = {}
    for path, out in outputs.items():
        name = posixpath.basename(path)
        if not name.endswith(".js"):
            continue
        if out.get("entryPoint"):
            entries[posixpath.normpath(out["entryPoint"])] = name
        imports[name] = [posixpath.basename(dep["path"]) for dep in out.get("imports", [])
                         if dep.get("kind") == "import-statement" and not dep.get("external")]
    return entries, imports


def build_js_bundle(static_dir: Path, cache_root: Path, fleet_hash: str, entry: str = ENTRY,
                    run: Runner = run_esbuild, url_prefix: str = "/static/") -> JsBundle | None:
    """The bundle of ``static_dir/entry``, or ``None`` when there is nothing to bundle.

    ``None`` when there is no entry file or no fleet hash. Raises
    ``BundleError``, ``OSError`` or ``ValueError`` when the build fails; the
    caller serves the separate modules then.
    """
    if not fleet_hash or not (static_dir / entry).is_file():
        return None
    out_dir = _build_into_cache(static_dir, cache_root, bundle_key(fleet_hash, entry), entry, run)
    entries, imports = _chunk_graph((out_dir / _METAFILE).read_text(encoding="utf-8"))
    files = sorted(p for p in out_dir.iterdir() if p.is_file() and p.suffix in _MEDIA_TYPES)
    js_names = [p.name for p in files if p.suffix == ".js"]
    served: dict[str, tuple[bytes, str]] = {}
    for path in files:
        body = path.read_text(encoding="utf-8")
        if path.suffix == ".js":
            body = _stamp_chunks(body, js_names, fleet_hash)
        else:
            body = _map_sources_to_static(body, out_dir, static_dir, url_prefix)
        served[path.name] = (body.encode("utf-8"), _MEDIA_TYPES[path.suffix])
    return JsBundle(served, entries, imports)


# --- the app's handle --------------------------------------------------------


class JsBundleHost:
    """One app's bundle: built on a background thread, read by the shell and the file route.

    ``bundle`` is ``None`` until the build lands and stays so when it fails, so
    start-up never waits on a cold build (esbuild downloads on first use).
    """

    def __init__(self, static_dir: Path, cache_root: Path, fleet_hash: str, entry: str = ENTRY,
                 run: Runner = run_esbuild, url_prefix: str = "/static/") -> None:
        self._static_dir = static_dir
        self._cache_root = cache_root
        self._fleet_hash = fleet_hash
        self._entry = entry
        self._run = run
        self._url_prefix = url_prefix
        self.bundle: JsBundle | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> threading.Thread:
        """Start the build in the background and return its thread."""
        self.thread = threading.Thread(target=self._build, name="js-bundle-build", daemon=True)
        self.thread.start()
        return self.thread

    def _build(self) -> None:
        started = time.perf_counter()
        try:
            bundle = build_js_bundle(self._static_dir, self._cache_root, self._fleet_hash,
                                     self._entry, self._run, self._url_prefix)
        except (BundleError, OSError, ValueError) as exc:
            _log.warning("⚠️ could not bundle the ES modules; serving them separately: %s", exc)
            return
        except Exception:
            _log.exception("❌ the ES-module bundle build crashed; serving the modules separately")
            return
        if bundle is None:
            _log.info("ℹ️ no %s or no fleet hash; the ES modules are served separately", self._entry)
            return
        self.bundle = bundle
        size = sum(len(body) for name, (body, _) in bundle.files.items() if name.endswith(".js"))
        _log.info("✅ ES modules bundled into %s%s/ (%d files, %d bytes of JS) in %.1fs",
                  self._url_prefix, BUNDLE_DIR, len(bundle.files), size, time.perf_counter() - started)

    def file(self, name: str) -> tuple[bytes, str] | None:
        """``(body, media type)`` of one served bundle file, or ``None`` (not built yet, or no such file)."""
        bundle = self.bundle
        return bundle.files.get(name) if bundle is not None else None

    def render_shell(self, shell: str, bundled: bool = True) -> str:
        """``shell`` with its preload markers expanded and, when built and ``bundled``, its entry on the bundle.

        ``bundled=False`` serves the separate modules (a test that imports a
        live module by its URL needs the page to share that instance).
        """
        bundle = self.bundle if bundled else None
        if bundle is None:
            return expand_preloads(shell, self._static_dir, url_prefix=self._url_prefix)
        expanded = expand_preloads(shell, self._static_dir, bundle_closure(bundle), self._url_prefix)
        return link_js_bundle(expanded, self._entry, self._url_prefix)
