"""Run an opening-range breakout spec → validation report (markdown + json).

    python3 -m research.strategy_lab.run_orb \\
        research/experiments/EXP-0003-opening-range-breakout.json \\
        --bars-dir research/strategy_lab/market_cache/intraday

Reads one bar file per symbol (``<SYMBOL>_<N>min.csv``) and writes two report
files. No network, no database, no runtime imports.

The spec names a tuning window and a locked window. Without ``--unlock-test``
the bars after the tuning window are dropped as soon as they are loaded, so
nothing in the run can see them. Every variant is scored on the tuning window,
the one with the best Sharpe ratio is chosen, and three overfitting checks are
run. ``--unlock-test`` then scores that same choice on the locked window. Open
the locked window once: a spec changed after it has been read is a new
experiment.

Verdicts: INSUFFICIENT_DATA, TRAIN_ONLY (locked window not opened), or
READY_FOR_REVIEW. The decision rule in the spec is applied by a human.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timezone
from itertools import product
from pathlib import Path
from typing import Any

from research import metrics
from research.strategy_lab import overfit
from research.strategy_lab.intraday import Session, coverage_problem, fingerprint, load_sessions
from research.strategy_lab.opening_range import OrbConfig, OrbTrade, simulate_session

DEFAULT_OUT_DIR = Path(__file__).resolve().parents[1] / "validation"
REQUIRED_SPEC_FIELDS = ("id", "title", "class", "status", "hypothesis", "decision_rule",
                        "sample_gates", "strategy")
GRID_KEYS = ("range_minutes", "target_r", "direction")
PBO_LIMIT = 0.05
REALITY_CHECK_LIMIT = 0.05
DEFLATED_SHARPE_FLOOR = 0.95


# ── spec ─────────────────────────────────────────────────────────────────────

def variant_name(range_minutes: int, target_r: float | None, direction: str) -> str:
    target = "hold" if target_r is None else f"t{target_r:g}"
    return f"r{range_minutes}_{target}_{direction}"


def variant_configs(strategy: dict[str, Any]) -> list[OrbConfig]:
    """Every grid combination, in the order the spec lists the values."""
    grid = strategy["grid"]
    base = {"bar_minutes": strategy.get("bar_minutes", 5), **strategy.get("base", {})}
    return [OrbConfig(name=variant_name(r, t, d), range_minutes=r, target_r=t, direction=d, **base)
            for r, t, d in product(*(grid[key] for key in GRID_KEYS))]


def load_spec(path: Path) -> dict[str, Any]:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = [f for f in REQUIRED_SPEC_FIELDS if f not in spec]
    if missing:
        raise ValueError(f"spec {Path(path).name} is missing required fields: {missing}")
    strategy = spec["strategy"]
    if strategy.get("kind") != "opening_range_breakout":
        raise ValueError(f"unknown strategy kind: {strategy.get('kind')!r}")
    if not strategy.get("symbols"):
        raise ValueError("strategy.symbols needs at least one symbol")
    grid = strategy.get("grid", {})
    if set(grid) != set(GRID_KEYS) or not all(grid[key] for key in GRID_KEYS):
        raise ValueError(f"strategy.grid needs non-empty lists for exactly {GRID_KEYS}")
    names = [cfg.name for cfg in variant_configs(strategy)]
    if len(names) < 2 or len(set(names)) != len(names):
        raise ValueError("strategy.grid must give at least two distinct variants")
    if strategy.get("primary") not in names:
        raise ValueError(f"strategy.primary must be one of {names}")
    if strategy.get("selection") != {"metric": "sharpe", "window": "train"}:
        raise ValueError('strategy.selection must be {"metric": "sharpe", "window": "train"}')
    windows = {}
    for key in ("train", "locked"):
        window = strategy.get(key, {})
        try:
            start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"strategy.{key} needs ISO start and end dates") from exc
        if start > end:
            raise ValueError(f"strategy.{key}: start is after end")
        windows[key] = (start, end)
    if windows["train"][1] >= windows["locked"][0]:
        raise ValueError("the locked window must start after the tuning window ends")
    return spec


# ── per-window computation ───────────────────────────────────────────────────

def daily_series(sessions: list[Session], configs: list[OrbConfig]) -> dict[str, Any]:
    """Score every variant on the same days.

    A day is dropped for all variants when its bars are too thin or any
    variant cannot measure its opening range, so the series stay aligned.
    A day on which a variant does not trade counts as a return of zero.
    """
    days: list[str] = []
    returns: dict[str, list[float]] = {cfg.name: [] for cfg in configs}
    trades: dict[str, dict[str, OrbTrade]] = {cfg.name: {} for cfg in configs}
    dropped: Counter[str] = Counter()
    for session in sessions:
        problem = coverage_problem(session, configs[0].bar_minutes)
        results = []
        if not problem:
            for cfg in configs:
                trade, problem = simulate_session(session, cfg)
                if problem:
                    break
                results.append(trade)
        if problem:
            dropped[problem] += 1
            continue
        day = session.day.isoformat()
        days.append(day)
        for cfg, trade in zip(configs, results):
            returns[cfg.name].append(trade.net_return if trade else 0.0)
            if trade:
                trades[cfg.name][day] = trade
    return {"days": days, "returns": returns, "trades": trades, "dropped": dict(dropped)}


def summarize(days: list[str], returns: list[float], trades: dict[str, OrbTrade],
              position_dollars: float) -> dict[str, Any]:
    """Metric battery for one variant on one window."""
    taken = [trades[day] for day in days if day in trades]
    trade_returns = [t.net_return for t in taken]
    gains = sum(r for r in trade_returns if r > 0)
    losses = -sum(r for r in trade_returns if r < 0)
    equity = peak = drawdown = 0.0
    by_year: dict[str, dict[str, Any]] = {}
    for day, value in zip(days, returns):
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        year = by_year.setdefault(day[:4], {"sessions": 0, "trades": 0, "total_return": 0.0})
        year["sessions"] += 1
        year["trades"] += 1 if day in trades else 0
        year["total_return"] += value
    for year in by_year.values():
        year["total_return"] = round(year["total_return"], 6)
    total = sum(returns)
    return {
        "sessions": len(days),
        "trades": len(taken),
        "long_trades": sum(1 for t in taken if t.side == 1),
        "short_trades": sum(1 for t in taken if t.side == -1),
        "win_rate": metrics.wilson_interval(sum(1 for r in trade_returns if r > 0), len(taken)),
        "mean_trade_return_bps": metrics.mean_interval([r * 1e4 for r in trade_returns]),
        "mean_daily_return_bps": metrics.mean_interval([r * 1e4 for r in returns]),
        "total_return": round(total, 6),
        "dollars_on_position": round(total * position_dollars, 2),
        "sharpe_annual": round(overfit.annualised(overfit.sharpe(returns)), 4),
        "profit_factor": round(gains / losses, 4) if losses > 0 else None,
        "max_drawdown": round(drawdown, 6),
        "exit_reasons": dict(Counter(t.exit_reason for t in taken)),
        "ambiguous_bars": sum(1 for t in taken if t.ambiguous),
        "by_year": by_year,
    }


def overfit_checks(returns: dict[str, list[float]], selected: str,
                   settings: dict[str, Any]) -> dict[str, Any]:
    """The three checks on the tuning window. A check that cannot run says why."""
    per_day = {name: overfit.sharpe(values) for name, values in returns.items()}

    def attempt(fn):
        try:
            return fn()
        except ValueError as exc:
            return {"error": str(exc)}

    pbo = attempt(lambda: overfit.pbo_cscv(returns, blocks=settings.get("pbo_blocks", 16)))
    reality = attempt(lambda: overfit.reality_check(
        returns, resamples=settings.get("reality_check_resamples", 1000),
        mean_block_days=settings.get("reality_check_mean_block_days", 10),
        seed=settings.get("seed", 0)))
    deflated = attempt(lambda: overfit.deflated_sharpe(returns[selected], list(per_day.values())))
    passed = {
        "pbo": None if "error" in pbo else pbo["pbo"] <= PBO_LIMIT,
        "reality_check": None if "error" in reality else reality["p_value"] < REALITY_CHECK_LIMIT,
        "deflated_sharpe": (None if deflated.get("deflated_sharpe") is None
                            else deflated["deflated_sharpe"] >= DEFLATED_SHARPE_FLOOR),
    }
    return {"pbo": pbo, "reality_check": reality, "deflated_sharpe": deflated, "passed": passed,
            "failed": sum(1 for ok in passed.values() if ok is False),
            "could_not_run": sum(1 for ok in passed.values() if ok is None)}


def analyse_symbol(symbol: str, sessions: list[Session], spec: dict[str, Any],
                   unlock: bool) -> dict[str, Any]:
    strategy = spec["strategy"]
    configs = variant_configs(strategy)
    dollars = float(strategy.get("position_dollars", 500))
    train_start, train_end = (date.fromisoformat(strategy["train"][k]) for k in ("start", "end"))
    lock_start, lock_end = (date.fromisoformat(strategy["locked"][k]) for k in ("start", "end"))
    required = spec["sample_gates"]

    tuning = daily_series([s for s in sessions if train_start <= s.day <= train_end], configs)
    train_variants = [{"name": cfg.name,
                       **summarize(tuning["days"], tuning["returns"][cfg.name],
                                   tuning["trades"][cfg.name], dollars)} for cfg in configs]
    gates = {"min_train_sessions": {"observed": len(tuning["days"]),
                                    "required": required.get("min_train_sessions", 0)}}
    out: dict[str, Any] = {"symbol": symbol, "train": {
        "sessions": len(tuning["days"]), "dropped_sessions": tuning["dropped"],
        "variants": train_variants, "selected": None, "overfit": None}, "locked": None}

    selected = None
    if tuning["days"]:
        per_day = {cfg.name: overfit.sharpe(tuning["returns"][cfg.name]) for cfg in configs}
        selected = max(per_day, key=per_day.__getitem__)          # ties: first in grid order
        out["train"]["selected"] = selected
        out["train"]["overfit"] = overfit_checks(tuning["returns"], selected,
                                                 strategy.get("overfit_checks", {}))

    if unlock and selected:
        locked_sessions = [s for s in sessions if lock_start <= s.day <= lock_end]
        held = daily_series(locked_sessions, configs)
        stats = {cfg.name: summarize(held["days"], held["returns"][cfg.name],
                                     held["trades"][cfg.name], dollars) for cfg in configs}
        chosen = stats[selected]
        stress_bps = float(strategy.get("stress_slippage_bps_per_side", 3.0))
        stress_cfg = replace(next(c for c in configs if c.name == selected),
                             slippage_bps_per_side=stress_bps)
        stressed = daily_series(locked_sessions, [stress_cfg])
        stress = summarize(stressed["days"], stressed["returns"][selected],
                           stressed["trades"][selected], dollars)
        interval = chosen["mean_daily_return_bps"]
        years = chosen["by_year"]
        out["locked"] = {
            "sessions": len(held["days"]), "dropped_sessions": held["dropped"],
            "selected": {"name": selected, **chosen},
            "primary": {"name": strategy["primary"], **stats[strategy["primary"]]},
            "selected_at_stress_cost": {"slippage_bps_per_side": stress_bps, **stress},
            "beaten_by_on_sharpe": sum(1 for s in stats.values()
                                       if s["sharpe_annual"] > chosen["sharpe_annual"]),
            "beaten_by_on_total_return": sum(1 for s in stats.values()
                                             if s["total_return"] > chosen["total_return"]),
            "variants": [{"name": name, "trades": s["trades"], "total_return": s["total_return"],
                          "sharpe_annual": s["sharpe_annual"]} for name, s in stats.items()],
            "decision_inputs": [
                {"condition": "95% interval of mean net return per day is above zero",
                 "observed": (f"{interval['low']:.2f} to {interval['high']:.2f} bps per day"
                              if interval else "no days"),
                 "met": bool(interval and interval["low"] > 0)},
                {"condition": "every calendar year in the locked window is positive",
                 "observed": ", ".join(f"{y}: {row['total_return'] * 100:.2f}%"
                                       for y, row in years.items()) or "no days",
                 "met": bool(years) and all(row["total_return"] > 0 for row in years.values())},
                {"condition": f"still positive at {stress_bps:g} bps per side",
                 "observed": f"{stress['total_return'] * 100:.2f}%",
                 "met": stress["total_return"] > 0},
            ],
        }
        gates["min_locked_sessions"] = {"observed": len(held["days"]),
                                        "required": required.get("min_locked_sessions", 0)}
        gates["min_locked_trades"] = {"observed": chosen["trades"],
                                      "required": required.get("min_locked_trades", 0)}
    for gate in gates.values():
        gate["passed"] = gate["observed"] >= gate["required"]
    out["sample_gates"] = gates
    out["verdict"] = ("INSUFFICIENT_DATA" if not all(g["passed"] for g in gates.values())
                      else "READY_FOR_REVIEW" if unlock else "TRAIN_ONLY")
    return out


# ── runner ───────────────────────────────────────────────────────────────────

def _code_version() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=5, cwd=Path(__file__).resolve().parent)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _feed_note(bars_dir: Path, symbol: str) -> dict[str, Any]:
    try:
        entry = json.loads((bars_dir / "SOURCES.json").read_text(encoding="utf-8"))[symbol]
    except (OSError, ValueError, KeyError):
        return {}
    return {key: entry[key] for key in ("feed", "feed_note", "fetched_at") if key in entry}


def run(spec_path: Path, bars_dir: Path, out_dir: Path | None = None, unlock_test: bool = False,
        write: bool = True) -> dict[str, Any]:
    spec = load_spec(spec_path)
    strategy = spec["strategy"]
    bar_minutes = strategy.get("bar_minutes", 5)
    last_day = date.fromisoformat(strategy["locked" if unlock_test else "train"]["end"])
    first_day = date.fromisoformat(strategy["train"]["start"])

    symbols = []
    for symbol in strategy["symbols"]:
        csv_path = Path(bars_dir) / f"{symbol}_{bar_minutes}min.csv"
        # The cut happens here, before anything is computed: with the locked
        # window closed, its bars never reach the strategy code.
        sessions = [s for s in load_sessions(csv_path) if first_day <= s.day <= last_day]
        result = analyse_symbol(symbol, sessions, spec, unlock_test)
        result["dataset"] = {
            "file": csv_path.name, "sessions_read": len(sessions),
            "first_day": sessions[0].day.isoformat() if sessions else None,
            "last_day": sessions[-1].day.isoformat() if sessions else None,
            "fingerprint": fingerprint(sessions), **_feed_note(Path(bars_dir), symbol)}
        symbols.append(result)

    verdicts = {s["verdict"] for s in symbols}
    result = {
        "spec": {k: spec[k] for k in ("id", "title", "class", "status", "hypothesis",
                                      "decision_rule")},
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_version": _code_version(),
        "windows": {"train": strategy["train"], "locked": strategy["locked"],
                    "locked_opened": unlock_test},
        "variants_per_symbol": len(variant_configs(strategy)),
        "costs": {"slippage_bps_per_side": variant_configs(strategy)[0].slippage_bps_per_side,
                  "position_dollars": float(strategy.get("position_dollars", 500))},
        "primary": strategy["primary"],
        "verdict": ("INSUFFICIENT_DATA" if "INSUFFICIENT_DATA" in verdicts
                    else "READY_FOR_REVIEW" if unlock_test else "TRAIN_ONLY"),
        "symbols": symbols,
    }
    if write:
        out = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stem = out / f"{spec['id']}-{'locked' if unlock_test else 'train'}-{stamp}"
        Path(f"{stem}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        Path(f"{stem}.md").write_text(render_markdown(result), encoding="utf-8")
        result["report_paths"] = [f"{stem}.md", f"{stem}.json"]
    return result


# ── report ───────────────────────────────────────────────────────────────────

def _pct(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value * 100:.{digits}f}%"


def _bps(interval: dict[str, float] | None) -> str:
    if not interval:
        return "n/a"
    return f"{interval['mean']:.1f} ({interval['low']:.1f} to {interval['high']:.1f})"


def _dollars(value: float) -> str:
    return f"{'-' if value < 0 else ''}${abs(value):,.0f}"


def _yes(value: bool | None) -> str:
    return "could not run" if value is None else "yes" if value else "NO"


def _variant_row(row: dict[str, Any]) -> str:
    win = row["win_rate"]
    return (f"| {row['name']} | {row['trades']} | {_pct(win['rate'], 0) if win else 'n/a'} | "
            f"{_bps(row['mean_trade_return_bps'])} | {_pct(row['total_return'])} | "
            f"{_dollars(row['dollars_on_position'])} | {row['sharpe_annual']:.2f} | "
            f"{row['profit_factor'] if row['profit_factor'] is not None else 'n/a'} | "
            f"{_pct(row['max_drawdown'])} |")


VARIANT_HEADER = ["| variant | trades | won | mean per trade, bps (95% interval) | total return | "
                  "$ per position size | Sharpe (annual) | profit factor | worst drawdown |",
                  "|---|---|---|---|---|---|---|---|---|"]


def render_markdown(report: dict[str, Any]) -> str:
    spec, windows, costs = report["spec"], report["windows"], report["costs"]
    opened = windows["locked_opened"]
    lines = [
        f"# {spec['id']}: {spec['title']}",
        "",
        f"**Verdict: {report['verdict']}** (the runner never applies the decision rule; "
        "a human does).",
        "",
        f"- Hypothesis: {spec['hypothesis']}",
        f"- Decision rule: {spec['decision_rule']}",
        f"- Tuning window: {windows['train']['start']} to {windows['train']['end']}. "
        f"Locked window: {windows['locked']['start']} to {windows['locked']['end']} "
        f"({'opened in this run' if opened else 'NOT opened in this run'}).",
        f"- Code version: `{report['code_version']}`. Generated {report['generated_at']}.",
        "",
        "## Read this first",
        "",
        "- Returns are a share of the money in each trade, with no leverage. \"Total return\" "
        "adds up every trade. \"$ per position size\" is what that total comes to with "
        f"${costs['position_dollars']:,.0f} in every trade.",
        f"- {report['variants_per_symbol']} variants were tried per symbol. The one with the "
        "best Sharpe ratio on the tuning window is chosen, using that window only.",
        "- Price bars hide the order of prices inside them. Every case that depends on the "
        "order is counted against the strategy.",
        f"- Costs: {costs['slippage_bps_per_side']:g} bps (hundredths of a percent) per side on "
        "entries, stops and timed exits. No commission.",
        "- Intervals are 95%.",
        "",
        "## Summary",
        "",
        "| symbol | verdict | chosen on tuning window | tuning total return | tuning Sharpe | "
        "checks failed (of 3) | locked total return | locked Sharpe | beaten on locked data by |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    others = report["variants_per_symbol"] - 1
    for sym in report["symbols"]:
        train, locked = sym["train"], sym["locked"]
        chosen = next((v for v in train["variants"] if v["name"] == train["selected"]), None)
        cells = [sym["symbol"], sym["verdict"], train["selected"] or "n/a",
                 _pct(chosen["total_return"]) if chosen else "n/a",
                 f"{chosen['sharpe_annual']:.2f}" if chosen else "n/a",
                 str(train["overfit"]["failed"]) if train["overfit"] else "n/a"]
        if locked:
            cells += [_pct(locked["selected"]["total_return"]),
                      f"{locked['selected']['sharpe_annual']:.2f}",
                      f"{locked['beaten_by_on_sharpe']} of {others}"]
        else:
            cells += ["not opened"] * 3
        lines.append("| " + " | ".join(cells) + " |")

    for sym in report["symbols"]:
        train, locked, data = sym["train"], sym["locked"], sym["dataset"]
        lines += ["", f"## {sym['symbol']}", "",
                  f"- Data: `{data['file']}`, {data['first_day']} to {data['last_day']}, "
                  f"{data['sessions_read']} sessions read, fingerprint `{data['fingerprint']}`"
                  + (f", feed `{data['feed']}`" if data.get("feed") else "") + ".",
                  f"- Tuning window: {train['sessions']} sessions used"
                  + (f", dropped {train['dropped_sessions']}" if train["dropped_sessions"] else "")
                  + "."]
        lines += ["", "| gate | observed | required | passed |", "|---|---|---|---|"]
        for name, gate in sym["sample_gates"].items():
            lines.append(f"| {name} | {gate['observed']} | {gate['required']} | "
                         f"{'yes' if gate['passed'] else 'NO'} |")

        lines += ["", "### Tuning window: every variant", "", *VARIANT_HEADER]
        lines += [_variant_row(row) for row in train["variants"]]

        checks = train["overfit"]
        if checks:
            pbo, real, defl = checks["pbo"], checks["reality_check"], checks["deflated_sharpe"]
            lines += ["", f"### Overfitting checks on the tuning window (chosen: "
                          f"`{train['selected']}`)", "",
                      "| check | result | passes when | passed |", "|---|---|---|---|"]
            lines.append(
                "| Probability of backtest overfitting | "
                + (pbo["error"] if "error" in pbo else
                   f"{_pct(pbo['pbo'], 1)} of {pbo['splits']:,} splits put the best variant in "
                   f"the worse half on unseen blocks")
                + f" | {_pct(PBO_LIMIT, 0)} or less | {_yes(checks['passed']['pbo'])} |")
            lines.append(
                "| Reality check against holding cash | "
                + (real["error"] if "error" in real else
                   f"p = {real['p_value']:.3f}. Best variant made "
                   f"{_pct(real['best_total_return'])}; luck alone reaches "
                   f"{_pct(real['luck_best_total_return_p95'])} one time in twenty")
                + f" | p under {REALITY_CHECK_LIMIT} | {_yes(checks['passed']['reality_check'])} |")
            lines.append(
                "| Deflated Sharpe ratio | "
                + (defl["error"] if "error" in defl else
                   f"{defl['deflated_sharpe']}. Chosen Sharpe {defl['sharpe_annual']:.2f}; "
                   f"{defl['trials']} tries with no edge would be expected to show "
                   f"{defl['expected_best_by_luck_annual']:.2f}")
                + f" | {DEFLATED_SHARPE_FLOOR} or more | {_yes(checks['passed']['deflated_sharpe'])} |")

        if not locked:
            lines += ["", "### Locked window", "", "Not opened in this run."]
            continue
        lines += ["", f"### Locked window ({locked['sessions']} sessions used"
                      + (f", dropped {locked['dropped_sessions']}" if locked["dropped_sessions"] else "")
                      + ")", "", *VARIANT_HEADER,
                  _variant_row({**locked["selected"],
                                "name": f"chosen: {locked['selected']['name']}"}),
                  _variant_row({**locked["primary"],
                                "name": f"fixed reference: {locked['primary']['name']}"}),
                  _variant_row({**locked["selected_at_stress_cost"],
                                "name": f"chosen at {locked['selected_at_stress_cost']['slippage_bps_per_side']:g} "
                                        "bps per side"}),
                  "",
                  f"On the locked window the chosen variant is beaten by "
                  f"{locked['beaten_by_on_sharpe']} of the other "
                  f"{report['variants_per_symbol'] - 1} variants on Sharpe and by "
                  f"{locked['beaten_by_on_total_return']} on total return.",
                  "", "| decision rule input | observed | met |", "|---|---|---|"]
        for item in locked["decision_inputs"]:
            lines.append(f"| {item['condition']} | {item['observed']} | "
                         f"{'yes' if item['met'] else 'NO'} |")
        lines += ["", "| locked window, every variant | trades | total return | Sharpe (annual) |",
                  "|---|---|---|---|"]
        lines += [f"| {v['name']} | {v['trades']} | {_pct(v['total_return'])} | "
                  f"{v['sharpe_annual']:.2f} |" for v in locked["variants"]]
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("spec", type=Path)
    parser.add_argument("--bars-dir", type=Path, required=True,
                        help="directory holding <SYMBOL>_<N>min.csv files")
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--unlock-test", action="store_true",
                        help="also score the chosen variant on the locked window (do this once)")
    args = parser.parse_args(argv)
    result = run(args.spec, args.bars_dir, args.out_dir, args.unlock_test)
    print(f"{result['spec']['id']}: {result['verdict']}")
    for sym in result["symbols"]:
        print(f"  {sym['symbol']}: {sym['verdict']}, chosen {sym['train']['selected']}")
    for path in result.get("report_paths", []):
        print(f"  {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
