"""Does the alpha score predict what a stock does next? Spec → report (md + json).

    python3 -m research.run_score_test SPEC --list-symbols
    python3 -m research.run_score_test SPEC --bars-dir DIR
    python3 -m research.run_score_test SPEC --bars-dir DIR --unlock-test

Read-only. It reads the scored decisions from the telemetry database (opened
read-only) and 5-minute price bars from files, and writes two report files.
It places no orders and changes no setting.

Every scored stock idea is followed from the moment it was decided: entry at
the next 5-minute bar, exit at the close some sessions later, measured against
the market over the same clock times and signed by the direction the idea
called. Three questions are then asked of each window, one day at a time:

1. Do higher scores go with better results? (daily rank correlation)
2. Do ideas that pass the alpha gate do better than those that do not?
3. Do the ideas beat the market at all, whatever their score?

Without ``--unlock-test`` no result is computed into the report: it shows only
how much usable data there is, so the plumbing can be checked first. Open the
results once. A spec changed after they have been read is a new experiment.

Verdicts: INSUFFICIENT_DATA, COVERAGE_ONLY, or READY_FOR_REVIEW. The decision
rule in the spec is applied by a human.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from research import metrics, telemetry
from research.strategy_lab.forward_returns import PriceBook, forward_excess
from research.strategy_lab.intraday import fingerprint, load_sessions, new_york_time

DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "validation"
REQUIRED_SPEC_FIELDS = ("id", "title", "class", "status", "hypothesis", "decision_rule",
                        "sample_gates", "score_test")
SIDES = {"bullish": 1, "bearish": -1}
EXTREME_RESULT_PCT = 40.0     # a result this large is counted, as a prompt to check for bad data


# ── spec ─────────────────────────────────────────────────────────────────────

def load_spec(path: Path) -> dict[str, Any]:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = [f for f in REQUIRED_SPEC_FIELDS if f not in spec]
    if missing:
        raise ValueError(f"spec {Path(path).name} is missing required fields: {missing}")
    test = spec["score_test"]
    for key in ("score_key", "gate", "benchmark", "horizons_sessions",
                "primary_horizon_sessions", "windows"):
        if key not in test:
            raise ValueError(f"score_test.{key} is required")
    horizons = test["horizons_sessions"]
    if (not horizons or any(not isinstance(h, int) or h < 0 for h in horizons)
            or len(set(horizons)) != len(horizons)):
        raise ValueError("score_test.horizons_sessions must be distinct whole numbers, 0 or more")
    if test["primary_horizon_sessions"] not in horizons:
        raise ValueError("score_test.primary_horizon_sessions must be one of the horizons")
    if test.get("primary_window") not in test["windows"]:
        raise ValueError("score_test.primary_window must name one of the windows")
    spans = []
    for name, window in test["windows"].items():
        try:
            start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"score_test.windows.{name} needs ISO start and end dates") from exc
        if start > end:
            raise ValueError(f"score_test.windows.{name}: start is after end")
        spans.append((start, end, name))
    spans.sort()
    for (_, end, a), (start, _, b) in zip(spans, spans[1:]):
        if start <= end:
            raise ValueError(f"score_test.windows {a} and {b} overlap")
    return spec


def _windows(test: dict[str, Any]) -> dict[str, tuple[date, date]]:
    return {name: (date.fromisoformat(w["start"]), date.fromisoformat(w["end"]))
            for name, w in test["windows"].items()}


def passes_gate(row: dict[str, Any], gate: dict[str, Any]) -> bool:
    return (row["composite_score"] >= float(gate["min_composite"])
            and row["tier"] in set(gate["tiers"]))


# ── population ───────────────────────────────────────────────────────────────

def load_population(conn, test: dict[str, Any]) -> tuple[list[dict[str, Any]], Counter]:
    """Scored stock ideas with a direction, each tagged with its window.

    The window is decided by the New York date of the decision.
    """
    windows = _windows(test)
    first = min(start for start, _ in windows.values())
    last = max(end for _, end in windows.values())
    frame = telemetry.load_scored_decisions(
        conn, since=(first - timedelta(days=1)).isoformat(),
        until=(last + timedelta(days=2)).isoformat())
    dropped: Counter[str] = Counter()
    rows = []
    for row in frame:
        day, _ = new_york_time(row["decided_at"])
        window = next((name for name, (start, end) in windows.items() if start <= day <= end), None)
        if window is None:
            continue
        ticker = str(row["ticker"] or "").strip().upper()
        if str(row["asset_type"] or "equity").lower() != "equity" or "/" in ticker or not ticker:
            dropped["not_a_stock"] += 1
            continue
        side = SIDES.get(str(row["bias"] or "").lower())
        if side is None:
            dropped["no_direction"] += 1
            continue
        rows.append({**row, "ticker": ticker, "side": side, "window": window,
                     "decision_day": day.isoformat()})
    return rows, dropped


def symbols_needed(rows: list[dict[str, Any]], test: dict[str, Any]) -> list[str]:
    return sorted({row["ticker"] for row in rows} | {test["benchmark"].upper()})


def price_adjustments(bars_dir: Path, symbols: list[str]) -> dict[str, int]:
    """How the price files were adjusted, as the downloader recorded it."""
    try:
        manifest = json.loads((Path(bars_dir) / "SOURCES.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    return dict(Counter(str((manifest.get(s) or {}).get("adjustment", "not recorded"))
                        for s in symbols))


def load_books(bars_dir: Path, symbols: list[str], bar_minutes: int
               ) -> tuple[dict[str, PriceBook], list[str], dict[str, str]]:
    books: dict[str, PriceBook] = {}
    missing: list[str] = []
    prints: dict[str, str] = {}
    for symbol in symbols:
        path = Path(bars_dir) / f"{symbol}_{bar_minutes}min.csv"
        try:
            sessions = load_sessions(path)
        except (OSError, ValueError):
            missing.append(symbol)
            continue
        books[symbol] = PriceBook(sessions)
        prints[symbol] = fingerprint(sessions)
    return books, missing, prints


def label(rows: list[dict[str, Any]], books: dict[str, PriceBook], benchmark: PriceBook,
          horizons: list[int], reveal: bool) -> tuple[list[dict[str, Any]], Counter]:
    """Attach forward results and keep one observation per stock, day and direction.

    Ideas are taken in the order they were decided, so the first one on a
    stock in a day is the one kept: repeats of the same call later that day
    are the same bet, not new evidence.

    With ``reveal`` off, a result that exists is stored as 0.0: the caller can
    count how many there are, and no real result is held anywhere.
    """
    dropped: Counter[str] = Counter()
    seen: set[tuple[str, str, int]] = set()
    out = []
    for row in rows:
        book = books.get(row["ticker"])
        if book is None:
            dropped["no_price_file"] += 1
            continue
        entry = book.entry_after(row["decided_at"])
        if entry is None:
            dropped["no_bar_after_decision"] += 1
            continue
        key = (row["ticker"], entry.day.isoformat(), row["side"])
        if key in seen:
            dropped["repeat_same_stock_day_direction"] += 1
            continue
        seen.add(key)
        results = {}
        for horizon in horizons:
            result = forward_excess(book, benchmark, row["decided_at"], row["side"], horizon)
            results[horizon] = (None if result is None
                                else result["excess_pct"] if reveal else 0.0)
        out.append({**row, "entry_day": entry.day.isoformat(), "excess": results})
    return out, dropped


# ── statistics ───────────────────────────────────────────────────────────────

def _by_day(observations: list[dict[str, Any]], horizon: int) -> dict[str, list[dict[str, Any]]]:
    days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in observations:
        if row["excess"][horizon] is not None:
            days[row["entry_day"]].append(row)
    return dict(sorted(days.items()))


def daily_rank_correlation(days: dict[str, list[dict[str, Any]]], horizon: int, score_key: str,
                           min_ideas: int) -> dict[str, float]:
    """Per day: rank correlation between the score and the forward result."""
    out = {}
    for day, rows in days.items():
        scored = [r for r in rows if r.get(score_key) is not None]
        if len(scored) < min_ideas:
            continue
        value = metrics.spearman([float(r[score_key]) for r in scored],
                                 [r["excess"][horizon] for r in scored])
        if value is not None:               # None: every score, or every result, was the same
            out[day] = value
    return out


def _series_summary(series: dict[str, float], lag: int) -> dict[str, Any]:
    values = list(series.values())
    return {
        "days": len(values),
        "interval": metrics.overlap_mean_interval(values, lag),
        "plain_interval": metrics.mean_interval(values),
        "share_of_days_positive": (round(sum(1 for v in values if v > 0) / len(values), 4)
                                   if values else None),
    }


def _reading(interval: dict[str, float] | None, answerable: bool) -> str:
    if not answerable or not interval or interval["low"] is None:
        return "too few days to judge"
    if interval["low"] > 0:
        return "positive"
    if interval["high"] < 0:
        return "negative"
    return "no clear relation"


def analyse(observations: list[dict[str, Any]], horizon: int, test: dict[str, Any],
            exploratory: bool) -> dict[str, Any]:
    # Results that share sessions are not separate evidence: allow for days up
    # to one horizon apart moving together (at least one day, for safety).
    lag = max(1, horizon)
    gate = test["gate"]
    min_ideas = int(test.get("min_ideas_per_day", 5))
    min_group = int(test.get("min_per_gate_group_per_day", 2))
    min_days = int(test.get("min_days_per_question", 20))
    days = _by_day(observations, horizon)
    labeled = [row for rows in days.values() for row in rows]

    correlation = daily_rank_correlation(days, horizon, test["score_key"], min_ideas)
    q1 = _series_summary(correlation, lag)
    q1["reading"] = _reading(q1["interval"], q1["days"] >= min_days)

    spread: dict[str, float] = {}
    for day, rows in days.items():
        passed = [r["excess"][horizon] for r in rows if passes_gate(r, gate)]
        failed = [r["excess"][horizon] for r in rows if not passes_gate(r, gate)]
        if len(passed) >= min_group and len(failed) >= min_group:
            spread[day] = sum(passed) / len(passed) - sum(failed) / len(failed)
    q2 = _series_summary(spread, lag)
    q2["reading"] = _reading(q2["interval"], q2["days"] >= min_days)
    for name, keep in (("passed_gate", True), ("below_gate", False)):
        group = [r["excess"][horizon] for r in labeled if passes_gate(r, gate) is keep]
        q2[name] = {"ideas": len(group), "mean_excess_pct": metrics.mean_interval(group),
                    "beat_market": metrics.wilson_interval(sum(1 for v in group if v > 0), len(group))}

    daily_mean = {day: sum(r["excess"][horizon] for r in rows) / len(rows)
                  for day, rows in days.items()}
    q3 = _series_summary(daily_mean, lag)
    q3["reading"] = _reading(q3["interval"], q3["days"] >= min_days)
    q3["beat_market"] = metrics.wilson_interval(
        sum(1 for r in labeled if r["excess"][horizon] > 0), len(labeled))

    edges = [float("-inf"), *[float(b) for b in test.get("bands", [50, 60, 70, 80])], float("inf")]
    bands = []
    for low, high in zip(edges, edges[1:]):
        group = [r["excess"][horizon] for r in labeled if low <= r["composite_score"] < high]
        name = (f"under {high:g}" if low == float("-inf") else f"{low:g} and up"
                if high == float("inf") else f"{low:g} to {high:g}")
        bands.append({"band": name, "ideas": len(group),
                      "mean_excess_pct": metrics.mean_interval(group),
                      "beat_market": metrics.wilson_interval(sum(1 for v in group if v > 0),
                                                             len(group))})

    by_month: dict[str, list[float]] = defaultdict(list)
    for day, value in correlation.items():
        by_month[day[:7]].append(value)
    out: dict[str, Any] = {
        "horizon_sessions": horizon,
        "ideas": len(labeled), "days": len(days),
        "extreme_results": sum(1 for r in labeled
                               if abs(r["excess"][horizon]) > EXTREME_RESULT_PCT),
        "tickers": len({r["ticker"] for r in labeled}),
        "score_ranks_results": q1,
        "gate_spread_pct": q2,
        "all_ideas_excess_pct": q3,
        "bands": bands,
        "pooled_rank_correlation": metrics.spearman(
            [r["composite_score"] for r in labeled], [r["excess"][horizon] for r in labeled]),
        "rank_correlation_by_month": {month: {"days": len(v), "mean": round(sum(v) / len(v), 4)}
                                      for month, v in sorted(by_month.items())},
    }
    if exploratory:
        parts = {}
        for key in test.get("exploratory_scores", []):
            series = daily_rank_correlation(days, horizon, key, min_ideas)
            summary = _series_summary(series, lag)
            summary["reading"] = _reading(summary["interval"], summary["days"] >= min_days)
            parts[key] = summary
        out["exploratory_scores"] = parts
    return out


def coverage(population: list[dict[str, Any]], observations: list[dict[str, Any]],
             horizons: list[int], test: dict[str, Any]) -> dict[str, Any]:
    """How much usable data there is. Counts only: no result appears here."""
    min_ideas = int(test.get("min_ideas_per_day", 5))
    primary = test["primary_horizon_sessions"]
    days = _by_day(observations, primary)
    return {
        "scored_ideas": len(population),
        "observations": len(observations),
        "tickers": len({r["ticker"] for r in observations}),
        "passed_gate": sum(1 for r in observations if passes_gate(r, test["gate"])),
        "bullish": sum(1 for r in observations if r["side"] == 1),
        "bearish": sum(1 for r in observations if r["side"] == -1),
        "with_result_by_horizon": {str(h): sum(1 for r in observations if r["excess"][h] is not None)
                                   for h in horizons},
        "days_at_primary_horizon": len(days),
        "days_with_enough_ideas": sum(1 for rows in days.values() if len(rows) >= min_ideas),
        "first_entry_day": min((r["entry_day"] for r in observations), default=None),
        "last_entry_day": max((r["entry_day"] for r in observations), default=None),
    }


# ── runner ───────────────────────────────────────────────────────────────────

def _code_version() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=5, cwd=Path(__file__).resolve().parent)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def run(spec_path: Path, bars_dir: Path, db_path: str | None = None, out_dir: Path | None = None,
        unlock_test: bool = False, write: bool = True) -> dict[str, Any]:
    spec = load_spec(spec_path)
    test = spec["score_test"]
    horizons = list(test["horizons_sessions"])
    primary_h = test["primary_horizon_sessions"]
    bar_minutes = int(test.get("bar_minutes", 5))
    with closing(telemetry.connect_readonly(db_path)) as conn:
        population, dropped = load_population(conn, test)
    symbols = symbols_needed(population, test)
    books, missing, prints = load_books(Path(bars_dir), symbols, bar_minutes)
    benchmark = books.get(test["benchmark"].upper())
    if benchmark is None:
        raise ValueError(f"no price file for the benchmark {test['benchmark']}")
    observations, label_dropped = label(population, books, benchmark, horizons,
                                        reveal=unlock_test)
    dropped.update(label_dropped)

    windows: dict[str, Any] = {}
    for name, span in test["windows"].items():
        pop = [r for r in population if r["window"] == name]
        obs = [r for r in observations if r["window"] == name]
        entry = {"start": span["start"], "end": span["end"], "note": span.get("note", ""),
                 "coverage": coverage(pop, obs, horizons, test), "results": None}
        if unlock_test:
            entry["results"] = {str(h): analyse(obs, h, test, exploratory=(h == primary_h))
                                for h in horizons}
        windows[name] = entry

    primary_cov = windows[test["primary_window"]]["coverage"]
    required = spec["sample_gates"]
    gates = {
        "min_observations": {
            "observed": primary_cov["with_result_by_horizon"][str(primary_h)],
            "required": required.get("min_observations", 0)},
        "min_days_with_enough_ideas": {
            "observed": primary_cov["days_with_enough_ideas"],
            "required": required.get("min_days_with_enough_ideas", 0)},
    }
    for gate in gates.values():
        gate["passed"] = gate["observed"] >= gate["required"]
    digest = "".join(prints[s] for s in sorted(prints))
    result = {
        "spec": {k: spec[k] for k in ("id", "title", "class", "status", "hypothesis",
                                      "decision_rule")},
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_version": _code_version(),
        "results_opened": unlock_test,
        "settings": {k: test[k] for k in ("score_key", "gate", "benchmark", "horizons_sessions",
                                          "primary_horizon_sessions", "primary_window")},
        "dataset": {"price_files": len(books), "symbols_without_price_file": missing,
                    "price_fingerprint": hashlib.sha256(digest.encode()).hexdigest()[:16],
                    "price_adjustment": price_adjustments(Path(bars_dir), sorted(books)),
                    "dropped": dict(dropped)},
        "sample_gates": gates,
        "verdict": ("INSUFFICIENT_DATA" if not all(g["passed"] for g in gates.values())
                    else "READY_FOR_REVIEW" if unlock_test else "COVERAGE_ONLY"),
        "windows": windows,
    }
    if write:
        out = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stem = out / f"{spec['id']}-{'results' if unlock_test else 'coverage'}-{stamp}"
        Path(f"{stem}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        Path(f"{stem}.md").write_text(render_markdown(result), encoding="utf-8")
        result["report_paths"] = [f"{stem}.md", f"{stem}.json"]
    return result


# ── report ───────────────────────────────────────────────────────────────────

def _iv(interval: dict[str, float] | None, digits: int = 3, unit: str = "") -> str:
    if not interval:
        return "n/a"
    if interval["low"] is None:
        return f"{interval['mean']:+.{digits}f}{unit} (too few days for an interval)"
    return (f"{interval['mean']:+.{digits}f}{unit} "
            f"({interval['low']:+.{digits}f} to {interval['high']:+.{digits}f})")


def _rate(interval: dict[str, float] | None) -> str:
    if not interval:
        return "n/a"
    return f"{interval['rate'] * 100:.0f}% ({interval['low'] * 100:.0f} to {interval['high'] * 100:.0f})"


HORIZON_NAMES = {0: "same-day close", 1: "next session's close"}


def _horizon_name(h: int) -> str:
    return HORIZON_NAMES.get(h, f"close {h} sessions later")


def render_markdown(report: dict[str, Any]) -> str:
    spec, settings = report["spec"], report["settings"]
    gate = settings["gate"]
    lines = [
        f"# {spec['id']}: {spec['title']}",
        "",
        f"**Verdict: {report['verdict']}** (the runner never applies the decision rule; "
        "a human does).",
        "",
        f"- Hypothesis: {spec['hypothesis']}",
        f"- Decision rule: {spec['decision_rule']}",
        f"- Results {'opened in this run' if report['results_opened'] else 'NOT opened in this run: counts only'}.",
        f"- Code version: `{report['code_version']}`. Generated {report['generated_at']}.",
        "",
        "## Read this first",
        "",
        "- Each scored stock idea is followed from the moment it was decided: in at the next "
        "5-minute bar, out at a later close. The result is its move minus the market's "
        f"({settings['benchmark']}) over the same times, signed so that positive means the call "
        "was right by more than the market moved. No costs, no stops, no position sizes.",
        "- One observation per stock, day and direction. Repeats of the same call later in the "
        "day are dropped.",
        f"- The alpha gate here is a score of {gate['min_composite']:g} or more with tier "
        f"{' or '.join(gate['tiers'])}.",
        "- Rank correlation runs from -1 to +1. Above zero: higher scores went with better "
        "results that day. Below zero: with worse results. It is worked out within each day, "
        "then averaged over days.",
        "- Intervals are 95%. Results that share sessions are not separate evidence, so the "
        "intervals in the main table are widened to allow for it.",
        "- 'No clear relation' rules out a strong relation and not a weak one: on made-up data "
        "of this size a true rank correlation of 0.05 is found about 1 time in 5, 0.10 about "
        "3 in 5, 0.15 about 9 in 10.",
        "",
        "## Sample gates",
        "",
        "| gate | observed | required | passed |", "|---|---|---|---|",
    ]
    for name, g in report["sample_gates"].items():
        lines.append(f"| {name} | {g['observed']} | {g['required']} | {'yes' if g['passed'] else 'NO'} |")
    data = report["dataset"]
    adjusted = data.get("price_adjustment") or {}
    lines += ["", f"Price files read: {data['price_files']}. Stocks with no price file: "
                  f"{', '.join(data['symbols_without_price_file']) or 'none'}. "
                  f"Ideas left out: {data['dropped'] or 'none'}.",
              "", "Price adjustment of the files (as the downloader recorded it): "
                  + (", ".join(f"{kind} x{n}" for kind, n in sorted(adjusted.items())) or "none")
                  + ". Anything other than `all` means a split or dividend between entry and "
                    "exit would be read as a price move."]

    for name, window in report["windows"].items():
        cov = window["coverage"]
        primary = name == settings["primary_window"]
        lines += ["", f"## Window `{name}`: {window['start']} to {window['end']}"
                      + (" (the one the decision rule reads)" if primary else ""), ""]
        if window["note"]:
            lines += [window["note"], ""]
        lines += [
            f"- Scored ideas: {cov['scored_ideas']}. Observations after dropping repeats: "
            f"{cov['observations']} on {cov['tickers']} stocks "
            f"({cov['bullish']} bullish, {cov['bearish']} bearish; {cov['passed_gate']} passed the gate).",
            f"- Entry days: {cov['first_entry_day']} to {cov['last_entry_day']}. "
            f"Days with enough ideas to rank: {cov['days_with_enough_ideas']} of "
            f"{cov['days_at_primary_horizon']}.",
            "- Observations with a result, by exit: "
            + ", ".join(f"{_horizon_name(int(h))} {n}"
                        for h, n in cov["with_result_by_horizon"].items()) + ".",
        ]
        if not window["results"]:
            lines += ["", "Results not opened in this run."]
            continue
        lines += ["", "| exit | ideas | 1. score ranks results (daily rank correlation) | reading | "
                      "2. gate passers minus the rest, % points | reading | "
                      "3. all ideas vs market, % | reading |",
                  "|---|---|---|---|---|---|---|---|"]
        for h, res in window["results"].items():
            q1, q2, q3 = (res["score_ranks_results"], res["gate_spread_pct"],
                          res["all_ideas_excess_pct"])
            mark = " **(primary)**" if int(h) == settings["primary_horizon_sessions"] else ""
            lines.append(
                f"| {_horizon_name(int(h))}{mark} | {res['ideas']} | "
                f"{_iv(q1['interval'])} over {q1['days']} days | {q1['reading']} | "
                f"{_iv(q2['interval'], 2)} over {q2['days']} days | {q2['reading']} | "
                f"{_iv(q3['interval'], 2)} over {q3['days']} days | {q3['reading']} |")
        res = window["results"][str(settings["primary_horizon_sessions"])]
        if not res["ideas"]:
            lines += ["", "No idea in this window has reached the primary exit "
                          f"({_horizon_name(settings['primary_horizon_sessions'])}) yet."]
            continue
        q2 = res["gate_spread_pct"]
        lines += ["", f"At the primary exit ({_horizon_name(settings['primary_horizon_sessions'])}):",
                  "",
                  "- Higher score went with a better result on "
                  + ("n/a" if res["score_ranks_results"]["share_of_days_positive"] is None else
                     f"{res['score_ranks_results']['share_of_days_positive'] * 100:.0f}%")
                  + f" of the {res['score_ranks_results']['days']} days that could be ranked.",
                  f"- Passed the gate: {q2['passed_gate']['ideas']} ideas, mean "
                  f"{_iv(q2['passed_gate']['mean_excess_pct'], 2, '%')}, beat the market "
                  f"{_rate(q2['passed_gate']['beat_market'])}.",
                  f"- Below the gate: {q2['below_gate']['ideas']} ideas, mean "
                  f"{_iv(q2['below_gate']['mean_excess_pct'], 2, '%')}, beat the market "
                  f"{_rate(q2['below_gate']['beat_market'])}.",
                  "- The two lines above pool every idea and ignore that ideas on one day move "
                  "together, so their intervals are too narrow. The table above is the fair test.",
                  f"- Results larger than {EXTREME_RESULT_PCT:g}% either way: "
                  f"{res['extreme_results']}. Rank correlation shrugs these off; the averages "
                  "do not, so check any for bad data.",
                  "", "| score band | ideas | mean vs market, % | beat the market |",
                  "|---|---|---|---|"]
        lines += [f"| {b['band']} | {b['ideas']} | {_iv(b['mean_excess_pct'], 2)} | "
                  f"{_rate(b['beat_market'])} |" for b in res["bands"]]
        if res["rank_correlation_by_month"]:
            lines += ["", "Rank correlation by month: "
                      + ", ".join(f"{m} {v['mean']:+.3f} ({v['days']} days)"
                                  for m, v in res["rank_correlation_by_month"].items()) + "."]
        parts = res.get("exploratory_scores")
        if parts:
            lines += ["", "Exploratory only (many looks at once, so one or two will stand out by "
                          "luck): the same daily rank correlation for each part of the score.",
                      "", "| part | daily rank correlation | days | reading |", "|---|---|---|---|"]
            lines += [f"| {key} | {_iv(p['interval'])} | {p['days']} | {p['reading']} |"
                      for key, p in parts.items()]
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("spec", type=Path)
    parser.add_argument("--bars-dir", type=Path, default=None,
                        help="directory holding <SYMBOL>_<N>min.csv files")
    parser.add_argument("--db", default=None, help="telemetry database (opened read-only)")
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--list-symbols", action="store_true",
                        help="print the symbols whose bars are needed, one per line, and stop")
    parser.add_argument("--unlock-test", action="store_true",
                        help="compute the results (do this once)")
    args = parser.parse_args(argv)
    if args.list_symbols:
        spec = load_spec(args.spec)
        with closing(telemetry.connect_readonly(args.db)) as conn:
            population, _ = load_population(conn, spec["score_test"])
        print("\n".join(symbols_needed(population, spec["score_test"])))
        return 0
    if args.bars_dir is None:
        parser.error("--bars-dir is required unless --list-symbols is given")
    result = run(args.spec, args.bars_dir, args.db, args.out_dir, args.unlock_test)
    print(f"{result['spec']['id']}: {result['verdict']}")
    for path in result.get("report_paths", []):
        print(f"  {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
