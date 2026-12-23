"""Download intraday price bars for strategy-lab backtests.

    python3 -m research.strategy_lab.fetch_intraday_bars --symbols QQQ SPY GLD

Writes ``<SYMBOL>_5min.csv`` (regular New York session only) and
``SOURCES.json`` into ``research/strategy_lab/market_cache/intraday/``, which
is gitignored.

This is the one strategy-lab script that needs an account: it reads the
market-data keys from the environment variables ``ALPACA_API_KEY`` and
``ALPACA_SECRET_KEY``, the same ones the app uses. It sends GET requests to
the market-data host only. It cannot place, change or cancel an order: the
trading host is not in this file. The keys are never printed or written.

The consolidated feed (``sip``) is tried first. An account that may not read
it falls back to the single-exchange feed (``iex``), whose highs and lows can
differ by a few cents. ``SOURCES.json`` records which feed was used.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from research.strategy_lab.intraday import (
    SESSION_CLOSE, SESSION_OPEN, load_sessions, new_york_time)

DATA_HOST = "data.alpaca.markets"
DEFAULT_DIR = Path(__file__).resolve().parent / "market_cache" / "intraday"
KEY_ENV, SECRET_ENV = "ALPACA_API_KEY", "ALPACA_SECRET_KEY"
PAGE_LIMIT = 10_000
MAX_PAGES = 400
FEED_REFUSED = (400, 403, 422)
Transport = Callable[[str, dict[str, str]], dict[str, Any]]


class FetchError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def _http_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
    """GET one page as JSON. Waits and retries when rate limited."""
    for attempt in range(6):
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 5:
                time.sleep(10 * (attempt + 1))
                continue
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("message", "")
            except (ValueError, AttributeError, OSError):
                detail = ""
            raise FetchError(exc.code, str(detail)[:200] or exc.reason) from None
    raise FetchError(429, "still rate limited after retries")


def credentials() -> dict[str, str]:
    key, secret = os.getenv(KEY_ENV, "").strip(), os.getenv(SECRET_ENV, "").strip()
    if not key or not secret:
        raise RuntimeError(f"{KEY_ENV} and {SECRET_ENV} must be set in the environment")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "Accept": "application/json"}


ADJUSTMENTS = ("raw", "split", "dividend", "all")


def bars_url(symbol: str, start: date, end: date, bar_minutes: int, feed: str,
             page_token: str | None = None, adjustment: str = "raw") -> str:
    if adjustment not in ADJUSTMENTS:
        raise ValueError(f"adjustment must be one of {ADJUSTMENTS}")
    query = {"timeframe": f"{bar_minutes}Min", "start": f"{start.isoformat()}T00:00:00Z",
             "end": f"{end.isoformat()}T00:00:00Z", "limit": str(PAGE_LIMIT),
             "adjustment": adjustment, "feed": feed, "sort": "asc"}
    if page_token:
        query["page_token"] = page_token
    return (f"https://{DATA_HOST}/v2/stocks/{urllib.parse.quote(symbol.upper(), safe='')}/bars?"
            + urllib.parse.urlencode(query))


def fetch_symbol(symbol: str, start: date, end: date, bar_minutes: int, feed: str,
                 headers: dict[str, str], transport: Transport = _http_get,
                 adjustment: str = "raw") -> list[list[Any]]:
    """Every regular-session bar from ``start`` up to (not including) ``end``."""
    rows: list[list[Any]] = []
    token = None
    for _ in range(MAX_PAGES):
        page = transport(bars_url(symbol, start, end, bar_minutes, feed, token, adjustment),
                         headers)
        for bar in page.get("bars") or []:
            _, minute = new_york_time(bar["t"])
            if SESSION_OPEN <= minute < SESSION_CLOSE:
                rows.append([bar["t"], bar["o"], bar["h"], bar["l"], bar["c"], bar.get("v", 0)])
        token = page.get("next_page_token")
        if not token:
            return rows
    raise RuntimeError(f"{symbol}: more than {MAX_PAGES} pages; narrow the date range")


def fetch(symbols: list[str], start: date, end: date, out_dir: Path = DEFAULT_DIR,
          bar_minutes: int = 5, feed: str = "sip", min_sessions: int = 200,
          transport: Transport = _http_get, skip_failures: bool = False,
          adjustment: str = "raw") -> dict[str, dict[str, Any]]:
    """Fetch each symbol into ``out_dir`` and return the manifest.

    ``adjustment`` is "raw" for work inside one day (prices as they traded)
    and "all" for returns across days, so a split or a dividend between entry
    and exit is not read as a price move. Keep the two kinds of file in
    separate directories: the file name does not say which it is.

    With ``skip_failures`` a symbol that cannot be fetched is recorded under
    ``_failed`` in the manifest (status and message only) and the rest go on.
    """
    headers = credentials()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "SOURCES.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    failed: dict[str, str] = {}
    for symbol in (s.upper() for s in symbols):
        used, note = feed, None
        candidate = out_dir / f"{symbol}_{bar_minutes}min.download"
        try:
            try:
                rows = fetch_symbol(symbol, start, end, bar_minutes, feed, headers, transport,
                                    adjustment)
            except FetchError as exc:
                if feed != "sip" or exc.status not in FEED_REFUSED:
                    raise
                used, note = "iex", f"sip refused with HTTP {exc.status}"
                rows = fetch_symbol(symbol, start, end, bar_minutes, used, headers, transport,
                                    adjustment)
            with open(candidate, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
                writer.writerows(rows)
            sessions = load_sessions(candidate) if rows else []
            if len(sessions) < min_sessions:
                raise RuntimeError(f"{symbol}: only {len(sessions)} sessions from feed {used}")
        except (FetchError, RuntimeError) as exc:
            candidate.unlink(missing_ok=True)
            if not skip_failures:
                raise
            failed[symbol] = str(exc)[:200]
            continue                      # an older file for it, if any, is left as it was
        target = out_dir / f"{symbol}_{bar_minutes}min.csv"
        candidate.replace(target)
        manifest[symbol] = {
            "host": DATA_HOST, "feed": used, "timeframe": f"{bar_minutes}Min",
            "adjustment": adjustment, "requested_start": start.isoformat(),
            "requested_end": end.isoformat(), "rows": len(rows), "sessions": len(sessions),
            "first_day": sessions[0].day.isoformat(), "last_day": sessions[-1].day.isoformat(),
            "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if note:
            manifest[symbol]["feed_note"] = note
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    manifest.pop("_failed", None)
    if failed:
        manifest["_failed"] = failed
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--symbols", nargs="+", default=None,
                        help="default: QQQ SPY GLD, unless --symbols-file is given")
    parser.add_argument("--symbols-file", type=Path, default=None,
                        help="a file with one symbol per line")
    parser.add_argument("--min-sessions", type=int, default=200,
                        help="refuse a symbol with fewer sessions than this")
    parser.add_argument("--adjustment", choices=ADJUSTMENTS, default="raw",
                        help="raw for same-day work; all for returns across days")
    parser.add_argument("--skip-failures", action="store_true",
                        help="record a symbol that cannot be fetched and carry on")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2023, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=None,
                        help="first day NOT fetched; default is today (UTC), so the newest "
                             "bars are a day old")
    parser.add_argument("--feed", choices=("sip", "iex"), default="sip")
    parser.add_argument("--bar-minutes", type=int, default=5)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args(argv)
    end = args.end or datetime.now(timezone.utc).date()
    symbols = list(args.symbols or [])
    if args.symbols_file:
        symbols += [line.strip() for line in args.symbols_file.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
    symbols = list(dict.fromkeys(s.upper() for s in symbols)) or ["QQQ", "SPY", "GLD"]
    manifest = fetch(symbols, args.start, end, args.out_dir, args.bar_minutes, args.feed,
                     min_sessions=args.min_sessions, skip_failures=args.skip_failures,
                     adjustment=args.adjustment)
    failed = manifest.get("_failed", {})
    for symbol in symbols:
        if symbol in failed:
            print(f"{symbol}: FAILED, {failed[symbol]}")
            continue
        info = manifest[symbol]
        print(f"{symbol}: {info['sessions']} sessions, {info['first_day']} to {info['last_day']}, "
              f"feed {info['feed']}" + (f" ({info['feed_note']})" if "feed_note" in info else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
