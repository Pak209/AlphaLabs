"""Forward returns from recorded 5-minute bars. Stdlib only, prices only.

Given the moment a decision was made, what did the stock do next? The answer
has to use only prices that came after that moment:

- **Entry** is the open of the first regular-session bar that starts at or
  after the decision. A decision made outside market hours enters at the next
  session's first bar.
- **Exit** for a horizon of ``h`` sessions is the last close of the session
  ``h`` sessions after the entry session. ``h = 0`` is the same day's close.
- The **benchmark** is measured over the same clock times: its bar at the
  entry minute on the entry day, and its last close on the exit day.

A label is ``None`` when the bars needed for it do not exist (yet).
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date

from research.strategy_lab.intraday import Session, new_york_time

MAX_ENTRY_GAP_DAYS = 5      # a longer wait for the next bar means the data has a hole


@dataclass(frozen=True)
class Entry:
    session_index: int
    day: date
    minute: int
    price: float


class PriceBook:
    """One symbol's regular sessions, indexed for look-ups by time."""

    def __init__(self, sessions: list[Session]):
        self.sessions = [s for s in sessions if s.bars]
        self.days = [s.day for s in self.sessions]
        self._index = {s.day: i for i, s in enumerate(self.sessions)}

    def entry_after(self, decided_at: str) -> Entry | None:
        """First bar that starts at or after ``decided_at`` (UTC text)."""
        day, minute = new_york_time(decided_at)
        index = bisect_left(self.days, day)
        if index < len(self.sessions) and self.days[index] == day:
            for bar in self.sessions[index].bars:
                if bar.minute >= minute:
                    return Entry(index, day, bar.minute, bar.open)
            index += 1
        if index >= len(self.sessions):
            return None
        session = self.sessions[index]
        if (session.day - day).days > MAX_ENTRY_GAP_DAYS:
            return None
        first = session.bars[0]
        return Entry(index, session.day, first.minute, first.open)

    def exit_close(self, entry: Entry, horizon: int) -> tuple[date, float] | None:
        """Day and last close of the session ``horizon`` sessions after entry."""
        index = entry.session_index + horizon
        if index >= len(self.sessions):
            return None
        session = self.sessions[index]
        return session.day, session.bars[-1].close

    def price_at(self, day: date, minute: int) -> float | None:
        """Open of the first bar on ``day`` that starts at or after ``minute``."""
        index = self._index.get(day)
        if index is None:
            return None
        for bar in self.sessions[index].bars:
            if bar.minute >= minute:
                return bar.open
        return None

    def last_close(self, day: date) -> float | None:
        index = self._index.get(day)
        return None if index is None else self.sessions[index].bars[-1].close


def forward_excess(book: PriceBook, benchmark: PriceBook, decided_at: str, side: int,
                   horizon: int) -> dict[str, float | str] | None:
    """Direction-signed return over the benchmark, in percent, or ``None``.

    ``side`` is +1 for a bullish call and -1 for a bearish one, so a positive
    number always means the call was right by more than the market moved.
    """
    entry = book.entry_after(decided_at)
    if entry is None:
        return None
    exit_point = book.exit_close(entry, horizon)
    if exit_point is None:
        return None
    exit_day, exit_price = exit_point
    bench_in = benchmark.price_at(entry.day, entry.minute)
    bench_out = benchmark.last_close(exit_day)
    if not bench_in or bench_out is None or entry.price <= 0:
        return None
    move = (exit_price / entry.price - 1.0) * 100.0
    bench_move = (bench_out / bench_in - 1.0) * 100.0
    return {"entry_day": entry.day.isoformat(), "exit_day": exit_day.isoformat(),
            "move_pct": move, "benchmark_move_pct": bench_move,
            "excess_pct": side * (move - bench_move)}
