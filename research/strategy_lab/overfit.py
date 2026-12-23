"""Three checks that a "best of many" backtest result is more than luck. Stdlib only.

Each takes aligned series: one list of per-day returns per variant, all of the
same length and covering the same days.

- ``pbo_cscv``: probability of backtest overfitting (Bailey, Borwein, López de
  Prado and Zhu, 2015). Cut the period into blocks, pick the best variant on
  half of them, and see where it ranks on the other half, for every way of
  choosing the half.
- ``reality_check``: White's reality check for data snooping (2000). Could the
  best variant's result come from variants with no edge at all?
- ``deflated_sharpe``: Bailey and López de Prado (2014). The best Sharpe ratio
  compared with the best one luck alone would be expected to produce from the
  same number of tries.
"""
from __future__ import annotations

import math
import random
from statistics import NormalDist
from typing import Any

TRADING_DAYS = 252
EULER_GAMMA = 0.5772156649015329
_NORMAL = NormalDist()


def sharpe(values: list[float]) -> float:
    """Mean over standard deviation of per-day returns (not annualised)."""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    return mean / math.sqrt(var) if var > 0 else 0.0


def annualised(per_day_sharpe: float) -> float:
    return per_day_sharpe * math.sqrt(TRADING_DAYS)


def _check_aligned(series: dict[str, list[float]]) -> int:
    lengths = {len(v) for v in series.values()}
    if len(series) < 2 or len(lengths) != 1:
        raise ValueError("need at least two variants with series of one common length")
    return lengths.pop()


def _sharpe_from_sums(n: int, total: float, squares: float) -> float:
    if n < 2:
        return 0.0
    mean = total / n
    var = squares / n - mean * mean
    return mean / math.sqrt(var) if var > 1e-18 else 0.0


def pbo_cscv(series: dict[str, list[float]], blocks: int = 16) -> dict[str, Any]:
    """Probability of backtest overfitting by combinatorially symmetric cross-validation.

    ``pbo`` is the share of splits in which the variant with the best Sharpe
    on the chosen half ranks in the worse half of all variants on the rest.
    The paper treats more than 0.05 as a failed backtest.
    """
    days = _check_aligned(series)
    if blocks < 2 or blocks % 2 or blocks > 20:
        raise ValueError("blocks must be an even number from 2 to 20")
    if days < blocks * 2:
        raise ValueError("too few days for that many blocks")
    names = list(series)
    edges = [round(i * days / blocks) for i in range(blocks + 1)]
    low_bits = blocks // 2
    low_size, high_size = 1 << low_bits, 1 << (blocks - low_bits)

    # For each variant: (count, sum, sum of squares) of every subset of the
    # first half of the blocks and of the second half, indexed by bitmask.
    tables = []
    for name in names:
        values = series[name]
        per_block = []
        for b in range(blocks):
            chunk = values[edges[b]:edges[b + 1]]
            per_block.append((len(chunk), sum(chunk), sum(v * v for v in chunk)))
        halves = []
        for start, size in ((0, low_size), (low_bits, high_size)):
            table = [(0, 0.0, 0.0)] * size
            for mask in range(1, size):
                bit = (mask & -mask).bit_length() - 1
                n, s, q = table[mask & (mask - 1)]
                bn, bs, bq = per_block[start + bit]
                table[mask] = (n + bn, s + bs, q + bq)
            halves.append(table)
        tables.append(halves)

    def sharpes(mask: int) -> list[float]:
        lo, hi = mask & (low_size - 1), mask >> low_bits
        out = []
        for low_table, high_table in tables:
            a, b = low_table[lo], high_table[hi]
            out.append(_sharpe_from_sums(a[0] + b[0], a[1] + b[1], a[2] + b[2]))
        return out

    full = (1 << blocks) - 1
    half = blocks // 2
    count = len(names)
    splits = 0
    below = 0.0
    losses = 0
    logits = []
    for mask in range(1 << blocks):
        if mask.bit_count() != half:
            continue
        chosen = sharpes(mask)
        rest = sharpes(full ^ mask)
        best = max(range(count), key=chosen.__getitem__)
        lower = sum(1 for v in rest if v < rest[best])
        ties = sum(1 for v in rest if v == rest[best]) - 1
        omega = (1 + lower + 0.5 * ties) / (count + 1)
        logit = math.log(omega / (1 - omega))
        logits.append(logit)
        below += 1.0 if logit < 0 else 0.5 if logit == 0 else 0.0
        losses += 1 if rest[best] < 0 else 0
        splits += 1
    logits.sort()
    return {
        "pbo": round(below / splits, 4),
        "splits": splits,
        "blocks": blocks,
        "variants": count,
        "median_logit": round(logits[len(logits) // 2], 4),
        "best_loses_out_of_sample_share": round(losses / splits, 4),
    }


def reality_check(series: dict[str, list[float]], resamples: int = 1000,
                  mean_block_days: float = 10.0, seed: int = 0) -> dict[str, Any]:
    """White's reality check against holding cash.

    Tests whether the best mean daily return among the variants could come
    from variants whose true mean is zero. Days are redrawn in blocks of
    random length (stationary bootstrap) so that runs of good or bad days stay
    together. ``p_value`` is the share of redraws in which luck alone did at
    least as well as the real best. Under 0.05 passes.
    """
    days = _check_aligned(series)
    if resamples < 1 or mean_block_days < 1:
        raise ValueError("resamples and mean_block_days must be at least 1")
    names = list(series)
    means = [sum(series[name]) / days for name in names]
    by_day = list(zip(*(series[name] for name in names)))
    count = len(names)
    observed = max(means)
    rng = random.Random(seed)
    restart = 1.0 / mean_block_days
    lucky_best = []
    for _ in range(resamples):
        totals = [0.0] * count
        index = rng.randrange(days)
        for _ in range(days):
            row = by_day[index]
            for k in range(count):
                totals[k] += row[k]
            index = rng.randrange(days) if rng.random() < restart else (index + 1) % days
        lucky_best.append(max(totals[k] / days - means[k] for k in range(count)))
    lucky_best.sort()
    at_least = sum(1 for v in lucky_best if v >= observed)
    return {
        "p_value": round(at_least / resamples, 4),
        "best_variant": names[means.index(observed)],
        "best_total_return": round(observed * days, 6),
        "luck_best_total_return_median": round(lucky_best[len(lucky_best) // 2] * days, 6),
        "luck_best_total_return_p95": round(
            lucky_best[min(len(lucky_best) - 1, int(0.95 * len(lucky_best)))] * days, 6),
        "resamples": resamples,
        "mean_block_days": mean_block_days,
        "seed": seed,
    }


def deflated_sharpe(selected: list[float], trial_sharpes: list[float]) -> dict[str, Any]:
    """Deflated Sharpe ratio of the selected variant.

    ``trial_sharpes`` are the per-day Sharpe ratios of every variant that was
    tried, the selected one included. ``expected_best_by_luck_annual`` is the
    best annualised Sharpe that many tries would be expected to show if none
    had an edge. ``deflated_sharpe`` is the probability that the selected
    variant's true Sharpe is above that. 0.95 or more passes.
    """
    days, trials = len(selected), len(trial_sharpes)
    if days < 3 or trials < 2:
        raise ValueError("need at least three days and two trials")
    mean = sum(selected) / days
    var = sum((v - mean) ** 2 for v in selected) / days
    observed = sharpe(selected)
    trial_mean = sum(trial_sharpes) / trials
    trial_var = sum((s - trial_mean) ** 2 for s in trial_sharpes) / (trials - 1)
    expected_best = math.sqrt(trial_var) * (
        (1 - EULER_GAMMA) * _NORMAL.inv_cdf(1 - 1 / trials)
        + EULER_GAMMA * _NORMAL.inv_cdf(1 - 1 / (trials * math.e)))
    out: dict[str, Any] = {
        "trials": trials,
        "days": days,
        "sharpe_annual": round(annualised(observed), 4),
        "expected_best_by_luck_annual": round(annualised(expected_best), 4),
        "deflated_sharpe": None,
    }
    if var <= 0:
        return out
    sd = math.sqrt(var)
    skew = sum((v - mean) ** 3 for v in selected) / days / sd ** 3
    kurt = sum((v - mean) ** 4 for v in selected) / days / sd ** 4
    spread = 1 - skew * observed + (kurt - 1) / 4 * observed ** 2
    if spread <= 0:
        return out
    z = (observed - expected_best) * math.sqrt(days - 1) / math.sqrt(spread)
    out["deflated_sharpe"] = round(_NORMAL.cdf(z), 4)
    out["skew"] = round(skew, 4)
    out["kurtosis"] = round(kurt, 4)
    return out
