"""Tests for the alpha-score test on a synthetic database and synthetic bars."""
from __future__ import annotations

import csv
import json
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from alpha_lab.database import connect, init_db
from research import metrics, telemetry
from research.run_experiment import load_spec as load_telemetry_spec
from research.run_score_test import (
    analyse, label, load_population, load_spec, passes_gate, render_markdown, run, symbols_needed)
from research.strategy_lab import fetch_intraday_bars as fetcher
from research.strategy_lab.forward_returns import PriceBook, forward_excess
from research.strategy_lab.intraday import NEW_YORK, IntradayBar, Session

SPEC_PATH = Path("research/experiments/EXP-0004-alpha-score-ranks-ideas.json")
TICKERS = [f"T{i:02d}" for i in range(12)]
FIRST_DAY = date(2026, 9, 1)


def utc(day: date, hhmm: str) -> str:
    """New York wall-clock time on ``day`` as the UTC text the database stores."""
    hours, minutes = (int(x) for x in hhmm.split(":"))
    stamp = datetime(day.year, day.month, day.day, hours, minutes, tzinfo=NEW_YORK)
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def weekdays(first: date, count: int) -> list[date]:
    out, day = [], first
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


# ── forward returns ──────────────────────────────────────────────────────────

def flat_session(day: date, price: float, minutes=range(570, 960, 5)) -> Session:
    return Session(day, tuple(IntradayBar(m, price, price, price, price) for m in minutes))


def book(prices: dict[date, float]) -> PriceBook:
    return PriceBook([flat_session(day, price) for day, price in sorted(prices.items())])


D1, D2, D3 = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)


def test_entry_is_the_first_bar_at_or_after_the_decision():
    session = Session(D1, (IntradayBar(570, 10, 11, 9, 10.5), IntradayBar(575, 20, 21, 19, 20.5),
                           IntradayBar(580, 30, 31, 29, 30.5)))
    prices = PriceBook([session, flat_session(D2, 40)])
    assert prices.entry_after(utc(D1, "09:35")).price == 20        # a bar starting exactly then
    assert prices.entry_after(utc(D1, "09:36")).price == 30        # never the bar already running
    assert prices.entry_after(utc(D1, "08:00")).price == 10        # before the open
    late = prices.entry_after(utc(D1, "16:30"))                    # after the close: next session
    assert (late.day, late.price) == (D2, 40)
    assert prices.entry_after(utc(D2, "16:30")) is None            # nothing after it yet


def test_a_long_hole_in_the_data_is_not_bridged():
    prices = book({D1: 100, date(2026, 9, 15): 100})
    assert prices.entry_after(utc(D1, "16:30")) is None


def test_forward_excess_is_signed_and_measured_against_the_market():
    stock = book({D1: 100, D2: 103, D3: 106})
    market = book({D1: 400, D2: 404, D3: 400})
    up = forward_excess(stock, market, utc(D1, "10:00"), 1, horizon=1)
    assert up["move_pct"] == pytest.approx(3.0) and up["benchmark_move_pct"] == pytest.approx(1.0)
    assert up["excess_pct"] == pytest.approx(2.0)
    assert (up["entry_day"], up["exit_day"]) == ("2026-09-01", "2026-09-02")
    down = forward_excess(stock, market, utc(D1, "10:00"), -1, horizon=1)
    assert down["excess_pct"] == pytest.approx(-2.0)               # a bearish call that was wrong
    same_day = forward_excess(stock, market, utc(D1, "10:00"), 1, horizon=0)
    assert same_day["excess_pct"] == pytest.approx(0.0)


def test_a_result_that_has_not_happened_yet_is_none():
    stock = book({D1: 100, D2: 103})
    market = book({D1: 400, D2: 404})
    assert forward_excess(stock, market, utc(D1, "10:00"), 1, horizon=5) is None
    assert forward_excess(stock, book({D1: 400}), utc(D1, "10:00"), 1, horizon=1) is None


def test_prices_before_the_decision_and_after_the_exit_cannot_change_the_result():
    def result(early: float, late: float):
        day = Session(D1, (IntradayBar(570, early, early, early, early),
                           IntradayBar(600, 100, 100, 100, 100),
                           IntradayBar(955, 101, 101, 101, 101)))
        stock = PriceBook([day, flat_session(D2, 105), flat_session(D3, late)])
        market = book({D1: 400, D2: 400, D3: 400})
        return forward_excess(stock, market, utc(D1, "09:58"), 1, horizon=1)

    assert result(50, 500) == result(150, 5)
    assert result(50, 500)["excess_pct"] == pytest.approx(5.0)


# ── the scored-decision loader ───────────────────────────────────────────────

def add_idea(conn, ticker, bias, decided_at, composite, tier=None, asset_type="equity",
             alpha=True, action="reject", **parts) -> int:
    cursor = conn.execute(
        "INSERT INTO alpha_ideas (ticker, asset_type, bias, confidence, timeframe, thesis, "
        "source, status, timestamp) VALUES (?, ?, ?, 0.7, 'swing', 'synthetic', 'radar', 'new', ?)",
        (ticker, asset_type, bias, decided_at))
    idea_id = cursor.lastrowid
    add_decision(conn, idea_id, decided_at, composite, tier, alpha, action, **parts)
    return idea_id


def add_decision(conn, idea_id, decided_at, composite, tier=None, alpha=True, action="reject",
                 **parts):
    payload = {"action": action}
    if alpha:
        payload["alpha"] = {"composite_score": composite,
                            "tier": tier or ("tradeable" if composite >= 70 else "watchlist"),
                            "confirmed": composite >= 70, "catalyst_score": composite,
                            "price_volume_score": parts.get("price_volume_score"),
                            "narrative_score": 50.0, "macro_score": 50.0}
    conn.execute("INSERT INTO decision_logs (idea_id, action, reasons_json, decision_json, "
                 "created_at) VALUES (?, ?, '[]', ?, ?)",
                 (idea_id, action, json.dumps(payload), decided_at))


def test_loader_takes_the_first_scored_decision_of_each_idea(tmp_path):
    db = str(tmp_path / "t.sqlite3")
    init_db(db)
    with connect(db) as conn:
        first = add_idea(conn, "AAA", "bullish", "2026-09-01 14:05:00", 72.5,
                         price_volume_score=61.0)
        add_decision(conn, first, "2026-09-01 15:00:00", 30.0)          # a later look: ignored
        unscored = add_idea(conn, "BBB", "bearish", "2026-09-01 14:10:00", 0, alpha=False)
        add_decision(conn, unscored, "2026-09-01 14:20:00", 55.0)       # its first scored one
        add_idea(conn, "CCC", "bullish", "2026-08-01 14:00:00", 80.0)   # before `since`
        conn.commit()
    with telemetry.connect_readonly(db) as conn:
        frame = telemetry.load_scored_decisions(conn, since="2026-09-01", until="2026-09-02")
    assert [(r["ticker"], r["composite_score"], r["decided_at"]) for r in frame] == [
        ("AAA", 72.5, "2026-09-01 14:05:00"), ("BBB", 55.0, "2026-09-01 14:20:00")]
    assert frame[0]["tier"] == "tradeable" and frame[0]["price_volume_score"] == 61.0
    assert frame[0]["options_score"] is None and frame[0]["confirmed"] is True
    assert "decision_json" not in frame[0]
    assert not any("move" in key or "excess" in key for key in frame[0])   # carries no outcome


# ── a synthetic world where the answer is known ──────────────────────────────

def build_world(tmp_path, slope: float, seed: int = 5, days: int = 46, name: str = "w"):
    """Scores are random; the next session's move is ``slope`` x (score - 60) plus noise.

    Prices are flat inside a day and jump overnight, so the move from any time
    on day d to the close of day d+1 is exactly that day's jump.
    """
    rng = random.Random(seed)
    calendar = weekdays(FIRST_DAY, days)
    db = str(tmp_path / f"{name}.sqlite3")
    bars = tmp_path / f"{name}_bars"
    bars.mkdir()
    init_db(db)
    scores = {(d, t): 40 + 50 * rng.random() for d in calendar for t in TICKERS}
    noise = random.Random(seed + 1)
    with connect(db) as conn:
        for d in calendar:
            for t in TICKERS:
                add_idea(conn, t, "bullish", utc(d, "10:02"), scores[(d, t)])
        conn.commit()
    for t in TICKERS:
        price, rows = 100.0, []
        for d in calendar:
            rows.append((d, price))
            price *= 1 + (slope * (scores[(d, t)] - 60) + noise.gauss(0, 0.6)) / 100
        write_flat_bars(bars / f"{t}_5min.csv", rows)
    write_flat_bars(bars / "SPY_5min.csv", [(d, 400.0) for d in calendar])
    return db, bars


def write_flat_bars(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for day, price in rows:
            for m in range(570, 960, 5):
                stamp = utc(day, f"{m // 60:02d}:{m % 60:02d}").replace(" ", "T") + "Z"
                writer.writerow([stamp, f"{price:.4f}", f"{price:.4f}", f"{price:.4f}",
                                 f"{price:.4f}", 100])


@pytest.fixture
def small_spec(tmp_path):
    """The registered spec, with a window and gates sized for the synthetic world."""
    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    test = spec["score_test"]
    test.update(horizons_sessions=[0, 1], primary_horizon_sessions=1,
                windows={"confirmatory": {"start": "2026-09-01", "end": "2026-10-16"},
                         "raised_the_question": {"start": "2026-10-19", "end": "2026-11-06"}},
                exploratory_scores=["catalyst_score", "narrative_score"])
    spec["sample_gates"] = {"min_observations": 200, "min_days_with_enough_ideas": 20}
    path = tmp_path / "EXP-0004-small.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def primary(result, question):
    return result["windows"]["confirmatory"]["results"]["1"][question]


def test_a_score_that_works_reads_positive(tmp_path, small_spec):
    db, bars = build_world(tmp_path, slope=0.05)
    result = run(small_spec, bars, db_path=db, out_dir=tmp_path / "out", unlock_test=True)
    assert result["verdict"] == "READY_FOR_REVIEW" and result["results_opened"]
    assert primary(result, "score_ranks_results")["reading"] == "positive"
    assert primary(result, "score_ranks_results")["interval"]["low"] > 0
    assert primary(result, "gate_spread_pct")["reading"] == "positive"
    window = result["windows"]["confirmatory"]["results"]["1"]
    means = [b["mean_excess_pct"]["mean"] for b in window["bands"]]
    assert means == sorted(means)                                  # better band, better result
    assert window["exploratory_scores"]["catalyst_score"]["reading"] == "positive"
    assert window["exploratory_scores"]["narrative_score"]["days"] == 0   # constant: no ranking
    assert "exploratory_scores" not in result["windows"]["confirmatory"]["results"]["0"]
    text = Path(result["report_paths"][0]).read_text()
    assert result["dataset"]["price_adjustment"] == {"not recorded": 13}
    assert window["extreme_results"] == 0 and "not recorded x13" in text
    assert "has reached the primary exit" not in text
    late = result["windows"]["raised_the_question"]
    assert late["coverage"]["scored_ideas"] == 12 * 12 and late["results"]["1"]["ideas"] == 132
    assert "-results-" in result["report_paths"][0] and "opened in this run" in text
    assert "(primary)" in text and render_markdown(result) == text


def test_an_inverted_score_reads_negative(tmp_path, small_spec):
    db, bars = build_world(tmp_path, slope=-0.05)
    result = run(small_spec, bars, db_path=db, write=False, unlock_test=True)
    assert primary(result, "score_ranks_results")["reading"] == "negative"
    assert primary(result, "score_ranks_results")["interval"]["high"] < 0
    assert primary(result, "gate_spread_pct")["reading"] == "negative"
    passed = primary(result, "gate_spread_pct")["passed_gate"]["mean_excess_pct"]["mean"]
    below = primary(result, "gate_spread_pct")["below_gate"]["mean_excess_pct"]["mean"]
    assert passed < below


def test_a_score_with_no_information_reads_no_clear_relation(tmp_path, small_spec):
    # About one noise world in twenty reads as a relation by chance (seed 5 is
    # one: 1 of 40 seeds tried). This seed is an ordinary one.
    db, bars = build_world(tmp_path, slope=0.0, seed=7)
    result = run(small_spec, bars, db_path=db, write=False, unlock_test=True)
    assert primary(result, "score_ranks_results")["reading"] == "no clear relation"
    assert primary(result, "gate_spread_pct")["reading"] == "no clear relation"
    assert primary(result, "all_ideas_excess_pct")["reading"] == "no clear relation"
    same_day = result["windows"]["confirmatory"]["results"]["0"]
    assert same_day["score_ranks_results"]["days"] == 0            # flat inside the day


def test_coverage_run_holds_no_result_and_is_the_same_whatever_the_outcome(tmp_path, small_spec):
    works = build_world(tmp_path, slope=0.05, name="works")
    inverted = build_world(tmp_path, slope=-0.05, name="inverted")
    a = run(small_spec, works[1], db_path=works[0], out_dir=tmp_path / "out")
    b = run(small_spec, inverted[1], db_path=inverted[0], write=False)
    assert a["verdict"] == b["verdict"] == "COVERAGE_ONLY" and a["results_opened"] is False
    for name in ("confirmatory", "raised_the_question"):
        assert a["windows"][name]["results"] is None
        assert a["windows"][name]["coverage"] == b["windows"][name]["coverage"]
    cov = a["windows"]["confirmatory"]["coverage"]
    assert cov["scored_ideas"] == cov["observations"] == 34 * 12
    assert cov["with_result_by_horizon"] == {"0": 408, "1": 408}
    assert cov["days_with_enough_ideas"] == 34 and cov["tickers"] == 12
    assert a["sample_gates"] == b["sample_gates"]
    text = Path(a["report_paths"][0]).read_text()
    assert "-coverage-" in a["report_paths"][0] and "Results not opened in this run." in text
    assert "rank correlation by month" not in text.lower()


def test_label_without_reveal_stores_only_placeholders(tmp_path, small_spec):
    db, bars = build_world(tmp_path, slope=0.05)
    spec = load_spec(small_spec)
    with telemetry.connect_readonly(db) as conn:
        population, _ = load_population(conn, spec["score_test"])
    from research.run_score_test import load_books
    books, missing, _ = load_books(bars, symbols_needed(population, spec["score_test"]), 5)
    assert not missing
    hidden, _ = label(population, books, books["SPY"], [0, 1], reveal=False)
    assert {v for row in hidden for v in row["excess"].values()} <= {0.0, None}
    shown, _ = label(population, books, books["SPY"], [0, 1], reveal=True)
    assert any(abs(row["excess"][1] or 0) > 0.1 for row in shown)


def test_population_rules_repeats_direction_and_window(tmp_path, small_spec):
    db, bars = build_world(tmp_path, slope=0.0, days=10)
    day = weekdays(FIRST_DAY, 10)[2]
    with connect(db) as conn:
        add_idea(conn, "T00", "bullish", utc(day, "11:30"), 90.0)      # repeat of the 10:02 call
        add_idea(conn, "T00", "bearish", utc(day, "11:35"), 45.0)      # other direction: kept
        add_idea(conn, "T01", "neutral", utc(day, "11:40"), 60.0)
        add_idea(conn, "BTC/USD", "bullish", utc(day, "11:45"), 60.0, asset_type="crypto")
        add_idea(conn, "ZZZ", "bullish", utc(day, "11:50"), 60.0)      # no price file
        add_idea(conn, "T02", "bullish", utc(date(2026, 8, 3), "10:00"), 60.0)   # before the window
        conn.commit()
    result = run(small_spec, bars, db_path=db, write=False)
    dropped = result["dataset"]["dropped"]
    assert dropped == {"no_direction": 1, "not_a_stock": 1, "no_price_file": 1,
                       "repeat_same_stock_day_direction": 1}
    assert result["dataset"]["symbols_without_price_file"] == ["ZZZ"]
    cov = result["windows"]["confirmatory"]["coverage"]
    assert cov["scored_ideas"] == 10 * 12 + 3 and cov["observations"] == 10 * 12 + 1
    assert cov["bearish"] == 1
    assert result["verdict"] == "INSUFFICIENT_DATA"                # far below the sample gates


def test_window_is_decided_by_the_new_york_date(tmp_path, small_spec):
    db = str(tmp_path / "tz.sqlite3")
    init_db(db)
    with connect(db) as conn:
        add_idea(conn, "AAA", "bullish", "2026-09-01 02:00:00", 60.0)   # still 31 Aug in New York
        add_idea(conn, "BBB", "bullish", "2026-09-01 14:00:00", 60.0)
        conn.commit()
    with telemetry.connect_readonly(db) as conn:
        population, _ = load_population(conn, load_spec(small_spec)["score_test"])
    assert [(r["ticker"], r["decision_day"], r["window"]) for r in population] == [
        ("BBB", "2026-09-01", "confirmatory")]


def test_gate_needs_both_the_score_and_the_tier():
    gate = {"min_composite": 70, "tiers": ["tradeable", "high_conviction"]}
    assert passes_gate({"composite_score": 70.0, "tier": "tradeable"}, gate)
    assert not passes_gate({"composite_score": 69.9, "tier": "tradeable"}, gate)
    assert not passes_gate({"composite_score": 85.0, "tier": "watchlist"}, gate)


def test_a_window_with_nothing_at_the_primary_exit_says_so(tmp_path, small_spec):
    spec = json.loads(small_spec.read_text())
    spec["score_test"].update(horizons_sessions=[1, 30], primary_horizon_sessions=30,
                              windows={"confirmatory": {"start": "2026-09-01",
                                                        "end": "2026-10-16"},
                                       "raised_the_question": {"start": "2026-10-19",
                                                               "end": "2026-11-06"}})
    small_spec.write_text(json.dumps(spec))
    db, bars = build_world(tmp_path, slope=0.05)
    result = run(small_spec, bars, db_path=db, write=False, unlock_test=True)
    assert result["windows"]["raised_the_question"]["results"]["30"]["ideas"] == 0
    text = render_markdown(result)
    assert "No idea in this window has reached the primary exit" in text
    assert "Rank correlation by month: ." not in text


def test_too_few_days_is_said_plainly_not_read_as_a_result():
    test = load_spec(SPEC_PATH)["score_test"]
    rows = [{"entry_day": f"2026-09-{d:02d}", "ticker": f"T{i}", "side": 1, "tier": "tradeable",
             "composite_score": 50.0 + 5 * i, "catalyst_score": None,
             "excess": {5: float(i)}} for d in (1, 2, 3) for i in range(8)]
    result = analyse(rows, 5, test, exploratory=False)
    assert result["score_ranks_results"]["days"] == 3
    assert result["score_ranks_results"]["interval"] == {"mean": 1.0, "low": None, "high": None,
                                                         "n": 3}
    assert result["score_ranks_results"]["reading"] == "too few days to judge"
    report = {"spec": {"id": "X", "title": "t", "hypothesis": "h", "decision_rule": "d"},
              "verdict": "READY_FOR_REVIEW", "results_opened": True, "code_version": "x",
              "generated_at": "now", "sample_gates": {}, "settings": {
                  "gate": test["gate"], "benchmark": "SPY", "primary_window": "w",
                  "primary_horizon_sessions": 5},
              "dataset": {"price_files": 1, "symbols_without_price_file": [], "dropped": {}},
              "windows": {"w": {"start": "a", "end": "b", "note": "", "results": {"5": result},
                                "coverage": {"scored_ideas": 24, "observations": 24, "tickers": 8,
                                             "bullish": 24, "bearish": 0, "passed_gate": 12,
                                             "first_entry_day": "a", "last_entry_day": "b",
                                             "days_with_enough_ideas": 3,
                                             "days_at_primary_horizon": 3,
                                             "with_result_by_horizon": {"5": 24}}}}}
    assert "+1.000 (too few days for an interval)" in render_markdown(report)


# ── the interval helper ──────────────────────────────────────────────────────

def test_overlap_interval_matches_the_plain_one_in_shape_and_is_never_narrower():
    rng = random.Random(9)
    values = [rng.gauss(0.2, 1.0) for _ in range(80)]
    plain = metrics.mean_interval(values)
    for lag in (0, 1, 5):
        adjusted = metrics.overlap_mean_interval(values, lag)
        assert adjusted["mean"] == plain["mean"] and adjusted["n"] == 80
        assert adjusted["low"] < adjusted["mean"] < adjusted["high"]
        assert adjusted["high"] - adjusted["low"] >= plain["high"] - plain["low"]
    assert metrics.overlap_mean_interval([], 5) is None


def test_overlap_interval_widens_a_lot_when_neighbouring_days_share_their_result():
    rng = random.Random(10)
    shocks = [rng.gauss(0, 1.0) for _ in range(125)]
    overlapping = [sum(shocks[i:i + 5]) for i in range(120)]      # five-day sums, one day apart
    plain = metrics.mean_interval(overlapping)
    adjusted = metrics.overlap_mean_interval(overlapping, 5)
    assert adjusted["high"] - adjusted["low"] > 1.8 * (plain["high"] - plain["low"])


def test_overlap_interval_refuses_to_guess_from_too_few_days():
    assert metrics.overlap_mean_interval([1.0, 3.0], 1) == {
        "mean": 2.0, "low": None, "high": None, "n": 2}
    short = metrics.overlap_mean_interval([0.1 * i for i in range(11)], 5)   # under two stretches
    assert short["low"] is None and short["mean"] == 0.5


def test_overlap_interval_keeps_false_alarms_near_one_in_twenty():
    """Overlapping five-day sums of pure noise: the true mean is zero."""
    def false_alarms(interval) -> int:
        count = 0
        for seed in range(400):
            rng = random.Random(seed)
            shocks = [rng.gauss(0, 1.0) for _ in range(92)]
            values = [sum(shocks[i:i + 5]) for i in range(87)]
            got = interval(values)
            count += got["low"] > 0 or got["high"] < 0
        return count

    assert false_alarms(lambda v: metrics.overlap_mean_interval(v, 5)) <= 32     # 8% of 400
    assert false_alarms(metrics.mean_interval) >= 100       # the plain interval cries wolf


def test_t_critical_value_is_wider_than_normal_and_close_to_the_tables():
    assert metrics._t_critical_95(10) == pytest.approx(2.228, abs=0.01)
    assert metrics._t_critical_95(13.5) == pytest.approx(2.153, abs=0.01)
    assert metrics._t_critical_95(1000) == pytest.approx(1.962, abs=0.002)


# ── the registered spec ──────────────────────────────────────────────────────

def test_registered_spec_loads_and_keeps_its_windows_apart():
    spec = load_spec(SPEC_PATH)
    assert load_telemetry_spec(SPEC_PATH)["id"] == "EXP-0004"
    test = spec["score_test"]
    assert test["primary_horizon_sessions"] == 5 and test["primary_window"] == "confirmatory"
    assert test["windows"]["confirmatory"]["end"] < test["windows"]["raised_the_question"]["start"]
    assert test["gate"] == {"min_composite": 70, "tiers": ["tradeable", "high_conviction"]}
    assert set(test["exploratory_scores"]) - {"idea_confidence"} == set(telemetry.COMPONENT_KEYS)


def test_load_spec_rejects_plans_that_are_not_pinned_down(tmp_path):
    base = json.loads(SPEC_PATH.read_text(encoding="utf-8"))

    def rejected(change):
        spec = json.loads(json.dumps(base))
        change(spec)
        path = tmp_path / "spec.json"
        path.write_text(json.dumps(spec))
        with pytest.raises(ValueError):
            load_spec(path)

    rejected(lambda s: s["score_test"].update(primary_horizon_sessions=3))
    rejected(lambda s: s["score_test"].update(primary_window="everything"))
    rejected(lambda s: s["score_test"].update(horizons_sessions=[]))
    rejected(lambda s: s["score_test"].update(horizons_sessions=[1, 1, 5]))
    rejected(lambda s: s["score_test"]["windows"]["raised_the_question"].update(start="2026-12-01"))
    rejected(lambda s: s["score_test"]["windows"]["confirmatory"].update(end="soon"))
    rejected(lambda s: s["score_test"].pop("gate"))
    rejected(lambda s: s.pop("decision_rule"))


# ── downloader additions ─────────────────────────────────────────────────────

def test_fetch_can_skip_a_symbol_that_fails_and_record_why(monkeypatch, tmp_path):
    monkeypatch.setenv(fetcher.KEY_ENV, "k-123")
    monkeypatch.setenv(fetcher.SECRET_ENV, "s-456")
    good = [{"t": utc(D1, f"{m // 60:02d}:{m % 60:02d}").replace(" ", "T") + "Z",
             "o": 10, "h": 11, "l": 9, "c": 10, "v": 1} for m in range(570, 960, 5)]

    def transport(url, headers):
        if "/BAD/" in url:
            raise fetcher.FetchError(404, "symbol not found")
        return {"bars": good, "next_page_token": None}

    manifest = fetcher.fetch(["AAA", "BAD", "CCC"], D1, D3, tmp_path, min_sessions=1,
                             transport=transport, skip_failures=True)
    assert manifest["_failed"] == {"BAD": "HTTP 404: symbol not found"}
    assert {"AAA", "CCC"} <= set(manifest) and "BAD" not in manifest
    assert sorted(p.name for p in tmp_path.glob("*.csv")) == ["AAA_5min.csv", "CCC_5min.csv"]
    saved = json.loads((tmp_path / "SOURCES.json").read_text())
    assert saved["_failed"] == {"BAD": "HTTP 404: symbol not found"}
    assert "k-123" not in json.dumps(saved) and "s-456" not in json.dumps(saved)

    with pytest.raises(fetcher.FetchError):
        fetcher.fetch(["BAD"], D1, D3, tmp_path, min_sessions=1, transport=transport)


def test_fetch_asks_for_the_adjustment_it_is_told_to_and_records_it(monkeypatch, tmp_path):
    monkeypatch.setenv(fetcher.KEY_ENV, "k-123")
    monkeypatch.setenv(fetcher.SECRET_ENV, "s-456")
    asked = []

    def transport(url, headers):
        asked.append(url)
        bars = [{"t": utc(D1, f"{m // 60:02d}:{m % 60:02d}").replace(" ", "T") + "Z",
                 "o": 10, "h": 11, "l": 9, "c": 10, "v": 1} for m in range(570, 960, 5)]
        return {"bars": bars, "next_page_token": None}

    manifest = fetcher.fetch(["AAA"], D1, D3, tmp_path, min_sessions=1, transport=transport,
                             adjustment="all")
    assert "adjustment=all" in asked[0] and manifest["AAA"]["adjustment"] == "all"
    assert "adjustment=raw" in fetcher.bars_url("AAA", D1, D3, 5, "sip")       # default unchanged
    with pytest.raises(ValueError):
        fetcher.bars_url("AAA", D1, D3, 5, "sip", adjustment="everything")


def test_fetch_cli_reads_a_symbols_file(monkeypatch, tmp_path, capsys):
    calls = {}

    def fake_fetch(symbols, start, end, out_dir, bar_minutes, feed, min_sessions, skip_failures,
                   adjustment):
        calls.update(symbols=symbols, min_sessions=min_sessions, skip=skip_failures, start=start,
                     adjustment=adjustment)
        info = {"sessions": 3, "first_day": "a", "last_day": "b", "feed": "sip"}
        return {"SPY": info, "NVDA": info, "_failed": {"ZZZ": "HTTP 404: no"}}

    monkeypatch.setattr(fetcher, "fetch", fake_fetch)
    listing = tmp_path / "symbols.txt"
    listing.write_text("nvda\n\n# comment\nZZZ\nSPY\n", encoding="utf-8")
    code = fetcher.main(["--symbols", "SPY", "--symbols-file", str(listing), "--start",
                         "2026-08-03", "--min-sessions", "20", "--skip-failures",
                         "--adjustment", "all", "--out-dir", str(tmp_path)])
    assert code == 0
    assert calls == {"symbols": ["SPY", "NVDA", "ZZZ"], "min_sessions": 20, "skip": True,
                     "start": date(2026, 8, 3), "adjustment": "all"}
    out = capsys.readouterr().out
    assert "ZZZ: FAILED, HTTP 404: no" in out and "NVDA: 3 sessions" in out
