"""Opening-range breakout: one trade a day at most, flat by the exit time. Stdlib only.

The opening range is the high and low of the first ``range_minutes`` of the
regular session. After it, the first bar that trades one tick beyond the range
opens a position in that direction. The stop and the target are measured from
the range edge, so they do not depend on the fill.

Bars hide the order of prices inside them. Every case that depends on that
order is resolved against the strategy:

- a stop and a target inside one bar: the stop is taken;
- a stop touched in the entry bar: the trade is stopped, even though the low
  may have come before the entry;
- both sides of the range broken in one bar: a long that is stopped at once,
  flagged ``ambiguous``;
- a target passed by a gap: filled at the target, not at the better open;
- a stop passed by a gap: filled at the worse open.

Costs are ``slippage_bps_per_side`` on every market fill (entry, stop, timed
exit). A target is a resting limit order and pays none.
"""
from __future__ import annotations

from dataclasses import dataclass

from research.strategy_lab.intraday import SESSION_OPEN, IntradayBar, Session, parse_minute

DIRECTIONS = ("both", "long")


@dataclass(frozen=True)
class OrbConfig:
    name: str = "orb"
    range_minutes: int = 30
    stop_range_multiple: float = 1.0     # 1.0 puts the stop on the other side of the range
    target_r: float | None = 2.0         # multiples of the stop distance; None holds to the exit time
    exit_time: str = "15:55"             # New York time
    direction: str = "both"
    bar_minutes: int = 5
    tick: float = 0.01
    slippage_bps_per_side: float = 1.0

    def __post_init__(self) -> None:
        if self.direction not in DIRECTIONS:
            raise ValueError(f"direction must be one of {DIRECTIONS}")
        if self.range_minutes <= 0 or self.range_minutes % self.bar_minutes:
            raise ValueError("range_minutes must be a positive multiple of bar_minutes")
        if self.stop_range_multiple <= 0:
            raise ValueError("stop_range_multiple must be positive")
        if self.target_r is not None and self.target_r <= 0:
            raise ValueError("target_r must be positive or null")
        if self.slippage_bps_per_side < 0 or self.tick < 0:
            raise ValueError("slippage and tick cannot be negative")
        if parse_minute(self.exit_time) <= SESSION_OPEN + self.range_minutes:
            raise ValueError("exit_time must be after the opening range")


@dataclass(frozen=True)
class OrbTrade:
    day: str
    side: int                # +1 long, -1 short
    entry_minute: int
    exit_minute: int
    entry_price: float       # before slippage
    exit_price: float        # before slippage
    range_pct: float         # opening-range width as a share of its low
    exit_reason: str         # target | stop | time | session_end
    net_return: float        # after slippage, as a share of the entry fill
    ambiguous: bool = False


def _net_return(side: int, entry: float, exit_price: float, slip: float, limit_exit: bool) -> float:
    entry_fill = entry * (1 + side * slip)
    exit_fill = exit_price if limit_exit else exit_price * (1 - side * slip)
    return side * (exit_fill - entry_fill) / entry_fill


def simulate_session(session: Session, cfg: OrbConfig) -> tuple[OrbTrade | None, str | None]:
    """One session → ``(trade or None, skip reason or None)``.

    A skip reason means the opening range could not be measured, so the day
    says nothing about the strategy. ``(None, None)`` is a real no-trade day.
    """
    range_end = SESSION_OPEN + cfg.range_minutes
    opening = [b for b in session.bars if b.minute < range_end]
    if not opening or opening[0].minute != SESSION_OPEN:
        return None, "no_opening_bar"
    if len(opening) < cfg.range_minutes // cfg.bar_minutes:
        return None, "incomplete_opening_range"
    high = max(b.high for b in opening)
    low = min(b.low for b in opening)
    width = high - low
    if width <= 0:
        return None, "flat_opening_range"

    exit_minute = parse_minute(cfg.exit_time)
    long_level, short_level = high + cfg.tick, low - cfg.tick
    stop_distance = cfg.stop_range_multiple * width
    slip = cfg.slippage_bps_per_side / 10_000.0
    later = [b for b in session.bars if b.minute >= range_end]
    day = session.day.isoformat()

    def trade(side: int, start: IntradayBar, entry: float, end_minute: int, exit_price: float,
              reason: str, ambiguous: bool = False) -> OrbTrade:
        return OrbTrade(day, side, start.minute, end_minute, round(entry, 4), round(exit_price, 4),
                        round(width / low, 6), reason,
                        _net_return(side, entry, exit_price, slip, reason == "target"), ambiguous)

    for index, bar in enumerate(later):
        if bar.minute >= exit_minute:
            break                                       # too late to open a trade
        up = bar.high >= long_level
        down = cfg.direction == "both" and bar.low <= short_level
        if not (up or down):
            continue
        if up and down:
            return trade(1, bar, long_level, bar.minute, long_level - stop_distance, "stop",
                         ambiguous=True), None
        side = 1 if up else -1
        level = long_level if side == 1 else short_level
        entry = max(level, bar.open) if side == 1 else min(level, bar.open)   # a gap fills at the open
        stop = level - side * stop_distance
        target = None if cfg.target_r is None else level + side * cfg.target_r * stop_distance

        for offset, held in enumerate(later[index:]):
            entry_bar = offset == 0
            if not entry_bar and held.minute >= exit_minute:
                return trade(side, bar, entry, held.minute, held.open, "time"), None
            if (held.low <= stop) if side == 1 else (held.high >= stop):
                if entry_bar:
                    fill = stop
                else:
                    fill = min(stop, held.open) if side == 1 else max(stop, held.open)
                return trade(side, bar, entry, held.minute, fill, "stop"), None
            if target is not None and ((held.high >= target) if side == 1 else (held.low <= target)):
                fill = max(target, entry) if side == 1 else min(target, entry)
                return trade(side, bar, entry, held.minute, fill, "target"), None
        last = later[-1]
        return trade(side, bar, entry, last.minute, last.close, "session_end"), None
    return None, None


def run_orb(sessions: list[Session], cfg: OrbConfig) -> tuple[dict[str, OrbTrade], dict[str, str]]:
    """Every session → trades and skip reasons, both keyed by ISO day."""
    trades: dict[str, OrbTrade] = {}
    skipped: dict[str, str] = {}
    for session in sessions:
        result, reason = simulate_session(session, cfg)
        if reason:
            skipped[session.day.isoformat()] = reason
        elif result:
            trades[result.day] = result
    return trades, skipped
