"""Persistent market activity and occasional signed shocks for ordinary stocks."""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import blake2b
import math
import random


@dataclass(frozen=True)
class StockActivity:
    update: bool
    volatility: float
    jump: float


@lru_cache(maxsize=8192)
def _level(key, block):
    digest = blake2b(f"{key}:{block}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


def _activity_level(key, epoch, span):
    block, offset = divmod(epoch, span)
    left = _level(key, block)
    right = _level(key, block + 1)
    progress = offset / span
    weight = progress * progress * (3 - 2 * progress)
    return left + (right - left) * weight


def stock_activity(code, epoch, session_progress=None, *, rng=random):
    """Activity survives restarts. Sample each quote and jump from the engine RNG."""
    shift = _level(code, 0)
    market = _activity_level("market-activity", epoch, 240)
    local = _activity_level(f"stock-activity:{code}", epoch + int(shift * 150), 90 + int(shift * 60))
    level = 0.55 * market + 0.45 * local
    if session_progress is not None:
        edge = abs(2 * session_progress - 1) ** 2
        level = min(1.0, level * (0.90 + 0.35 * edge))
    update = rng.random() < min(1.0, 0.18 + 1.12 * level)
    jump = 0.0
    if update and rng.random() < 0.0003 + 0.006 * level**3:
        fraction = 0.012 + 0.030 * rng.random()**2
        jump = math.log1p(-fraction if rng.random() < 0.53 else fraction)
    return StockActivity(update, 0.50 + 0.90 * level, jump)
