"""Backtest of a scheduled long-call strategy on modeled option prices.

The strategy is unconditional: on a fixed schedule it buys one call with a
fixed time to expiry, chosen by premium, delta, or distance from the money.
There is no signal, so the only thing under test is the structure itself:
what buying that kind of call, over and over, has paid.

Lookahead discipline: the contract is chosen from the entry bar alone
(``bars[i]``). Outcomes read only later bars. A test pins this.

Approximations, stated in every report:
- Entry prices are modeled (Black-76, implied vol = vol index x a multiplier).
  The payoff at expiry is NOT modeled: it is the underlying's close minus the
  strike. So win/loss counts depend on the model only through which strike a
  given premium buys.
- Marks before expiry (profit targets, "touched 5x") are modeled and rougher.
- Entry and exit happen at the session close.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from research.strategy_lab.pricing import (
    TRADING_DAYS_PER_YEAR, call_delta, call_price, strike_for_delta, strike_for_premium)
from research.strategy_lab.series import Bar


@dataclass(frozen=True)
class LongCallConfig:
    name: str
    dte_trading_days: int = 26            # ~37 calendar days
    entry_every_n_days: int = 1
    # Exactly one selector:
    target_premium_pct: float | None = None   # premium as a fraction of spot
    target_delta: float | None = None
    otm_pct: float | None = None              # strike = spot * (1 + otm_pct)
    # Pricing model
    iv_multiplier: float = 0.75           # implied vol = vol_index/100 * this
    carry: float = 0.02
    rate: float = 0.03
    price_scale: float = 0.1              # index level -> ETF-like price (SPX -> ~SPY)
    strike_step: float = 1.0              # strikes rounded to this increment
    min_premium: float = 0.05             # skip entries cheaper than this
    # Costs, per contract
    half_spread_pct: float = 0.02         # paid on the way in and on the way out
    fee_per_contract: float = 0.65
    contract_multiplier: int = 100
    # Optional exit before expiry: sell when net proceeds reach this multiple of cost
    profit_target_multiple: float | None = None

    def __post_init__(self) -> None:
        selectors = [s for s in (self.target_premium_pct, self.target_delta, self.otm_pct)
                     if s is not None]
        if len(selectors) != 1:
            raise ValueError("set exactly one of target_premium_pct, target_delta, otm_pct")
        if self.dte_trading_days < 1 or self.entry_every_n_days < 1:
            raise ValueError("dte_trading_days and entry_every_n_days must be >= 1")
        if self.iv_multiplier <= 0:
            raise ValueError("iv_multiplier must be positive")


@dataclass(frozen=True)
class Trade:
    entry_date: str
    expiry_date: str
    exit_date: str
    spot: float
    vol_index: float
    implied_vol: float
    strike: float
    otm_pct: float                 # strike distance above spot at entry
    delta: float
    premium: float                 # modeled mid, per share
    entry_cost: float              # dollars per contract, spread and fee included
    proceeds: float                # dollars per contract, net of spread and fee
    net_multiple: float            # proceeds / entry_cost (1.0 = break-even)
    expiry_move_pct: float         # underlying move from entry to expiry
    move_needed_5x_pct: float      # underlying move needed for 5x at expiry
    max_mark_multiple: float       # best modeled mid during the life / entry mid
    exit_reason: str               # expired_worthless | expired_in_the_money | profit_target

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _round_strike(strike: float, step: float) -> float:
    return max(step, round(strike / step) * step) if step > 0 else strike


def _select_strike(cfg: LongCallConfig, spot: float, t_years: float, vol: float) -> float:
    if cfg.otm_pct is not None:
        raw = spot * (1.0 + cfg.otm_pct)
    elif cfg.target_delta is not None:
        raw = strike_for_delta(spot, cfg.target_delta, t_years, vol, cfg.carry, cfg.rate)
    else:
        raw = strike_for_premium(spot, spot * cfg.target_premium_pct, t_years, vol,
                                 cfg.carry, cfg.rate)
    return _round_strike(raw, cfg.strike_step)


def run_long_call(bars: list[Bar], cfg: LongCallConfig) -> tuple[list[Trade], int]:
    """Simulate the strategy. Returns ``(trades, skipped_entries)``."""
    trades: list[Trade] = []
    skipped = 0
    mult = cfg.contract_multiplier
    t_entry = cfg.dte_trading_days / TRADING_DAYS_PER_YEAR
    for i in range(0, len(bars) - cfg.dte_trading_days, cfg.entry_every_n_days):
        entry = bars[i]
        expiry_i = i + cfg.dte_trading_days
        spot = entry.close * cfg.price_scale
        vol = entry.vol_index / 100.0 * cfg.iv_multiplier
        strike = _select_strike(cfg, spot, t_entry, vol)
        premium = call_price(spot, strike, t_entry, vol, cfg.carry, cfg.rate)
        if premium < cfg.min_premium:
            skipped += 1
            continue
        entry_cost = premium * (1.0 + cfg.half_spread_pct) * mult + cfg.fee_per_contract

        best_mark = premium
        exit_i, exit_mark, reason = expiry_i, 0.0, "expired_worthless"
        for j in range(i + 1, expiry_i + 1):
            bar = bars[j]
            s = bar.close * cfg.price_scale
            remaining = (expiry_i - j) / TRADING_DAYS_PER_YEAR
            mark = call_price(s, strike, remaining, bar.vol_index / 100.0 * cfg.iv_multiplier,
                              cfg.carry, cfg.rate)
            best_mark = max(best_mark, mark)
            if j == expiry_i:
                exit_mark = mark
                reason = "expired_in_the_money" if mark > 0 else "expired_worthless"
            elif cfg.profit_target_multiple is not None:
                net = mark * (1.0 - cfg.half_spread_pct) * mult - cfg.fee_per_contract
                if net >= cfg.profit_target_multiple * entry_cost:
                    exit_i, exit_mark, reason = j, mark, "profit_target"
                    break

        proceeds = 0.0
        if exit_mark > 0:
            proceeds = max(0.0, exit_mark * (1.0 - cfg.half_spread_pct) * mult
                           - cfg.fee_per_contract)
        expiry_spot = bars[expiry_i].close * cfg.price_scale
        # Underlying move at which the expiry payoff is worth 5x the cost.
        needed_5x = strike + (5.0 * entry_cost + cfg.fee_per_contract) / (
            mult * (1.0 - cfg.half_spread_pct))
        trades.append(Trade(
            entry_date=entry.day.isoformat(),
            expiry_date=bars[expiry_i].day.isoformat(),
            exit_date=bars[exit_i].day.isoformat(),
            spot=round(spot, 4),
            vol_index=entry.vol_index,
            implied_vol=round(vol, 4),
            strike=strike,
            otm_pct=round(strike / spot - 1.0, 5),
            delta=round(call_delta(spot, strike, t_entry, vol, cfg.carry, cfg.rate), 4),
            premium=round(premium, 4),
            entry_cost=round(entry_cost, 2),
            proceeds=round(proceeds, 2),
            net_multiple=round(proceeds / entry_cost, 4),
            expiry_move_pct=round(expiry_spot / spot - 1.0, 5),
            move_needed_5x_pct=round(needed_5x / spot - 1.0, 5),
            max_mark_multiple=round(best_mark / premium, 4),
            exit_reason=reason,
        ))
    return trades, skipped


def non_overlapping(trades: list[Trade]) -> list[Trade]:
    """Trades whose holding periods do not overlap (an independent-ish sample).

    Greedy by date: take a trade, then the next one entered on or after the
    previous expiry.
    """
    picked: list[Trade] = []
    next_entry = ""
    for trade in trades:
        if trade.entry_date >= next_entry:
            picked.append(trade)
            next_entry = trade.expiry_date
    return picked
