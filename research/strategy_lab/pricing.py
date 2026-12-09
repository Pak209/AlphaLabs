"""European call pricing (Black-76 on the forward). Stdlib only, pure functions.

Used to *model* option prices from an underlying close and a volatility
index when recorded option quotes are not available. Every report built on
this module must say so: modeled prices are an approximation, and the
implied-volatility assumption is the largest source of error.
"""
from __future__ import annotations

import math

TRADING_DAYS_PER_YEAR = 252


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _d1(forward: float, strike: float, t_years: float, vol: float) -> float:
    return (math.log(forward / strike) + 0.5 * vol * vol * t_years) / (vol * math.sqrt(t_years))


def call_price(spot: float, strike: float, t_years: float, vol: float,
               carry: float = 0.0, rate: float = 0.0) -> float:
    """Price of a European call.

    ``carry`` is the cost of carry (interest rate minus dividend yield) and
    sets the forward; ``rate`` discounts the payoff. At or past expiry, or
    with no volatility, the price is the (discounted) intrinsic value.
    """
    if spot <= 0 or strike <= 0:
        raise ValueError("spot and strike must be positive")
    if t_years <= 0:
        return max(spot - strike, 0.0)
    forward = spot * math.exp(carry * t_years)
    discount = math.exp(-rate * t_years)
    if vol <= 0:
        return discount * max(forward - strike, 0.0)
    d1 = _d1(forward, strike, t_years, vol)
    d2 = d1 - vol * math.sqrt(t_years)
    return discount * (forward * _norm_cdf(d1) - strike * _norm_cdf(d2))


def call_delta(spot: float, strike: float, t_years: float, vol: float,
               carry: float = 0.0, rate: float = 0.0) -> float:
    """Delta of a European call (0..1)."""
    if t_years <= 0 or vol <= 0:
        return 1.0 if spot > strike else 0.0
    forward = spot * math.exp(carry * t_years)
    return math.exp((carry - rate) * t_years) * _norm_cdf(_d1(forward, strike, t_years, vol))


def _bisect_strike(target: float, value_at, low: float, high: float) -> float:
    """Strike in [low, high] where a decreasing-in-strike function hits target."""
    if value_at(low) <= target:
        return low
    if value_at(high) >= target:
        return high
    for _ in range(80):
        mid = 0.5 * (low + high)
        if value_at(mid) > target:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


def strike_for_premium(spot: float, premium: float, t_years: float, vol: float,
                       carry: float = 0.0, rate: float = 0.0) -> float:
    """Strike whose modeled call price equals ``premium``."""
    if premium <= 0:
        raise ValueError("premium must be positive")
    return _bisect_strike(premium, lambda k: call_price(spot, k, t_years, vol, carry, rate),
                          spot * 0.25, spot * 3.0)


def strike_for_delta(spot: float, delta: float, t_years: float, vol: float,
                     carry: float = 0.0, rate: float = 0.0) -> float:
    """Strike whose modeled call delta equals ``delta``."""
    if not 0 < delta < 1:
        raise ValueError("delta must be between 0 and 1")
    return _bisect_strike(delta, lambda k: call_delta(spot, k, t_years, vol, carry, rate),
                          spot * 0.25, spot * 3.0)
