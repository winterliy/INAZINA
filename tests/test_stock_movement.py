import random
import statistics

from managers.stock_movement import stock_activity


def test_activity_clusters_without_forcing_return_direction():
    rng = random.Random(77)
    samples = [stock_activity("CO", epoch, rng=rng) for epoch in range(10_000, 30_000)]
    quiet = [sample for sample in samples if sample.volatility < 0.8]
    busy = [sample for sample in samples if sample.volatility > 1.1]
    jumps = [sample.jump for sample in samples if sample.jump]
    assert quiet and busy
    assert statistics.mean(item.update for item in quiet) < statistics.mean(item.update for item in busy)
    assert any(jump > 0 for jump in jumps) and any(jump < 0 for jump in jumps)
    assert all(abs(jump) < 0.05 for jump in jumps)
    assert samples[123].volatility == stock_activity("CO", 10_123).volatility
    assert samples[123].volatility != stock_activity("OTHER", 10_123).volatility


def test_regular_session_opens_and_closes_with_more_activity():
    opening = stock_activity("CO", 10_123, 0).volatility
    midday = stock_activity("CO", 10_123, 0.5).volatility
    closing = stock_activity("CO", 10_123, 0.99).volatility
    assert opening > midday and closing > midday
