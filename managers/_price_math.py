"""Scalar kernels shared by the Python and optional Cython backends.

Public wrappers validate inputs and draw random numbers. Float annotations
become C doubles only when this file is compiled; money and epochs stay Python.
"""
import math
from decimal import Decimal
from math import exp, isfinite, log, sqrt

from functions.amount_limits import MAX_NATIVE
from functions.exact_money import ExactDecimal
MAX_PRICE = MAX_NATIVE
MIN_RETURN = math.log(.8)
MAX_RETURN = math.log(1.2)
# Keep libm's pow(x, 2) in both builds. Replacing it with x*x can change a
# variance by one ULP, which compounds over long sequences of price steps.
_pow = math.pow


def variance_value(variance: float, innovation: float, alpha: float,
                   beta: float, baseline: float) -> float:
    try:
        squared: float = _pow(innovation, 2.0)
        updated: float = (1 - alpha - beta) * baseline + alpha * squared + beta * variance
    except OverflowError:
        return baseline
    return updated if isfinite(updated) else baseline


def price_value(price, variance: float, rho: float, market_shock: float,
                stock_shock: float, bias: float, jump: float):
    rho_squared: float = _pow(rho, 2.0)
    shock: float = rho * market_shock + sqrt(1 - rho_squared) * stock_shock
    raw_return: float = bias - variance / 2 + sqrt(variance) * shock + jump
    lower: float = MIN_RETURN
    upper: float = MAX_RETURN
    log_return: float = min(upper, max(lower, raw_return))
    # The wrapper supplies an ExactDecimal. Keep the ratio and multiplication
    # decimal, with just one conversion to the application money type.
    base = Decimal(price)
    new_price = min(MAX_PRICE, max(1, base * Decimal(str(exp(log_return)))))
    realized: float = log(Decimal(new_price) / base)
    innovation: float = realized - bias + variance / 2
    return ExactDecimal(new_price), variance, innovation, realized, shock


def pull_value(current, target, pull: float, elapsed: float) -> float:
    # Preserve the exact ratio even when large operands round to the same double.
    return pull * log(target / current) * elapsed


def bounds_value(anchor, target, band: float):
    anchor = Decimal(str(anchor)) if isinstance(anchor, float) else Decimal(anchor)
    target = Decimal(str(target)) if isinstance(target, float) else Decimal(target)
    fraction = Decimal(str(band)) / 100
    return (max(1.0, ExactDecimal(min(anchor, target) * (1 - fraction))),
            min(MAX_PRICE, ExactDecimal(max(anchor, target) * (1 + fraction))))
