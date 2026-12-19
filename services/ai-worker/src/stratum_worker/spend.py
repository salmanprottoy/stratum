from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

MICROS_PER_USD = 1_000_000
MAX_MICROS = 1 << 62
AI_SPEND_CAP_EXCEEDED = "ai_spend_cap_exceeded"


@dataclass(frozen=True)
class Pricing:
    """Per-tenant AI pricing in microdollars per million tokens."""

    embedding_micros_per_million: int = 0
    llm_input_micros_per_million: int = 0
    llm_output_micros_per_million: int = 0
    monthly_budget_micros: int = 0
    llm_max_output_tokens: int = 500

    def __post_init__(self) -> None:
        for name in (
            "embedding_micros_per_million",
            "llm_input_micros_per_million",
            "llm_output_micros_per_million",
            "monthly_budget_micros",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.llm_max_output_tokens < 1:
            raise ValueError("llm_max_output_tokens must be at least 1")


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int = 0


def usd_to_micros(raw: str) -> int:
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError("expected a non-negative USD amount") from exc
    if not value.is_finite() or value < 0:
        raise ValueError("expected a non-negative USD amount")
    numerator, denominator = value.as_integer_ratio()
    scaled = numerator * MICROS_PER_USD
    micros, remainder = divmod(scaled, denominator)
    if remainder * 2 >= denominator:
        micros += 1
    if micros > MAX_MICROS:
        raise ValueError("USD amount is too large")
    return micros


def cost_micros(tokens: int, price_micros_per_million: int) -> int:
    if tokens <= 0 or price_micros_per_million <= 0:
        return 0
    return (tokens * price_micros_per_million + 999_999) // 1_000_000


def month_start(now: datetime) -> date:
    if now.tzinfo is None:
        utc = now.replace(tzinfo=timezone.utc)
    else:
        utc = now.astimezone(timezone.utc)
    return date(utc.year, utc.month, 1)
