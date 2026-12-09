"""Summary statistics and report rendering for strategy-lab backtests.

Uses the standard interval helpers from research.metrics so strategy reports
compare interval bounds the same way telemetry experiments do.
"""
from __future__ import annotations

from typing import Any

from research import metrics
from research.strategy_lab.long_call import Trade


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 5) if values else None


def summarize(trades: list[Trade]) -> dict[str, Any]:
    """Metric battery for one list of trades (ordered by entry date)."""
    n = len(trades)
    if n == 0:
        return {"n": 0}
    returns = [t.net_multiple - 1.0 for t in trades]

    def share(predicate) -> dict[str, float] | None:
        return metrics.wilson_interval(sum(1 for t in trades if predicate(t)), n)

    streak = longest = 0
    equity = peak = drawdown = 0.0
    for t in trades:
        streak = streak + 1 if t.net_multiple < 1.0 else 0
        longest = max(longest, streak)
        equity += t.proceeds - t.entry_cost
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)

    by_year: dict[str, dict[str, Any]] = {}
    for t in trades:
        year = by_year.setdefault(t.entry_date[:4], {"n": 0, "made_money": 0, "cost": 0.0,
                                                     "proceeds": 0.0})
        year["n"] += 1
        year["made_money"] += 1 if t.net_multiple > 1.0 else 0
        year["cost"] += t.entry_cost
        year["proceeds"] += t.proceeds
    for year in by_year.values():
        year["net_pnl"] = round(year["proceeds"] - year["cost"], 2)
        year["return_on_premium"] = round(year["proceeds"] / year["cost"] - 1.0, 4)
        year["cost"] = round(year["cost"], 2)
        year["proceeds"] = round(year["proceeds"], 2)
    positive_years = sum(1 for y in by_year.values() if y["net_pnl"] > 0)

    total_cost = sum(t.entry_cost for t in trades)
    total_proceeds = sum(t.proceeds for t in trades)
    return {
        "n": n,
        "first_entry": trades[0].entry_date,
        "last_entry": trades[-1].entry_date,
        "expired_worthless": share(lambda t: t.exit_reason == "expired_worthless"),
        "lost_money": share(lambda t: t.net_multiple < 1.0),
        "made_money": share(lambda t: t.net_multiple > 1.0),
        "exit_at_2x_or_more": share(lambda t: t.net_multiple >= 2.0),
        "exit_at_5x_or_more": share(lambda t: t.net_multiple >= 5.0),
        "exit_at_10x_or_more": share(lambda t: t.net_multiple >= 10.0),
        "touched_5x_mark": share(lambda t: t.max_mark_multiple >= 5.0),
        "touched_10x_mark": share(lambda t: t.max_mark_multiple >= 10.0),
        "mean_net_return": metrics.mean_interval(returns),
        "median_net_return": _median(returns),
        "total_cost": round(total_cost, 2),
        "total_proceeds": round(total_proceeds, 2),
        "net_pnl": round(total_proceeds - total_cost, 2),
        "return_on_premium": round(total_proceeds / total_cost - 1.0, 4),
        "longest_losing_streak": longest,
        "max_drawdown_dollars": round(drawdown, 2),
        "avg_entry_cost": round(total_cost / n, 2),
        "avg_strike_distance_pct": _mean([t.otm_pct for t in trades]),
        "avg_delta": _mean([t.delta for t in trades]),
        "avg_move_needed_5x_pct": _mean([t.move_needed_5x_pct for t in trades]),
        "calendar_years": len(by_year),
        "positive_year_share": round(positive_years / len(by_year), 4),
        "by_year": dict(sorted(by_year.items())),
    }


# ── rendering ────────────────────────────────────────────────────────────────

def _pct(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value * 100:.{digits}f}%"


def _rate(interval: dict[str, float] | None) -> str:
    if not interval:
        return "n/a"
    return f"{_pct(interval['rate'])} ({_pct(interval['low'])} to {_pct(interval['high'])})"


def _mean_ci(interval: dict[str, float] | None) -> str:
    if not interval:
        return "n/a"
    return f"{_pct(interval['mean'])} ({_pct(interval['low'])} to {_pct(interval['high'])})"


def render_markdown(report: dict[str, Any]) -> str:
    spec, data = report["spec"], report["dataset"]
    lines = [
        f"# {spec['id']}: {spec['title']}",
        "",
        f"**Verdict: {report['verdict']}** (the runner never applies the decision rule; "
        "a human does).",
        "",
        f"- Hypothesis: {spec['hypothesis']}",
        f"- Decision rule: {spec['decision_rule']}",
        f"- Data: {data['first_day']} to {data['last_day']}, {data['sessions']} sessions, "
        f"fingerprint `{data['fingerprint']}`",
        f"- Code version: `{report['code_version']}`. Generated {report['generated_at']}.",
        "",
        "## Read this first",
        "",
        "- **Entry prices are modeled, not recorded.** Implied vol is the volatility index "
        "times `iv_multiplier`. Win and loss *counts* depend on the model only through which "
        "strike a given premium buys; *average returns* depend on it heavily. Confirm on "
        "recorded option quotes before relying on any average.",
        "- The interval columns use non-overlapping holding periods. Daily entries overlap "
        "and are shown for scale only.",
        "- Intervals are 95%.",
        "",
        "## Sample gates",
        "",
        "| gate | observed | required | passed |",
        "|---|---|---|---|",
    ]
    for name, gate in report["sample_gates"].items():
        lines.append(f"| {name} | {gate['observed']} | {gate['required']} | "
                     f"{'yes' if gate['passed'] else 'NO'} |")

    lines += ["", "## Variants (non-overlapping entries)", "",
              "| variant | trades | avg strike distance | move needed for 5x | lost money | "
              "expired worthless | 5x or more at exit | mean net return per trade | "
              "return on all premium | positive years | longest losing streak |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for variant in report["variants"]:
        s = variant["non_overlapping"]
        if not s.get("n"):
            lines.append(f"| {variant['name']} | 0 | | | | | | | | | |")
            continue
        lines.append(
            f"| {variant['name']} | {s['n']} | {_pct(s['avg_strike_distance_pct'])} | "
            f"{_pct(s['avg_move_needed_5x_pct'])} | {_rate(s['lost_money'])} | "
            f"{_rate(s['expired_worthless'])} | {_rate(s['exit_at_5x_or_more'])} | "
            f"{_mean_ci(s['mean_net_return'])} | {_pct(s['return_on_premium'])} | "
            f"{_pct(s['positive_year_share'], 0)} of {s['calendar_years']} | "
            f"{s['longest_losing_streak']} |")

    lines += ["", "## Variants (every daily entry, overlapping, for scale only)", "",
              "| variant | trades | lost money | 5x or more at exit | touched 5x before expiry "
              "(modeled) | 10x or more at exit | return on all premium |",
              "|---|---|---|---|---|---|---|"]
    for variant in report["variants"]:
        s = variant["all_entries"]
        if not s.get("n"):
            continue
        lines.append(
            f"| {variant['name']} | {s['n']} | {_pct(s['lost_money']['rate'])} | "
            f"{_pct(s['exit_at_5x_or_more']['rate'])} | {_pct(s['touched_5x_mark']['rate'])} | "
            f"{_pct(s['exit_at_10x_or_more']['rate'])} | {_pct(s['return_on_premium'])} |")

    primary = next((v for v in report["variants"] if v["name"] == report["primary"]), None)
    if primary and primary["all_entries"].get("n"):
        lines += ["", f"## Primary variant by year: `{primary['name']}` (every daily entry)", "",
                  "| year | trades | made money | premium spent | returned | net |",
                  "|---|---|---|---|---|---|"]
        for year, row in primary["all_entries"]["by_year"].items():
            lines.append(f"| {year} | {row['n']} | {_pct(row['made_money'] / row['n'])} | "
                         f"${row['cost']:,.0f} | ${row['proceeds']:,.0f} | "
                         f"${row['net_pnl']:,.0f} |")
    lines.append("")
    return "\n".join(lines)
