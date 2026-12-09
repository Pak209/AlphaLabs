"""Daily market series: CSV loading and alignment. Stdlib only.

Accepts the common public CSV layouts without configuration:

- FRED      ``observation_date,SP500``   (missing values are ``.`` or empty)
- Stooq     ``Date,Open,High,Low,Close,Volume``
- Cboe      ``DATE,OPEN,HIGH,LOW,CLOSE`` with ``MM/DD/YYYY`` dates
"""
from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%Y%m%d")


@dataclass(frozen=True)
class Bar:
    """One session: underlying close and volatility-index close."""
    day: date
    close: float
    vol_index: float


def _parse_date(text: str) -> date:
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date: {text!r}")


def load_series(path: str | Path) -> list[tuple[date, float]]:
    """Load ``(day, value)`` pairs sorted by day; rows without a number are skipped.

    The value column is ``close`` when one exists, otherwise the second column.
    """
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    if len(rows) < 2:
        raise ValueError(f"{path}: no data rows")
    header = [h.strip().lower() for h in rows[0]]
    value_col = header.index("close") if "close" in header else 1
    out: dict[date, float] = {}
    for row in rows[1:]:
        if len(row) <= value_col or not row[0].strip():
            continue
        try:
            value = float(row[value_col])
        except ValueError:
            continue                      # FRED writes "." for holidays
        if value > 0:
            out[_parse_date(row[0])] = value
    if not out:
        raise ValueError(f"{path}: no usable rows")
    return sorted(out.items())


def align(underlying: list[tuple[date, float]],
          vol_index: list[tuple[date, float]]) -> list[Bar]:
    """Inner-join the two series on day."""
    vols = dict(vol_index)
    return [Bar(day, close, vols[day]) for day, close in underlying if day in vols]


def fingerprint(bars: list[Bar]) -> str:
    """Short content hash of the aligned dataset, recorded in every report."""
    digest = hashlib.sha256()
    for bar in bars:
        digest.update(f"{bar.day.isoformat()},{bar.close:.4f},{bar.vol_index:.4f}\n".encode())
    return digest.hexdigest()[:16]
