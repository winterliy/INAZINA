"""Demand pricing in integer minor currency units, once per economic period."""


def next_shop_price(*, current: int, sold: int, target: int, floor: int,
                    ceiling: int, sensitivity_bps: int) -> int:
    """Apply proportional demand deviation, capped at one sensitivity step."""
    if any(type(x) is not int for x in
           (current, sold, target, floor, ceiling, sensitivity_bps)):
        raise TypeError("Use integer currency units, quantities and basis points")
    if not (0 < floor <= current <= ceiling and sold >= 0 and target > 0
            and 0 <= sensitivity_bps <= 10_000):
        raise ValueError("Invalid shop price policy or sales count")

    deviation = min(sold - target, target)
    denominator = target * 10_000
    # Round the magnitude half up so equal deviations move prices symmetrically.
    delta = (current * abs(deviation) * sensitivity_bps + denominator // 2) // denominator
    price = current + (delta if deviation > 0 else -delta)
    return max(floor, min(price, ceiling))
