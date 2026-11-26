"""Exact Decimal ROUND_HALF_UP pricing helpers shared by seeding, quoting, and booking."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

WEEKEND_MULTIPLIER = Decimal("1.15")
LONG_STAY_MULTIPLIER = Decimal("0.90")


def round_rmb(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def compute_weekend_adjusted_price(base_price: int, is_weekend: bool) -> int:
    if not is_weekend:
        return base_price
    return round_rmb(Decimal(base_price) * WEEKEND_MULTIPLIER)


def apply_long_stay_discount(subtotal: int, nights: int) -> tuple[int, int]:
    """Return (discount_amount, final_total) for 2+ nights 10% off using ROUND_HALF_UP."""
    if nights < 2:
        return 0, subtotal
    final_total = round_rmb(Decimal(subtotal) * LONG_STAY_MULTIPLIER)
    discount_amount = subtotal - final_total
    return discount_amount, final_total
