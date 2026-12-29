"""The hub box's fleet id and display name, read from the committed fleet config the tests run against."""

from __future__ import annotations

from pathlib import Path

import yaml

_FLEET = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "models.yaml").read_text(encoding="utf-8"))

HUB_HOST: str = _FLEET["hub"]["config_write_host"]
HUB_DISPLAY: str = _FLEET["hosts"][HUB_HOST]["display_name"]
