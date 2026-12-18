"""Generate PWA/Stream-Deck icons from the shared fleet icon-brand generator.

Thin caller onto ``project-scaffolding``'s ``brand_gen.render_set()`` — the
master art is local-llm-hub's vendored Lucide ``hub.svg`` (a
coherent icon family across the fleet). Replaces the runtime placeholder
glyph in ``app_web/icons.py`` with real, committed assets.

The tray's live state-tinted icon (``tray/icon.py``) renders the same
``hub.svg`` shape independently via resvg at runtime, so it isn't part of
this generator's output — see that module's docstring.

Writes into ``app_web/static/``: ``icon-180.png``, ``icon-192.png``,
``icon-512.png``, ``icon-512-maskable.png``, ``favicon.ico``. Into
``assets/stream-deck/``: ``local-llm-hub-144.png``.

Usage:
    python scripts/gen_icons.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.fleet_paths import repo  # noqa: E402


def _scaffolding_root() -> Path:
    """``PROJECT_SCAFFOLDING_ROOT``, else the fleet's project-scaffolding checkout.

    Stops with the resolver's reason when neither answers, rather than guessing
    a drive layout.
    """
    override = os.environ.get("PROJECT_SCAFFOLDING_ROOT")
    if override:
        return Path(override)
    found = repo("project-scaffolding")
    if found.path is None:
        raise SystemExit(
            f"project-scaffolding location unknown ({found.reason}); "
            "set PROJECT_SCAFFOLDING_ROOT"
        )
    return found.path


SCAFFOLDING_ROOT = _scaffolding_root()
SCAFFOLDING_SCRIPTS = SCAFFOLDING_ROOT / "scripts"
sys.path.insert(0, str(SCAFFOLDING_SCRIPTS))

from brand_gen import render_set  # noqa: E402

STATIC_DIR = PROJECT_ROOT / "app_web" / "static"


def main() -> None:
    render_set(
        master=SCAFFOLDING_ROOT / "brand" / "hub.svg",
        out_dir=STATIC_DIR,
        tray_out_dir=None,
        stream_deck_out_dir=PROJECT_ROOT / "assets" / "stream-deck",
        project_slug="local-llm-hub",
        emit_tray=False,
    )
    print(f"wrote icons to {STATIC_DIR}")


if __name__ == "__main__":
    main()
