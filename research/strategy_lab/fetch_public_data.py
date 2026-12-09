"""Download public daily closes for strategy-lab backtests.

    python3 -m research.strategy_lab.fetch_public_data

Writes ``spx.csv`` and ``vix.csv`` plus ``SOURCES.json`` (url, time, sha256,
row count, date range) into ``research/strategy_lab/market_cache/``, which is
gitignored. Plain HTTPS GETs of public files: no API keys, no account, no
broker. Each series has a fallback source; the first that returns usable rows
wins.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from research.strategy_lab.series import load_series

DEFAULT_DIR = Path(__file__).resolve().parent / "market_cache"
SOURCES = {
    "spx": [
        "https://stooq.com/q/d/l/?s=%5Espx&i=d",
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500",
    ],
    "vix": [
        "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=VIXCLS",
    ],
}
MIN_ROWS = 1000


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "strategy-lab/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def fetch(out_dir: Path = DEFAULT_DIR) -> dict[str, dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, dict] = {}
    for name, urls in SOURCES.items():
        errors = []
        for url in urls:
            target = out_dir / f"{name}.csv"
            try:
                body = _download(url)
                candidate = out_dir / f"{name}.download"
                candidate.write_bytes(body)
                rows = load_series(candidate)
                if len(rows) < MIN_ROWS:
                    raise ValueError(f"only {len(rows)} usable rows")
                candidate.replace(target)
            except Exception as exc:                      # try the next source
                errors.append(f"{url}: {exc}")
                continue
            manifest[name] = {
                "url": url, "rows": len(rows),
                "first_day": rows[0][0].isoformat(), "last_day": rows[-1][0].isoformat(),
                "sha256": hashlib.sha256(body).hexdigest(),
                "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            break
        else:
            raise RuntimeError(f"could not fetch {name}:\n  " + "\n  ".join(errors))
    (out_dir / "SOURCES.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args(argv)
    for name, info in fetch(args.out_dir).items():
        print(f"{name}: {info['rows']} rows, {info['first_day']} to {info['last_day']} ({info['url']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
