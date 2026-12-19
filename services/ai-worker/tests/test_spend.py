from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from stratum_worker.spend import Pricing, TokenUsage, cost_micros, month_start, usd_to_micros


def test_usd_to_micros_parses_decimal_amounts() -> None:
    assert usd_to_micros("10") == 10_000_000
    assert usd_to_micros("0.02") == 20_000
    assert usd_to_micros("1.234567") == 1_234_567
    assert usd_to_micros("0.0001245") == 125
    assert usd_to_micros("0.0000005") == 1


@pytest.mark.parametrize(
    "raw", ["-0.01", "NaN", "Infinity", "not-a-number", "5000000000000"]
)
def test_usd_to_micros_rejects_invalid_amounts(raw: str) -> None:
    with pytest.raises(ValueError):
        usd_to_micros(raw)


def test_usd_to_micros_uses_exact_half_up_rounding() -> None:
    assert usd_to_micros("0.00000049999999999999999999999999999") == 0
    assert usd_to_micros("0.0000005") == 1
    assert usd_to_micros("1.00000049999999999999999999999999999") == 1_000_000


def test_cost_micros_rounds_up() -> None:
    assert cost_micros(0, 20_000) == 0
    assert cost_micros(7, 20_000) == 1
    assert cost_micros(50_000, 20_000) == 1_000
    assert cost_micros(1, 1) == 1
    assert cost_micros(1, 1_000_001) == 2


def test_month_start_uses_utc() -> None:
    instant = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    assert month_start(instant) == date(2026, 12, 1)


def test_pricing_rejects_negative_values_and_zero_output_tokens() -> None:
    with pytest.raises(ValueError):
        Pricing(monthly_budget_micros=-1)
    with pytest.raises(ValueError):
        Pricing(llm_max_output_tokens=0)


def test_token_usage_defaults_output_to_zero() -> None:
    assert TokenUsage(input_tokens=4) == TokenUsage(input_tokens=4, output_tokens=0)
