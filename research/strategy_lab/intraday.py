"""Intraday price bars: CSV loading and grouping into regular sessions. Stdlib only.

One CSV per symbol with a header row holding ``timestamp, open, high, low,
close`` (extra columns are ignored). Timestamps are UTC, or carry their own
offset; bars are labelled by their start time. Only the regular New York
session (09:30 to 16:00) is kept.
"""
from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
SESSION_OPEN = 9 * 60 + 30          # minutes after midnight, New York time
SESSION_CLOSE = 16 * 60
EARLIEST_LAST_BAR = 12 * 60 + 30    # a half day still trades until 13:00


@dataclass(frozen=True)
class IntradayBar:
    minute: int                     # bar start, minutes after midnight New York time
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Session:
    day: date
    bars: tuple[IntradayBar, ...]


def parse_minute(text: str) -> int:
    """``"15:55"`` → minutes after midnight."""
    hours, minutes = text.strip().split(":")
    return int(hours) * 60 + int(minutes)


def new_york_time(text: str) -> tuple[date, int]:
    """Timestamp text → (New York date, minutes after midnight)."""
    stamp = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    local = stamp.astimezone(NEW_YORK)
    return local.date(), local.hour * 60 + local.minute


def load_sessions(path: str | Path) -> list[Session]:
    """Regular-session bars grouped by New York date, oldest first.

    Rows that are not usable prices (missing, zero, high below low) are
    skipped. If a bar start appears twice, the later row wins.
    """
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    if len(rows) < 2:
        raise ValueError(f"{path}: no data rows")
    header = [h.strip().lower() for h in rows[0]]
    try:
        cols = [header.index(name) for name in ("timestamp", "open", "high", "low", "close")]
    except ValueError as exc:
        raise ValueError(f"{path}: header needs timestamp, open, high, low, close") from exc
    by_day: dict[date, dict[int, IntradayBar]] = {}
    for row in rows[1:]:
        if len(row) <= max(cols) or not row[cols[0]].strip():
            continue
        try:
            day, minute = new_york_time(row[cols[0]])
            o, h, l, c = (float(row[i]) for i in cols[1:])
        except ValueError:
            continue
        if not SESSION_OPEN <= minute < SESSION_CLOSE:
            continue
        if min(o, h, l, c) <= 0 or h < l or not l <= o <= h or not l <= c <= h:
            continue
        by_day.setdefault(day, {})[minute] = IntradayBar(minute, o, h, l, c)
    if not by_day:
        raise ValueError(f"{path}: no regular-session bars")
    return [Session(day, tuple(bars[m] for m in sorted(bars)))
            for day, bars in sorted(by_day.items())]


def coverage_problem(session: Session, bar_minutes: int, min_coverage: float = 0.9) -> str | None:
    """Why a session is not fit to backtest, or ``None`` when it is.

    A session must start at the open, run at least until 12:30 (so a half day
    counts and a feed that stopped mid-morning does not), and have at least
    ``min_coverage`` of the bars between its first and last bar.
    """
    bars = session.bars
    if not bars or bars[0].minute != SESSION_OPEN:
        return "no_opening_bar"
    if bars[-1].minute < EARLIEST_LAST_BAR:
        return "ends_before_1230"
    expected = (bars[-1].minute - SESSION_OPEN) // bar_minutes + 1
    if len(bars) < min_coverage * expected:
        return "missing_bars"
    return None


def fingerprint(sessions: list[Session]) -> str:
    """Short content hash of the bars a report was computed from."""
    digest = hashlib.sha256()
    for session in sessions:
        for bar in session.bars:
            digest.update(f"{session.day.isoformat()},{bar.minute},{bar.open:.4f},{bar.high:.4f},"
                          f"{bar.low:.4f},{bar.close:.4f}\n".encode())
    return digest.hexdigest()[:16]
