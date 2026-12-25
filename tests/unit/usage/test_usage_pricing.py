"""Unit tests for Claude per-version and family-fallback pricing."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from src.usage import usage_pricing
from src.usage.usage_common import UsageRecord


@pytest.fixture(autouse=True)
def _clear_pricing_cache():
    usage_pricing._priced_table_cache.clear()
    yield
    usage_pricing._priced_table_cache.clear()


def _claude_rec(
    model: str,
    *,
    inp: int = 1_000_000,
    out: int = 1_000_000,
    cache_write: int = 1_000_000,
    cache_read: int = 1_000_000,
) -> UsageRecord:
    return UsageRecord(
        session_id="s1",
        project_key="p",
        project_name="p",
        model=model,
        ts=datetime(2026, 12, 22, 12, tzinfo=timezone.utc),
        input_tokens=inp,
        output_tokens=out,
        cache_creation_tokens=cache_write,
        cache_read_tokens=cache_read,
        vendor="claude",
    )


@pytest.mark.parametrize(
    ("raw_model", "expected_key"),
    [
        ("claude-fable-5-2", "claude-fable-5-2"),
        ("claude-opus-5-6", "claude-opus-5-6"),
        ("claude-sonnet-5-6", "claude-sonnet-5-6"),
        ("claude-haiku-5-5", "claude-haiku-5-5"),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
        ("claude-opus-4-20250514", "claude-opus-4"),
        ("claude-opus-5[1m]", "claude-opus-5"),
        ("claude-opus-4-8[1m]", "claude-opus-4-8"),
        ("claude-sonnet-4.5", "claude-sonnet-4-5"),
        ("Claude Fable 5.2", "claude-fable-5-2"),
        ("global.anthropic.claude-sonnet-5-6", "claude-sonnet-5-6"),
        ("Opus", ""),
        ("<synthetic>", ""),
    ],
)
def test_claude_model_key_normalization(raw_model: str, expected_key: str):
    assert usage_pricing.claude_model_key(raw_model) == expected_key


@pytest.mark.parametrize(
    ("model", "expected_input", "expected_output", "expected_cache_read"),
    [
        # Current models (input tile folds in 5m cache write at 1.25x base input).
        ("claude-fable-5-2", 18.0, 40.0, 0.20),
        ("claude-opus-5-6", 9.0, 20.0, 0.20),
        ("claude-sonnet-5-6", 4.5, 10.0, 0.10),
        ("claude-haiku-5-5", 0.225, 0.50, 0.01),
        # Earlier releases keep their own list rates and cache-read multipliers.
        ("claude-fable-5-1", 22.5, 50.0, 0.25),
        ("claude-fable-5", 22.5, 50.0, 1.00),
        ("claude-opus-5[1m]", 11.25, 25.0, 0.50),
        ("claude-opus-4-8[1m]", 11.25, 25.0, 0.50),
        ("claude-opus-4-20250514", 33.75, 75.0, 1.50),
        ("claude-sonnet-5", 4.5, 10.0, 0.20),
        ("claude-sonnet-4-6", 6.75, 15.0, 0.30),
        ("claude-haiku-4-5-20251001", 2.25, 5.0, 0.10),
        # Family-only OTel deltas and unlisted newer releases fall back to families.
        ("Opus", 9.0, 20.0, 0.20),
        ("claude-opus-5-9", 9.0, 20.0, 0.20),
        # Non-Claude / synthetic placeholders price at zero.
        ("<synthetic>", 0.0, 0.0, 0.0),
    ],
)
def test_claude_record_costs_by_version_and_fallback(
    model: str,
    expected_input: float,
    expected_output: float,
    expected_cache_read: float,
):
    inp_cost, out_cost, read_cost = usage_pricing.record_costs(_claude_rec(model))
    assert inp_cost == pytest.approx(expected_input)
    assert out_cost == pytest.approx(expected_output)
    assert read_cost == pytest.approx(expected_cache_read)


def test_claude_pricing_config_consistency():
    """Family fallback rows match the current model in each family and every
    row satisfies the 5m cache-write multiplier (1.25x base input)."""
    raw = json.loads(usage_pricing._PRICING_PATH.read_text(encoding="utf-8"))
    models = usage_pricing.load_claude_model_pricing()
    families = usage_pricing.load_pricing()

    assert raw["_fetched"] == "2026-12-22"
    assert "0.025x" in raw["_comment"]
    assert "0.05x" in raw["_comment"]
    assert "0.1x" in raw["_comment"]

    latest_by_family = {
        "Fable": "claude-fable-5-2",
        "Opus": "claude-opus-5-6",
        "Sonnet": "claude-sonnet-5-6",
        "Haiku": "claude-haiku-5-5",
    }
    for family, model_id in latest_by_family.items():
        assert families[family] == models[model_id]

    for table in (models, families):
        for rates in table.values():
            assert rates["input"] > 0
            assert rates["output"] > 0
            assert rates["cache_write"] == pytest.approx(rates["input"] * 1.25)
            assert rates["cache_read"] > 0
