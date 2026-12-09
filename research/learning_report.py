"""What the paper account has measured so far: closed-trade results by group.

Read-only. Reads closed paper trades (never dry-run rows) and reports, for the
whole book and for each group, how many trades closed, how often they won, the
average result per trade with a 95% interval, and the dollars made or lost.

    python3 -m research.learning_report
    python3 -m research.learning_report --since 2026-12-10 --no-write
    python3 -m research.learning_report --db /path/to/db --out research/validation

Each group gets one of four readings, decided by these rules and nothing else:

    too few trades to judge   fewer than MIN_TRADES (30) closed trades
    ahead so far              the whole 95% interval of the average result is above zero
    behind so far             the whole interval is below zero
    no clear edge             the interval includes zero

Three cautions that the numbers cannot show for themselves:

* Paper fills are generous. A paper market order fills at the quoted price
  with no slippage and no queue, which flatters options and thinly traded
  names most.
* Many groups are compared at once, so a few will read "ahead" by luck alone.
  A group that reads "ahead" is a candidate for a pre-registered experiment
  (research/experiments/), not a strategy to trade on.
* Trades opened close together on related names move together, so the
  interval is narrower than the true uncertainty.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from research import metrics, telemetry

DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "validation"
MIN_TRADES = 30
ALPHA_GATE_MIN = 70.0
ALPHA_GATE_TIERS = {"tradeable", "high_conviction"}

READINGS = ("too few trades to judge", "ahead so far", "behind so far", "no clear edge")


def load_closed_trades(conn, since: str | None = None) -> list[dict[str, Any]]:
    """Closed paper trades with their idea's source, direction and strategies."""
    sql = """
        SELECT t.*, i.source AS idea_source, i.bias AS idea_bias
        FROM trades t LEFT JOIN alpha_ideas i ON i.id = t.idea_id
        WHERE t.dry_run = 0 AND t.status = 'closed'
          AND t.entry_price IS NOT NULL AND t.entry_price > 0
          AND t.exit_price IS NOT NULL
    """
    params: list[Any] = []
    if since:
        sql += " AND date(t.closed_at) >= date(?)"
        params.append(since)
    sql += " ORDER BY datetime(t.closed_at), t.id"
    rows = [dict(row) for row in conn.execute(sql, params).fetchall()]

    strategies: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT s.idea_id AS idea_id, st.name AS name FROM idea_strategies s "
        "JOIN strategies st ON st.id = s.strategy_id ORDER BY st.name"
    ).fetchall():
        strategies.setdefault(int(row["idea_id"]), []).append(str(row["name"]))

    for row in rows:
        direction = -1.0 if str(row.get("side") or "").lower() == "sell" else 1.0
        entry, exit_price = float(row["entry_price"]), float(row["exit_price"])
        row["return_pct"] = round((exit_price - entry) / entry * direction * 100.0, 4)
        row["pl"] = float(row.get("realized_pl") or 0.0)
        row["strategies"] = strategies.get(int(row["idea_id"]), []) if row.get("idea_id") else []
    return rows


def count_open(conn) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM trades WHERE dry_run = 0 AND status = 'paper_open'").fetchone()
    return int(row["c"] or 0)


# ── grouping keys ────────────────────────────────────────────────────────────

def asset_class(row: dict[str, Any]) -> str:
    kind = str(row.get("asset_type") or "equity").lower()
    return {"equity": "shares", "option": "options", "crypto": "crypto"}.get(kind, kind)


def lane(row: dict[str, Any]) -> str:
    """Alpha-gate verdict at entry, kept apart by asset class.

    An option's result swings ten times as far as a share's, so mixing the two
    in one average would let a handful of option trades decide the comparison.
    """
    composite = row.get("alpha_composite")
    tier = str(row.get("alpha_tier") or "")
    if composite is None:
        verdict = "alpha score not recorded"
    elif float(composite) >= ALPHA_GATE_MIN and tier in ALPHA_GATE_TIERS:
        verdict = "passed the alpha gate"
    else:
        verdict = "below the alpha gate"
    return f"{asset_class(row)}: {verdict}"


def composite_band(row: dict[str, Any]) -> str | None:
    if asset_class(row) != "shares":
        return None
    composite = row.get("alpha_composite")
    if composite is None:
        return "not recorded"
    value = float(composite)
    for floor, label in ((80, "80 and up"), (70, "70 to 80"), (60, "60 to 70"), (50, "50 to 60")):
        if value >= floor:
            return label
    return "under 50"


def direction(row: dict[str, Any]) -> str:
    if asset_class(row) == "options":
        return {"call": "calls", "put": "puts"}.get(str(row.get("option_type") or "").lower(), "options")
    return "short" if str(row.get("side") or "").lower() == "sell" else "long"


def option_style(row: dict[str, Any]) -> str | None:
    if asset_class(row) != "options":
        return None
    dte, strike, spot = row.get("dte"), row.get("strike"), row.get("entry_underlying_price")
    if dte is None:
        length = "expiry not recorded"
    elif int(dte) <= 14:
        length = "2 weeks or less"
    elif int(dte) <= 60:
        length = "3 to 8 weeks"
    else:
        length = "over 8 weeks"
    if not strike or not spot:
        return f"{length}, strike distance not recorded"
    distance = (float(strike) - float(spot)) / float(spot)
    if str(row.get("option_type") or "").lower() == "put":
        distance = -distance
    if distance >= 0.025:
        money = "out of the money"
    elif distance <= -0.025:
        money = "in the money"
    else:
        money = "at the money"
    return f"{length}, {money}"


GROUPINGS: list[tuple[str, str, Callable[[dict[str, Any]], Any]]] = [
    ("asset_class", "Shares, options and crypto", asset_class),
    ("lane", "Did the alpha gate separate winners from losers?", lane),
    ("composite_band", "Alpha composite score at entry (shares only)", composite_band),
    ("direction", "Direction", direction),
    ("option_style", "Option style", option_style),
    ("source", "Where the idea came from", lambda row: row.get("idea_source") or "unknown"),
    ("strategy", "Strategy tag (a trade counts under each of its tags)", lambda row: row.get("strategies") or ["untagged"]),
]


# ── statistics ───────────────────────────────────────────────────────────────

def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    returns = [row["return_pct"] for row in rows]
    wins = sum(1 for value in returns if value > 0)
    mean = metrics.mean_interval(returns)
    if len(rows) < MIN_TRADES:
        reading = READINGS[0]
    elif mean["low"] > 0:
        reading = READINGS[1]
    elif mean["high"] < 0:
        reading = READINGS[2]
    else:
        reading = READINGS[3]
    return {
        "trades": len(rows),
        "wins": wins,
        "win_rate": metrics.wilson_interval(wins, len(rows)),
        "mean_return_pct": mean,
        "total_pl": round(sum(row["pl"] for row in rows), 2),
        "best_pct": round(max(returns), 2) if returns else None,
        "worst_pct": round(min(returns), 2) if returns else None,
        "reading": reading,
    }


def group_by(rows: list[dict[str, Any]], key: Callable[[dict[str, Any]], Any]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        value = key(row)
        if value is None:
            continue
        for label in (value if isinstance(value, list) else [value]):
            groups.setdefault(str(label), []).append(row)
    output = [{"group": label, **summarize(items)} for label, items in groups.items()]
    output.sort(key=lambda item: (-item["trades"], item["group"]))
    return output


def fingerprint(rows: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update(f"{row['id']}|{row['entry_price']}|{row['exit_price']}|{row.get('closed_at')}\n".encode())
    return digest.hexdigest()[:16]


def count_left_out(conn) -> int:
    """Paper trades that ended without a usable result.

    Two kinds: rows the exit pass retired because no broker position stood
    behind them (status ``unreconciled``), and closed rows with no entry or
    exit price. Their outcome is unknown, so they are counted here and kept
    out of every figure below.
    """
    return _left_out(conn)[0]


def _left_out(conn) -> tuple[int, int]:
    """(all result-less paper trades, how many of them are option contracts)."""
    row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(asset_type = 'option'), 0) AS options FROM trades "
        "WHERE dry_run = 0 AND (status = 'unreconciled' OR "
        "(status = 'closed' AND (entry_price IS NULL OR entry_price <= 0 OR exit_price IS NULL)))"
    ).fetchone()
    return int(row["c"] or 0), int(row["options"] or 0)


def build_report(conn, since: str | None = None) -> dict[str, Any]:
    rows = load_closed_trades(conn, since=since)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "since": since,
        "min_trades_to_judge": MIN_TRADES,
        "dataset": {
            "closed_trades": len(rows),
            "open_trades": count_open(conn),
            "left_out_no_result": _left_out(conn)[0],
            "left_out_options": _left_out(conn)[1],
            "first_closed_at": rows[0].get("closed_at") if rows else None,
            "last_closed_at": rows[-1].get("closed_at") if rows else None,
            "fingerprint": fingerprint(rows),
        },
        "overall": summarize(rows) if rows else None,
        "groups": {name: {"title": title, "rows": group_by(rows, key)} for name, title, key in GROUPINGS},
    }


# ── rendering ────────────────────────────────────────────────────────────────

def _interval(iv: dict[str, Any] | None, key: str, scale: float = 1.0, suffix: str = "%") -> str:
    if not iv:
        return "n/a"
    return (f"{iv[key] * scale:+.1f}{suffix} ({iv['low'] * scale:+.1f}{suffix} to "
            f"{iv['high'] * scale:+.1f}{suffix})")


def _row(label: str, stats: dict[str, Any]) -> str:
    win = stats["win_rate"]
    win_text = (f"{win['rate'] * 100:.0f}% ({win['low'] * 100:.0f}% to {win['high'] * 100:.0f}%)"
                if win else "n/a")
    return (f"| {label} | {stats['trades']} | {win_text} | "
            f"{_interval(stats['mean_return_pct'], 'mean')} | ${stats['total_pl']:,.2f} | {stats['reading']} |")


HEADER = ("| Group | Closed trades | Win rate (95% interval) | Average result per trade (95% interval) "
          "| Total profit or loss | Reading |\n|---|---|---|---|---|---|")


def render_markdown(report: dict[str, Any]) -> str:
    data = report["dataset"]
    lines = [
        "# Paper trading results so far",
        "",
        f"Generated {report['generated_at']}"
        + (f", trades closed on or after {report['since']}" if report.get("since") else "") + ".",
        f"{data['closed_trades']} closed paper trades, {data['open_trades']} still open. "
        f"Dataset fingerprint `{data['fingerprint']}`.",
        "",
    ]
    if data.get("left_out_no_result"):
        lines += [
            f"{data['left_out_no_result']} more paper trade(s) ended without a usable result "
            "(no matching position at the broker, or a missing price) and are left out of every figure.",
            "",
        ]
        if data.get("left_out_options"):
            lines += [
                f"Option contracts among them: {data['left_out_options']}. A contract that drops out this way "
                "has most likely expired worthless, so the option figures below are too favourable by about "
                "that many total losses.",
                "",
            ]
    if not report["overall"]:
        lines += ["No paper trade has closed yet, so there is nothing to measure.", ""]
        return "\n".join(lines)
    if data["closed_trades"] < report["min_trades_to_judge"]:
        lines += [f"Fewer than {report['min_trades_to_judge']} trades have closed. "
                  "Every number below is a direction at most, not a result.", ""]
    lines += ["## Whole book", "", HEADER, _row("All closed trades", report["overall"]), ""]
    for name, block in report["groups"].items():
        if not block["rows"]:
            continue
        lines += [f"## {block['title']}", "", HEADER]
        lines += [_row(item["group"], item) for item in block["rows"]]
        lines.append("")
    lines += [
        "## How to read this",
        "",
        f"- A group needs {report['min_trades_to_judge']} closed trades before it gets a reading.",
        "- \"Ahead so far\" means the whole 95% interval of the average result is above zero; "
        "\"behind so far\" means the whole interval is below zero.",
        "- The whole-book average mixes shares, options and crypto, whose swings differ a lot. "
        "Read the dollar total there, and the averages by asset class.",
        "- Paper fills have no slippage, so real results would be worse, most of all for options.",
        "- With this many groups a few will read \"ahead\" by luck. Treat one as a lead to test "
        "with a registered experiment, not as a strategy to trade.",
        "",
    ]
    return "\n".join(lines)


def run(db_path: str | None = None, out_dir: str | Path | None = None,
        since: str | None = None, write: bool = True) -> dict[str, Any]:
    conn = telemetry.connect_readonly(db_path)
    try:
        report = build_report(conn, since=since)
    finally:
        conn.close()
    report["markdown"] = render_markdown(report)
    if write:
        target = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
        target.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        (target / f"learning-{stamp}.md").write_text(report["markdown"], encoding="utf-8")
        (target / f"learning-{stamp}.json").write_text(
            json.dumps({k: v for k, v in report.items() if k != "markdown"}, indent=2, default=str),
            encoding="utf-8")
        report["written_to"] = str(target / f"learning-{stamp}.md")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Closed paper-trade results by group (read-only).")
    parser.add_argument("--db", default=None, help="database path (default: the configured telemetry DB)")
    parser.add_argument("--out", default=None, help="directory for the report files")
    parser.add_argument("--since", default=None, help="only trades closed on or after this date (YYYY-MM-DD)")
    parser.add_argument("--no-write", action="store_true", help="print only; write no files")
    args = parser.parse_args(argv)
    try:
        report = run(db_path=args.db, out_dir=args.out, since=args.since, write=not args.no_write)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(report["markdown"])
    if report.get("written_to"):
        print(f"written to {report['written_to']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
