"""Tests for the opening-range breakout backtest on synthetic bars (no network)."""
from __future__ import annotations

import csv
import json
import math
import random
from datetime import date, datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path

import pytest

from research.run_experiment import load_spec as load_telemetry_spec
from research.strategy_lab import fetch_intraday_bars as fetcher
from research.strategy_lab import overfit
from research.strategy_lab.intraday import (
    NEW_YORK, SESSION_OPEN, IntradayBar, Session, coverage_problem, fingerprint, load_sessions,
    new_york_time)
from research.strategy_lab.opening_range import OrbConfig, run_orb, simulate_session
from research.strategy_lab.run_orb import (
    daily_series, load_spec, render_markdown, run, variant_configs)

SPEC_PATH = Path("research/experiments/EXP-0003-opening-range-breakout.json")
FREE = dict(slippage_bps_per_side=0.0)          # no costs, so prices can be checked exactly


def bar(minute, o, h, l, c):
    return IntradayBar(minute, float(o), float(h), float(l), float(c))


def session(later, opening=None, day=date(2024, 3, 4)):
    """A 30-minute opening range from 100 to 101, then ``later`` bars from 10:00."""
    if opening is None:
        opening = [bar(SESSION_OPEN + 5 * i, 100.5, 101, 100, 100.5) for i in range(6)]
    return Session(day, tuple(opening) + tuple(later))


def quiet(minute, price=100.5):
    return bar(minute, price, price + 0.1, price - 0.1, price)


def minute(text):
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


# ── the trade rules ──────────────────────────────────────────────────────────

def test_long_breakout_runs_to_its_target():
    trade, skip = simulate_session(session([
        bar(600, 100.9, 101.2, 100.8, 101.1),       # breaks 101.01
        bar(605, 101.1, 103.5, 101.0, 103.2),       # target is 101.01 + 2 x 1.00
    ]), OrbConfig(target_r=2.0, **FREE))
    assert skip is None
    assert (trade.side, trade.entry_price, trade.exit_price, trade.exit_reason) == (
        1, 101.01, 103.01, "target")
    assert trade.entry_minute == 600 and trade.exit_minute == 605
    assert trade.net_return == pytest.approx(2.0 / 101.01)


def test_stop_sits_on_the_other_side_of_the_range():
    trade, _ = simulate_session(session([
        bar(600, 100.9, 101.2, 100.8, 101.1),
        bar(605, 101.0, 101.1, 99.9, 100.0),
    ]), OrbConfig(**FREE))
    assert (trade.exit_reason, trade.exit_price) == ("stop", 100.01)
    assert trade.net_return == pytest.approx(-1.0 / 101.01)


def test_stop_and_target_in_one_bar_counts_as_the_stop():
    trade, _ = simulate_session(session([
        bar(600, 100.9, 101.2, 100.8, 101.1),
        bar(605, 101.0, 103.5, 99.9, 103.0),
    ]), OrbConfig(target_r=2.0, **FREE))
    assert trade.exit_reason == "stop"


def test_a_stop_touched_in_the_entry_bar_counts_as_stopped():
    trade, _ = simulate_session(session([bar(600, 100.5, 101.2, 100.6, 101.1)]),
                                OrbConfig(stop_range_multiple=0.4, **FREE))   # stop at 100.61
    assert (trade.exit_reason, trade.exit_minute) == ("stop", 600)


def test_a_gap_through_the_stop_fills_at_the_worse_open():
    trade, _ = simulate_session(session([
        bar(600, 100.9, 101.2, 100.8, 101.1),
        bar(605, 99.5, 99.6, 99.4, 99.5),
    ]), OrbConfig(**FREE))
    assert (trade.exit_reason, trade.exit_price) == ("stop", 99.5)


def test_a_gap_above_the_range_enters_at_the_open_not_the_level():
    trade, _ = simulate_session(session([bar(600, 101.4, 101.5, 101.3, 101.4)]),
                                OrbConfig(target_r=None, **FREE))
    assert trade.entry_price == 101.4


def test_a_gap_past_the_target_is_closed_flat_not_at_a_loss():
    trade, _ = simulate_session(session([bar(600, 103.5, 103.6, 103.4, 103.5)]),
                                OrbConfig(target_r=2.0, **FREE))
    assert (trade.exit_reason, trade.entry_price, trade.exit_price) == ("target", 103.5, 103.5)
    assert trade.net_return == 0.0


def test_no_target_holds_until_the_exit_time():
    later = [bar(600, 100.9, 101.2, 100.8, 101.1)]
    later += [quiet(m, 101.5) for m in range(605, minute("15:55"), 5)]
    later += [bar(minute("15:55"), 101.7, 101.8, 101.6, 101.7)]
    trade, _ = simulate_session(session(later), OrbConfig(target_r=None, **FREE))
    assert (trade.exit_reason, trade.exit_minute, trade.exit_price) == (
        "time", minute("15:55"), 101.7)


def test_a_half_day_exits_at_the_last_bar():
    later = [bar(600, 100.9, 101.2, 100.8, 101.1)]
    later += [quiet(m, 101.5) for m in range(605, minute("13:00"), 5)]
    trade, _ = simulate_session(session(later), OrbConfig(target_r=None, **FREE))
    assert (trade.exit_reason, trade.exit_minute, trade.exit_price) == (
        "session_end", minute("12:55"), 101.5)


def test_no_breakout_is_a_real_no_trade_day():
    later = [quiet(m) for m in range(600, 960, 5)]
    assert simulate_session(session(later), OrbConfig(**FREE)) == (None, None)


def test_no_new_trade_at_or_after_the_exit_time():
    later = [quiet(m) for m in range(600, minute("15:55"), 5)]
    later += [bar(minute("15:55"), 100.9, 102.0, 100.8, 101.9)]
    assert simulate_session(session(later), OrbConfig(**FREE)) == (None, None)


def test_short_side_trades_only_when_both_directions_are_allowed():
    later = [bar(600, 100.1, 100.2, 99.8, 99.9), bar(605, 99.9, 100.0, 97.5, 97.6)]
    trade, _ = simulate_session(session(later), OrbConfig(direction="both", target_r=2.0, **FREE))
    assert (trade.side, trade.entry_price, trade.exit_price, trade.exit_reason) == (
        -1, 99.99, 97.99, "target")
    assert trade.net_return == pytest.approx(2.0 / 99.99)
    assert simulate_session(session(later), OrbConfig(direction="long", **FREE)) == (None, None)


def test_a_bar_that_breaks_both_sides_is_counted_as_a_loss():
    trade, _ = simulate_session(session([bar(600, 100.5, 101.3, 99.7, 100.5)]),
                                OrbConfig(direction="both", **FREE))
    assert trade.ambiguous and trade.exit_reason == "stop"
    assert trade.net_return == pytest.approx(-1.0 / 101.01)


def test_costs_are_charged_on_market_fills_only():
    hit_target = [bar(600, 100.9, 101.2, 100.8, 101.1), bar(605, 101.1, 103.5, 101.0, 103.2)]
    free, _ = simulate_session(session(hit_target), OrbConfig(target_r=2.0, **FREE))
    paid, _ = simulate_session(session(hit_target),
                               OrbConfig(target_r=2.0, slippage_bps_per_side=10.0))
    assert paid.net_return == pytest.approx((103.01 - 101.01 * 1.001) / (101.01 * 1.001))
    assert paid.net_return < free.net_return

    stopped = [bar(600, 100.9, 101.2, 100.8, 101.1), bar(605, 101.0, 101.1, 99.9, 100.0)]
    paid, _ = simulate_session(session(stopped), OrbConfig(slippage_bps_per_side=10.0))
    assert paid.net_return == pytest.approx((100.01 * 0.999 - 101.01 * 1.001) / (101.01 * 1.001))


def test_days_without_a_measurable_opening_range_are_skipped_with_a_reason():
    late_start = [bar(SESSION_OPEN + 5 * i, 100.5, 101, 100, 100.5) for i in range(1, 6)]
    assert simulate_session(session([], opening=late_start), OrbConfig())[1] == "no_opening_bar"
    with_a_hole = [bar(SESSION_OPEN + 5 * i, 100.5, 101, 100, 100.5) for i in (0, 1, 2, 4, 5)]
    assert simulate_session(session([], opening=with_a_hole),
                            OrbConfig())[1] == "incomplete_opening_range"
    flat = [bar(SESSION_OPEN + 5 * i, 100, 100, 100, 100) for i in range(6)]
    assert simulate_session(session([], opening=flat), OrbConfig())[1] == "flat_opening_range"


def test_the_trade_never_depends_on_bars_after_its_exit():
    """Guards against reading the future: rewrite everything after the exit."""
    later = [bar(600, 100.9, 101.2, 100.8, 101.1), bar(605, 101.1, 103.5, 101.0, 103.2)]
    tail_a = [quiet(m, 103.0) for m in range(610, 960, 5)]
    tail_b = [bar(m, 50, 500, 1, 50) for m in range(610, 960, 5)]
    cfg = OrbConfig(target_r=2.0, **FREE)
    assert simulate_session(session(later + tail_a), cfg) == simulate_session(session(later + tail_b), cfg)


def test_the_entry_never_depends_on_bars_after_the_entry_bar():
    first = [quiet(600), bar(605, 100.9, 101.2, 100.8, 101.1)]
    calm = [quiet(m, 101.3) for m in range(610, 960, 5)]
    wild = [bar(m, 90, 120, 80, 90) for m in range(610, 960, 5)]
    a, _ = simulate_session(session(first + calm), OrbConfig(**FREE))
    b, _ = simulate_session(session(first + wild), OrbConfig(**FREE))
    assert (a.side, a.entry_minute, a.entry_price) == (b.side, b.entry_minute, b.entry_price)


def test_config_rejects_settings_that_cannot_be_traded():
    for bad in (dict(direction="short"), dict(range_minutes=7), dict(stop_range_multiple=0),
                dict(target_r=-1.0), dict(exit_time="09:45"), dict(slippage_bps_per_side=-1)):
        with pytest.raises(ValueError):
            OrbConfig(**bad)


def test_run_orb_keys_trades_and_skips_by_day():
    good = session([bar(600, 100.9, 101.2, 100.8, 101.1)], day=date(2024, 3, 4))
    holed = session([], opening=[bar(SESSION_OPEN, 100, 101, 100, 100.5)], day=date(2024, 3, 5))
    trades, skipped = run_orb([good, holed], OrbConfig(**FREE))
    assert list(trades) == ["2024-03-04"] and skipped == {"2024-03-05": "incomplete_opening_range"}


# ── bars ─────────────────────────────────────────────────────────────────────

def test_timestamps_are_read_in_new_york_time_through_daylight_saving():
    assert new_york_time("2024-01-05T14:30:00Z") == (date(2024, 1, 5), SESSION_OPEN)   # winter
    assert new_york_time("2024-07-05T13:30:00Z") == (date(2024, 7, 5), SESSION_OPEN)   # summer
    assert new_york_time("2024-07-05 13:30:00") == (date(2024, 7, 5), SESSION_OPEN)    # no zone: UTC


def test_loader_keeps_the_regular_session_and_drops_bad_rows(tmp_path):
    path = tmp_path / "bars.csv"
    path.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2024-07-05T12:00:00Z,99,99,99,99,10\n"            # before the open
        "2024-07-05T13:30:00Z,100,101,99.5,100.5,10\n"
        "2024-07-05T13:35:00Z,100.5,101,100,100.8,10\n"
        "2024-07-05T13:35:00Z,100.5,102,100,101.5,10\n"    # same bar again: later row wins
        "2024-07-05T13:40:00Z,100,99,101,100,10\n"         # high below low
        "2024-07-05T13:45:00Z,0,0,0,0,0\n"
        "2024-07-05T13:50:00Z,abc,1,1,1,1\n"
        "2024-07-05T20:00:00Z,105,105,105,105,10\n"        # the close itself is not a bar
        "2024-07-08T13:30:00Z,102,103,101,102,10\n", encoding="utf-8")
    sessions = load_sessions(path)
    assert [s.day for s in sessions] == [date(2024, 7, 5), date(2024, 7, 8)]
    assert [(b.minute, b.high) for b in sessions[0].bars] == [(570, 101.0), (575, 102.0)]


def test_loader_needs_the_price_columns(tmp_path):
    path = tmp_path / "bars.csv"
    path.write_text("timestamp,close\n2024-07-05T13:30:00Z,100\n", encoding="utf-8")
    with pytest.raises(ValueError, match="header"):
        load_sessions(path)


def test_coverage_problem_names_what_is_wrong():
    full = Session(date(2024, 3, 4), tuple(quiet(m) for m in range(570, 960, 5)))
    half_day = Session(date(2024, 3, 4), tuple(quiet(m) for m in range(570, 780, 5)))
    assert coverage_problem(full, 5) is None and coverage_problem(half_day, 5) is None
    assert coverage_problem(Session(date(2024, 3, 4), full.bars[1:]), 5) == "no_opening_bar"
    assert coverage_problem(Session(date(2024, 3, 4), full.bars[:12]), 5) == "ends_before_1230"
    assert coverage_problem(Session(date(2024, 3, 4), full.bars[::2]), 5) == "missing_bars"
    assert coverage_problem(Session(date(2024, 3, 4), ()), 5) == "no_opening_bar"


def test_fingerprint_changes_with_any_price():
    a = [session([quiet(600)])]
    b = [session([quiet(600, 100.51)])]
    assert fingerprint(a) == fingerprint(a) != fingerprint(b)


# ── overfitting checks ───────────────────────────────────────────────────────

def noise(rng, days, drift=0.0, sd=0.01):
    return [rng.gauss(drift, sd) for _ in range(days)]


def test_sharpe_is_mean_over_standard_deviation():
    assert overfit.sharpe([0.01, 0.03]) == pytest.approx(2.0)
    assert overfit.sharpe([0.01, 0.01, 0.01]) == 0.0 and overfit.sharpe([0.01]) == 0.0
    assert overfit.annualised(1.0) == pytest.approx(math.sqrt(252))


def test_pbo_uses_every_way_of_choosing_half_the_blocks():
    rng = random.Random(1)
    series = {f"v{i}": noise(rng, 120) for i in range(5)}
    assert overfit.pbo_cscv(series, blocks=6)["splits"] == 20
    assert overfit.pbo_cscv(series, blocks=16)["splits"] == 12_870


def test_pbo_matches_a_direct_calculation():
    rng = random.Random(2)
    series = {f"v{i}": noise(rng, 80) for i in range(6)}
    names, blocks, days = list(series), 6, 80
    edges = [round(i * days / blocks) for i in range(blocks + 1)]
    below = 0.0
    for chosen in combinations(range(blocks), blocks // 2):
        def score(name, use):
            values = [v for b in use for v in series[name][edges[b]:edges[b + 1]]]
            return overfit.sharpe(values)
        rest = [b for b in range(blocks) if b not in chosen]
        best = max(names, key=lambda n: score(n, chosen))
        out = {n: score(n, rest) for n in names}
        rank = 1 + sum(1 for n in names if out[n] < out[best])
        below += 1.0 if rank / (len(names) + 1) < 0.5 else 0.0
    assert overfit.pbo_cscv(series, blocks=blocks)["pbo"] == pytest.approx(below / 20, abs=1e-4)


def test_pbo_is_low_for_a_real_edge_and_high_for_noise():
    rng = random.Random(3)
    real = {"edge": noise(rng, 480, drift=0.004), **{f"n{i}": noise(rng, 480) for i in range(9)}}
    assert overfit.pbo_cscv(real, blocks=10)["pbo"] < 0.05
    # With no edge anywhere, whatever looked best on one half gives it back on
    # the other half, so the figure sits well above a coin flip.
    for seed in (3, 4, 5):
        rng = random.Random(seed)
        only_noise = {f"n{i}": noise(rng, 480) for i in range(10)}
        assert overfit.pbo_cscv(only_noise, blocks=10)["pbo"] > 0.3


def test_pbo_rejects_series_it_cannot_split():
    with pytest.raises(ValueError):
        overfit.pbo_cscv({"a": [0.0] * 40}, blocks=4)                       # one variant
    with pytest.raises(ValueError):
        overfit.pbo_cscv({"a": [0.0] * 40, "b": [0.0] * 39}, blocks=4)      # not aligned
    with pytest.raises(ValueError):
        overfit.pbo_cscv({"a": [0.0] * 40, "b": [0.0] * 40}, blocks=5)      # odd
    with pytest.raises(ValueError):
        overfit.pbo_cscv({"a": [0.0] * 6, "b": [0.0] * 6}, blocks=4)        # too few days


def test_reality_check_separates_an_edge_from_luck_and_repeats_with_a_seed():
    rng = random.Random(4)
    real = {"edge": noise(rng, 400, drift=0.003), **{f"n{i}": noise(rng, 400) for i in range(7)}}
    result = overfit.reality_check(real, resamples=300, seed=7)
    assert result["p_value"] < 0.05 and result["best_variant"] == "edge"
    assert result == overfit.reality_check(real, resamples=300, seed=7)

    only_noise = {f"n{i}": noise(rng, 400) for i in range(8)}
    lucky = overfit.reality_check(only_noise, resamples=300, seed=7)
    assert lucky["p_value"] > 0.05
    assert lucky["luck_best_total_return_p95"] >= lucky["luck_best_total_return_median"] > 0


def test_deflated_sharpe_expected_best_matches_the_published_formula():
    # 100 tries whose Sharpe ratios have variance exactly 1: expected best is about 2.53.
    a = math.sqrt(0.99)
    trials = [a] * 50 + [-a] * 50
    result = overfit.deflated_sharpe(noise(random.Random(5), 300), trials)
    assert result["expected_best_by_luck_annual"] / math.sqrt(252) == pytest.approx(2.531, abs=0.01)


def test_deflated_sharpe_falls_as_more_was_tried():
    rng = random.Random(6)
    selected = noise(rng, 500, drift=0.0015)
    sr = overfit.sharpe(selected)
    few = overfit.deflated_sharpe(selected, [sr, sr * 0.9, sr * 0.8])
    spread = [sr] + [rng.gauss(0, 0.08) for _ in range(200)]
    many = overfit.deflated_sharpe(selected, spread)
    assert few["deflated_sharpe"] > 0.95 > many["deflated_sharpe"]
    assert many["expected_best_by_luck_annual"] > few["expected_best_by_luck_annual"]
    assert overfit.deflated_sharpe([0.0] * 10, [0.1, 0.2])["deflated_sharpe"] is None


# ── the registered spec and the runner ───────────────────────────────────────

def test_registered_spec_loads_and_lists_all_its_variants():
    spec = load_spec(SPEC_PATH)
    assert load_telemetry_spec(SPEC_PATH)["id"] == "EXP-0003"       # registry contract holds
    names = [cfg.name for cfg in variant_configs(spec["strategy"])]
    assert len(names) == 18 == len(set(names))
    assert spec["strategy"]["primary"] in names
    assert spec["strategy"]["symbols"] == ["QQQ", "SPY", "GLD"]
    assert spec["strategy"]["train"]["end"] < spec["strategy"]["locked"]["start"]
    assert all(cfg.slippage_bps_per_side == 1.0 and cfg.exit_time == "15:55"
               for cfg in variant_configs(spec["strategy"]))


def write_bars(path, first_day, sessions, seed, drift=0.0, garbage_from=None):
    """Random-walk 5-minute bars for consecutive weekdays, timestamps in UTC."""
    rng = random.Random(seed)
    price, day, written = 100.0, first_day, 0
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        while written < sessions:
            if day.weekday() < 5:
                garbage = garbage_from is not None and day >= garbage_from
                for m in range(570, 960, 5):
                    stamp = datetime(day.year, day.month, day.day, m // 60, m % 60,
                                     tzinfo=NEW_YORK).astimezone(timezone.utc)
                    o = price
                    c = o * (1 + rng.gauss(drift, 0.0012))
                    h = max(o, c) * (1 + abs(rng.gauss(0, 0.0004)))
                    l = min(o, c) * (1 - abs(rng.gauss(0, 0.0004)))
                    price = c
                    if garbage:
                        o, h, l, c = (v * rng.uniform(0.5, 2.0) for v in (o, h, l, c))
                        h, l = max(o, h, l, c), min(o, h, l, c)
                    writer.writerow([stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), f"{o:.4f}", f"{h:.4f}",
                                     f"{l:.4f}", f"{c:.4f}", 1000])
                written += 1
            day += timedelta(days=1)


@pytest.fixture
def lab(tmp_path):
    """A small copy of the registered spec, with one symbol and 2024 windows."""
    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    spec["strategy"].update(symbols=["TEST"], train={"start": "2024-01-01", "end": "2024-03-29"},
                            locked={"start": "2024-04-01", "end": "2024-06-28"})
    spec["strategy"]["overfit_checks"]["reality_check_resamples"] = 100
    spec["sample_gates"] = {"min_train_sessions": 50, "min_locked_sessions": 50,
                            "min_locked_trades": 20}
    spec_path = tmp_path / "EXP-0003-small.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    bars = tmp_path / "bars"
    bars.mkdir()
    write_bars(bars / "TEST_5min.csv", date(2024, 1, 1), 128, seed=11)
    return spec_path, bars


def test_train_only_run_never_opens_the_locked_window(lab, tmp_path):
    spec_path, bars = lab
    result = run(spec_path, bars, out_dir=tmp_path / "out")
    sym = result["symbols"][0]
    assert result["verdict"] == sym["verdict"] == "TRAIN_ONLY"
    assert sym["locked"] is None and result["windows"]["locked_opened"] is False
    assert sym["dataset"]["last_day"] <= "2024-03-29"
    assert sym["train"]["sessions"] == 65 and len(sym["train"]["variants"]) == 18
    assert sym["train"]["selected"] in {v["name"] for v in sym["train"]["variants"]}
    assert set(sym["train"]["overfit"]["passed"]) == {"pbo", "reality_check", "deflated_sharpe"}
    assert sym["train"]["overfit"]["pbo"]["splits"] == 12_870
    md_path, json_path = (Path(p) for p in result["report_paths"])
    assert "-train-" in md_path.name and json.loads(json_path.read_text())["verdict"] == "TRAIN_ONLY"
    text = md_path.read_text()
    assert "NOT opened in this run" in text and "### Locked window\n\nNot opened" in text


def test_locked_window_bars_cannot_change_a_train_only_run(lab, tmp_path):
    spec_path, bars = lab
    clean = run(spec_path, bars, write=False)
    other = tmp_path / "poisoned"
    other.mkdir()
    write_bars(other / "TEST_5min.csv", date(2024, 1, 1), 128, seed=11,
               garbage_from=date(2024, 4, 1))
    poisoned = run(spec_path, other, write=False)
    assert poisoned["symbols"][0]["train"] == clean["symbols"][0]["train"]
    assert poisoned["symbols"][0]["dataset"]["fingerprint"] == clean["symbols"][0]["dataset"]["fingerprint"]


def test_unlocking_scores_the_choice_made_on_the_tuning_window(lab, tmp_path):
    spec_path, bars = lab
    closed = run(spec_path, bars, write=False)["symbols"][0]
    result = run(spec_path, bars, out_dir=tmp_path / "out", unlock_test=True)
    sym = result["symbols"][0]
    assert result["verdict"] == "READY_FOR_REVIEW" and result["windows"]["locked_opened"]
    assert sym["train"] == closed["train"]                       # opening it changes no choice
    locked = sym["locked"]
    assert locked["selected"]["name"] == sym["train"]["selected"]
    assert locked["primary"]["name"] == "r30_t2_both"
    assert locked["sessions"] == 63 and len(locked["variants"]) == 18
    assert 0 <= locked["beaten_by_on_sharpe"] <= 17
    assert [item["met"] in (True, False) for item in locked["decision_inputs"]] == [True] * 3
    assert locked["selected_at_stress_cost"]["slippage_bps_per_side"] == 3.0
    assert locked["selected_at_stress_cost"]["total_return"] < locked["selected"]["total_return"]
    assert locked["selected_at_stress_cost"]["trades"] == locked["selected"]["trades"]
    text = Path(result["report_paths"][0]).read_text()
    assert "-locked-" in result["report_paths"][0]
    assert "opened in this run" in text and "decision rule input" in text
    assert render_markdown(result) == text


def test_the_choice_does_not_move_when_only_locked_bars_change(lab, tmp_path):
    spec_path, bars = lab
    other = tmp_path / "other"
    other.mkdir()
    write_bars(other / "TEST_5min.csv", date(2024, 1, 1), 128, seed=11,
               garbage_from=date(2024, 4, 1))
    a = run(spec_path, bars, write=False, unlock_test=True)["symbols"][0]
    b = run(spec_path, other, write=False, unlock_test=True)["symbols"][0]
    assert a["train"] == b["train"] and a["locked"] != b["locked"]


def test_too_little_data_is_reported_as_insufficient(lab):
    spec_path, bars = lab
    spec = json.loads(spec_path.read_text())
    spec["sample_gates"]["min_train_sessions"] = 400
    spec_path.write_text(json.dumps(spec))
    result = run(spec_path, bars, write=False)
    assert result["verdict"] == "INSUFFICIENT_DATA"
    assert result["symbols"][0]["sample_gates"]["min_train_sessions"]["passed"] is False


def test_a_day_one_variant_cannot_measure_is_dropped_for_all(tmp_path):
    spec = load_spec(SPEC_PATH)
    configs = variant_configs(spec["strategy"])
    full = Session(date(2024, 3, 4), tuple(quiet(m) for m in range(570, 960, 5)))
    hole_at_1010 = Session(date(2024, 3, 5), tuple(b for b in full.bars if b.minute != 610))
    series = daily_series([full, hole_at_1010], configs)
    assert series["days"] == ["2024-03-04"]
    assert series["dropped"] == {"incomplete_opening_range": 1}     # only the 60-minute range
    assert {len(v) for v in series["returns"].values()} == {1}


def test_load_spec_rejects_plans_that_would_leak_or_drift(tmp_path):
    base = json.loads(SPEC_PATH.read_text(encoding="utf-8"))

    def rejected(change):
        spec = json.loads(json.dumps(base))
        change(spec)
        path = tmp_path / "spec.json"
        path.write_text(json.dumps(spec))
        with pytest.raises(ValueError):
            load_spec(path)

    rejected(lambda s: s["strategy"].update(kind="long_call"))
    rejected(lambda s: s["strategy"].update(locked={"start": "2024-12-31", "end": "2026-12-31"}))
    rejected(lambda s: s["strategy"].update(primary="r45_t2_both"))
    rejected(lambda s: s["strategy"].update(selection={"metric": "sharpe", "window": "locked"}))
    rejected(lambda s: s["strategy"].update(symbols=[]))
    rejected(lambda s: s["strategy"]["grid"].update(extra=[1]))
    rejected(lambda s: s["strategy"]["grid"].update(direction=[]))
    rejected(lambda s: s.pop("decision_rule"))


# ── the bar downloader ───────────────────────────────────────────────────────

KEY, SECRET = "test-key-id-123", "test-secret-456"


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv(fetcher.KEY_ENV, KEY)
    monkeypatch.setenv(fetcher.SECRET_ENV, SECRET)


def pages_for(days):
    """Fake API pages: one regular bar per 5 minutes, plus one pre-market bar a day."""
    out = []
    for day in days:
        rows = [{"t": f"{day}T12:00:00Z", "o": 99, "h": 99, "l": 99, "c": 99, "v": 1}]
        for m in range(570, 960, 5):
            stamp = datetime.fromisoformat(f"{day}T00:00:00").replace(
                hour=m // 60, minute=m % 60, tzinfo=NEW_YORK).astimezone(timezone.utc)
            rows.append({"t": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": 100, "h": 101,
                         "l": 99.5, "c": 100.5, "v": 10})
        out.append(rows)
    return out


def test_bars_url_points_at_the_market_data_host_only():
    url = fetcher.bars_url("qqq", date(2023, 1, 1), date(2026, 12, 23), 5, "sip", "tok")
    assert url.startswith("https://data.alpaca.markets/v2/stocks/QQQ/bars?")
    for part in ("timeframe=5Min", "feed=sip", "adjustment=raw", "sort=asc", "page_token=tok",
                 "start=2023-01-01T00%3A00%3A00Z", "end=2026-12-23T00%3A00%3A00Z"):
        assert part in url


def test_downloader_source_has_no_way_to_trade():
    source = Path(fetcher.__file__).read_text(encoding="utf-8")
    assert 'method="GET"' in source
    for forbidden in ("paper-api", "api.alpaca.markets/v2/orders", "/orders", "/positions",
                      '"POST"', '"DELETE"', '"PATCH"', '"PUT"'):
        assert forbidden not in source
    assert source.count("alpaca.markets") == source.count("data.alpaca.markets")


def test_fetch_follows_pages_keeps_regular_hours_and_never_writes_the_keys(keys, tmp_path, capsys):
    days = ["2024-03-04", "2024-03-05", "2024-03-06"]
    pages = pages_for(days)
    calls = []

    def transport(url, headers):
        calls.append((url, dict(headers)))
        index = len(calls) - 1
        return {"bars": pages[index],
                "next_page_token": f"page{index + 1}" if index + 1 < len(pages) else None}

    manifest = fetcher.fetch(["qqq"], date(2024, 3, 1), date(2024, 3, 7), tmp_path,
                             min_sessions=3, transport=transport)
    assert len(calls) == 3 and "page_token=page2" in calls[2][0]
    assert calls[0][1]["APCA-API-KEY-ID"] == KEY and calls[0][1]["APCA-API-SECRET-KEY"] == SECRET
    assert all(KEY not in url and SECRET not in url for url, _ in calls)
    sessions = load_sessions(tmp_path / "QQQ_5min.csv")
    assert [s.day.isoformat() for s in sessions] == days
    assert all(len(s.bars) == 78 for s in sessions)                 # pre-market rows left out
    info = manifest["QQQ"]
    assert (info["feed"], info["sessions"], info["rows"]) == ("sip", 3, 234)
    assert (info["first_day"], info["last_day"]) == ("2024-03-04", "2024-03-06")
    written = "".join(p.read_text() for p in tmp_path.iterdir()) + capsys.readouterr().out
    assert KEY not in written and SECRET not in written
    assert sorted(p.name for p in tmp_path.iterdir()) == ["QQQ_5min.csv", "SOURCES.json"]


def test_fetch_falls_back_to_the_single_exchange_feed_and_says_so(keys, tmp_path):
    pages = pages_for(["2024-03-04"])

    def transport(url, headers):
        if "feed=sip" in url:
            raise fetcher.FetchError(403, "subscription does not permit querying recent SIP data")
        return {"bars": pages[0], "next_page_token": None}

    manifest = fetcher.fetch(["GLD"], date(2024, 3, 1), date(2024, 3, 7), tmp_path,
                             min_sessions=1, transport=transport)
    assert manifest["GLD"]["feed"] == "iex"
    assert manifest["GLD"]["feed_note"] == "sip refused with HTTP 403"
    assert json.loads((tmp_path / "SOURCES.json").read_text())["GLD"]["feed"] == "iex"


def test_fetch_does_not_hide_other_errors(keys, tmp_path):
    def transport(url, headers):
        raise fetcher.FetchError(500, "server error")

    with pytest.raises(fetcher.FetchError):
        fetcher.fetch(["SPY"], date(2024, 3, 1), date(2024, 3, 7), tmp_path, transport=transport)
    assert not list(tmp_path.glob("*.csv"))


def test_fetch_refuses_to_keep_a_file_with_too_few_sessions(keys, tmp_path):
    pages = pages_for(["2024-03-04"])
    with pytest.raises(RuntimeError, match="only 1 sessions"):
        fetcher.fetch(["SPY"], date(2024, 3, 1), date(2024, 3, 7), tmp_path, min_sessions=200,
                      transport=lambda url, headers: {"bars": pages[0], "next_page_token": None})
    assert not list(tmp_path.glob("SPY*"))


def test_fetch_without_keys_stops_before_any_request(monkeypatch, tmp_path):
    monkeypatch.delenv(fetcher.KEY_ENV, raising=False)
    monkeypatch.delenv(fetcher.SECRET_ENV, raising=False)
    called = []
    with pytest.raises(RuntimeError, match="ALPACA_API_KEY and ALPACA_SECRET_KEY"):
        fetcher.fetch(["SPY"], date(2024, 3, 1), date(2024, 3, 7), tmp_path / "out",
                      transport=lambda url, headers: called.append(url))
    assert not called and not (tmp_path / "out").exists()
