"""Tests for the strategy lab on synthetic series (no network, no database)."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from research.run_experiment import load_spec as load_telemetry_spec
from research.strategy_lab import pricing, report
from research.strategy_lab.long_call import (
    LongCallConfig, Trade, non_overlapping, run_long_call)
from research.strategy_lab.run_strategy import build_config, load_spec, run
from research.strategy_lab.series import Bar, align, fingerprint, load_series

SPEC_PATH = Path("research/experiments/EXP-0002-spy-short-dated-otm-calls.json")


def make_bars(closes, vol=16.0, start=date(2020, 1, 1)):
    return [Bar(start + timedelta(days=i), float(c), vol) for i, c in enumerate(closes)]


# ── pricing ──────────────────────────────────────────────────────────────────

def test_call_price_matches_textbook_value():
    # Black-Scholes, S=K=100, 1 year, 20% vol, 5% rate, no dividends.
    price = pricing.call_price(100, 100, 1.0, 0.20, carry=0.05, rate=0.05)
    assert price == pytest.approx(10.4506, abs=1e-4)


def test_call_price_at_expiry_is_intrinsic():
    assert pricing.call_price(105, 100, 0.0, 0.2) == 5.0
    assert pricing.call_price(95, 100, 0.0, 0.2) == 0.0


def test_call_price_falls_as_strike_rises_and_delta_is_bounded():
    prices = [pricing.call_price(100, k, 0.1, 0.2) for k in (90, 100, 110, 120)]
    assert prices == sorted(prices, reverse=True)
    for k in (60, 100, 140):
        assert 0.0 <= pricing.call_delta(100, k, 0.1, 0.2) <= 1.0


def test_strike_solvers_round_trip():
    strike = pricing.strike_for_premium(600, 1.0, 26 / 252, 0.12, carry=0.02, rate=0.03)
    assert strike > 600
    assert pricing.call_price(600, strike, 26 / 252, 0.12, 0.02, 0.03) == pytest.approx(1.0, abs=1e-6)
    strike = pricing.strike_for_delta(600, 0.30, 26 / 252, 0.12)
    assert pricing.call_delta(600, strike, 26 / 252, 0.12) == pytest.approx(0.30, abs=1e-6)


def test_pricing_rejects_bad_inputs():
    with pytest.raises(ValueError):
        pricing.call_price(0, 100, 1, 0.2)
    with pytest.raises(ValueError):
        pricing.strike_for_premium(100, 0, 1, 0.2)
    with pytest.raises(ValueError):
        pricing.strike_for_delta(100, 1.5, 1, 0.2)


# ── series ───────────────────────────────────────────────────────────────────

def test_load_series_reads_fred_stooq_and_cboe_layouts(tmp_path):
    fred = tmp_path / "fred.csv"
    fred.write_text("observation_date,SP500\n2024-01-02,4742.83\n2024-01-03,.\n2024-01-04,4688.68\n")
    stooq = tmp_path / "stooq.csv"
    stooq.write_text("Date,Open,High,Low,Close,Volume\n2024-01-04,1,2,0.5,4688.68,9\n2024-01-02,1,2,0.5,4742.83,9\n")
    cboe = tmp_path / "cboe.csv"
    cboe.write_text("DATE,OPEN,HIGH,LOW,CLOSE\n01/02/2024,13.2,14.2,13.1,13.20\n01/04/2024,14.0,14.5,13.6,14.13\n")

    assert load_series(fred) == [(date(2024, 1, 2), 4742.83), (date(2024, 1, 4), 4688.68)]
    assert load_series(stooq) == load_series(fred)          # sorted, close column
    bars = align(load_series(fred), load_series(cboe))
    assert [b.vol_index for b in bars] == [13.20, 14.13]
    assert len(fingerprint(bars)) == 16


def test_load_series_rejects_empty_files(tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("date,value\n")
    with pytest.raises(ValueError):
        load_series(empty)


# ── backtest ─────────────────────────────────────────────────────────────────

def test_config_requires_exactly_one_selector():
    with pytest.raises(ValueError):
        LongCallConfig(name="none")
    with pytest.raises(ValueError):
        LongCallConfig(name="two", otm_pct=0.05, target_delta=0.3)


def test_flat_market_out_of_the_money_calls_all_expire_worthless():
    cfg = LongCallConfig(name="flat", otm_pct=0.05, dte_trading_days=10)
    trades, skipped = run_long_call(make_bars([6000.0] * 60), cfg)
    assert skipped == 0 and len(trades) == 50
    assert all(t.exit_reason == "expired_worthless" and t.net_multiple == 0.0 for t in trades)
    summary = report.summarize(trades)
    assert summary["expired_worthless"]["rate"] == 1.0
    assert summary["return_on_premium"] == -1.0
    assert summary["longest_losing_streak"] == 50


def test_payoff_and_cost_arithmetic_on_a_known_move():
    # Index 6000 -> ETF-like 600. Strike 5% out = 630. Underlying ends at 660.
    closes = [6000.0] * 5 + [6600.0] * 6
    cfg = LongCallConfig(name="jump", otm_pct=0.05, dte_trading_days=10, entry_every_n_days=100,
                         half_spread_pct=0.02, fee_per_contract=0.65)
    (trade,), _ = run_long_call(make_bars(closes), cfg)
    assert trade.strike == 630.0
    assert trade.exit_reason == "expired_in_the_money"
    assert trade.entry_cost == pytest.approx(trade.premium * 1.02 * 100 + 0.65, abs=0.01)
    assert trade.proceeds == pytest.approx(30.0 * 0.98 * 100 - 0.65, abs=0.01)   # $2,939.35
    # entry_cost is stored rounded to cents, so compare with a relative tolerance.
    assert trade.net_multiple == pytest.approx(trade.proceeds / trade.entry_cost, rel=2e-3)
    assert trade.expiry_move_pct == pytest.approx(0.10)
    # The move that pays exactly 5x sits above the strike and below this outcome.
    assert 0.05 < trade.move_needed_5x_pct < 0.10


def test_contract_selection_never_reads_later_bars():
    base = [6000.0 + 3 * i for i in range(80)]
    changed = base[:20] + [c * 1.5 for c in base[20:]]
    cfg = LongCallConfig(name="lookahead", target_premium_pct=0.0015, dte_trading_days=20,
                         entry_every_n_days=5)
    a, _ = run_long_call(make_bars(base), cfg)
    b, _ = run_long_call(make_bars(changed), cfg)
    # Entries at bars 0..19 see identical history, so the contract must be identical
    # even though everything after bar 19 differs.
    for first, second in zip(a[:4], b[:4]):
        assert (first.entry_date, first.strike, first.premium, first.entry_cost) == (
            second.entry_date, second.strike, second.premium, second.entry_cost)
    assert a[0].proceeds != b[0].proceeds


def test_profit_target_exits_before_expiry():
    closes = [6000.0] * 3 + [6900.0] * 30
    hold = LongCallConfig(name="hold", otm_pct=0.05, dte_trading_days=20, entry_every_n_days=100)
    take = LongCallConfig(name="take", otm_pct=0.05, dte_trading_days=20, entry_every_n_days=100,
                          profit_target_multiple=5.0)
    (held,), _ = run_long_call(make_bars(closes), hold)
    (taken,), _ = run_long_call(make_bars(closes), take)
    assert held.exit_reason == "expired_in_the_money" and held.exit_date == held.expiry_date
    assert taken.exit_reason == "profit_target" and taken.exit_date < taken.expiry_date
    assert taken.net_multiple >= 5.0


def test_cheap_entries_are_skipped_and_counted():
    cfg = LongCallConfig(name="far", otm_pct=0.60, dte_trading_days=5, min_premium=0.05)
    trades, skipped = run_long_call(make_bars([6000.0] * 20), cfg)
    assert trades == [] and skipped == 15


def test_non_overlapping_sample_has_no_overlapping_holds():
    cfg = LongCallConfig(name="daily", otm_pct=0.02, dte_trading_days=7)
    trades, _ = run_long_call(make_bars([6000.0 + i for i in range(60)]), cfg)
    sample = non_overlapping(trades)
    assert len(sample) == 8
    for earlier, later in zip(sample, sample[1:]):
        assert later.entry_date >= earlier.expiry_date


# ── summary ──────────────────────────────────────────────────────────────────

def _trade(entry, cost, proceeds, reason="expired_worthless", max_mark=1.0):
    return Trade(entry_date=entry, expiry_date=entry, exit_date=entry, spot=600, vol_index=16,
                 implied_vol=0.12, strike=630, otm_pct=0.05, delta=0.1, premium=1.0,
                 entry_cost=cost, proceeds=proceeds, net_multiple=round(proceeds / cost, 4),
                 expiry_move_pct=0.0, move_needed_5x_pct=0.06, max_mark_multiple=max_mark,
                 exit_reason=reason)


def test_summary_counts_streaks_drawdown_and_years():
    trades = [
        _trade("2023-01-03", 100, 0),
        _trade("2023-02-07", 100, 0),
        _trade("2023-03-14", 100, 600, "expired_in_the_money", 6.5),
        _trade("2024-01-09", 100, 0),
        _trade("2024-02-13", 100, 50, "expired_in_the_money"),
    ]
    s = report.summarize(trades)
    assert s["n"] == 5
    assert s["expired_worthless"]["rate"] == 0.6
    assert s["lost_money"]["rate"] == 0.8          # the $50 exit still lost money
    assert s["exit_at_5x_or_more"]["rate"] == 0.2
    assert s["touched_5x_mark"]["rate"] == 0.2
    assert s["net_pnl"] == 150.0 and s["return_on_premium"] == 0.3
    assert s["longest_losing_streak"] == 2
    assert s["max_drawdown_dollars"] == 200.0
    assert s["mean_net_return"]["mean"] == pytest.approx(0.3)
    assert s["median_net_return"] == -1.0
    assert s["by_year"]["2023"]["net_pnl"] == 300.0 and s["by_year"]["2024"]["net_pnl"] == -150.0
    assert s["positive_year_share"] == 0.5
    assert report.summarize([]) == {"n": 0}


# ── spec + runner ────────────────────────────────────────────────────────────

def test_registered_spec_is_valid_for_both_loaders():
    spec = load_spec(SPEC_PATH)
    assert spec["class"] == "D" and spec["strategy"]["primary"] in spec["strategy"]["decision_band"]
    assert load_telemetry_spec(SPEC_PATH)["id"] == "EXP-0002"   # registry contract still holds
    assert all(spec["leakage_checklist"].values())


def test_reference_dollar_premium_scales_with_the_last_close():
    bars = make_bars([3000.0, 6000.0])
    cfg = build_config({"price_scale": 0.1}, {"name": "x", "target_premium_ref_dollars": 1.0}, bars)
    assert cfg.target_premium_pct == pytest.approx(1.0 / 600.0)


def test_load_spec_rejects_broken_specs(tmp_path):
    spec = json.loads(SPEC_PATH.read_text())
    spec["strategy"]["primary"] = "not-a-variant"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(spec))
    with pytest.raises(ValueError):
        load_spec(bad)
    bad.write_text(json.dumps({"id": "EXP-9999"}))
    with pytest.raises(ValueError):
        load_spec(bad)


def _write_series(tmp_path, sessions):
    start = date(2015, 1, 1)
    days = [start + timedelta(days=i) for i in range(sessions)]
    spx = tmp_path / "spx.csv"
    vix = tmp_path / "vix.csv"
    spx.write_text("Date,Close\n" + "\n".join(
        f"{d.isoformat()},{4000 + 800 * ((i % 90) / 90):.2f}" for i, d in enumerate(days)))
    vix.write_text("DATE,OPEN,HIGH,LOW,CLOSE\n" + "\n".join(
        f"{d.strftime('%m/%d/%Y')},15,16,14,15.5" for d in days))
    return spx, vix


def test_runner_writes_reports_and_gates_small_samples(tmp_path):
    spx, vix = _write_series(tmp_path, 300)
    result = run(SPEC_PATH, spx, vix, out_dir=tmp_path / "out")
    assert result["verdict"] == "INSUFFICIENT_DATA"            # 300 days cannot clear the gates
    md_path, json_path = map(Path, result["report_paths"])
    assert md_path.exists() and json_path.exists()
    assert "Entry prices are modeled" in md_path.read_text()
    assert json.loads(json_path.read_text())["primary"] == "one_dollar_iv075"

    spx, vix = _write_series(tmp_path, 2400)
    result = run(SPEC_PATH, spx, vix, write=False)
    assert result["verdict"] == "READY_FOR_REVIEW"
    assert {v["name"] for v in result["variants"]} >= {"one_dollar_iv075", "at_the_money_iv090"}
    assert "report_paths" not in result


def test_runner_requires_overlapping_sessions(tmp_path):
    spx = tmp_path / "spx.csv"
    vix = tmp_path / "vix.csv"
    spx.write_text("Date,Close\n2020-01-02,3000\n")
    vix.write_text("Date,Close\n2021-01-04,20\n")
    with pytest.raises(ValueError):
        run(SPEC_PATH, spx, vix, write=False)
