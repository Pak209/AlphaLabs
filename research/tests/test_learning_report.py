"""Learning report: closed paper-trade results by group, with honest readings.

Fabricated trades on the real schema (alpha_lab.database.init_db). The report
must be read-only, must ignore dry-run and still-open rows, must sign shorts
correctly, and must refuse to give a reading below the minimum sample.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from alpha_lab.database import connect, init_db
from research import learning_report, telemetry


def insert_trade(conn, *, ticker="NVDA", side="buy", entry=100.0, exit_price=102.0, status="closed",
                 dry_run=0, asset_type="equity", composite=75.0, tier="tradeable", source="catalyst_radar",
                 strategies=("breakout",), option_type=None, strike=None, dte=None, spot=None,
                 closed_at="2026-12-10 18:00:00", pl=None):
    idea_id = conn.execute(
        "INSERT INTO alpha_ideas (ticker, asset_type, bias, confidence, timeframe, thesis, source, timestamp) "
        "VALUES (?, ?, ?, 0.8, 'intraday', 'fixture', ?, '2026-12-09T14:00:00Z')",
        (ticker, asset_type, "bearish" if side == "sell" else "bullish", source),
    ).lastrowid
    for name in strategies:
        conn.execute("INSERT OR IGNORE INTO strategies (name) VALUES (?)", (name,))
        strategy_id = conn.execute("SELECT id FROM strategies WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT INTO idea_strategies (idea_id, strategy_id) VALUES (?, ?)", (idea_id, strategy_id))
    direction = -1 if side == "sell" else 1
    realized = pl if pl is not None else round((exit_price - entry) * direction * 5, 2)
    conn.execute(
        "INSERT INTO trades (idea_id, ticker, side, quantity, notional, entry_price, exit_price, realized_pl, "
        "status, dry_run, asset_type, alpha_composite, alpha_tier, option_type, strike, dte, "
        "entry_underlying_price, closed_at) VALUES (?, ?, ?, 5, 500, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (idea_id, ticker, side, entry, exit_price if status == "closed" else None,
         realized if status == "closed" else 0, status, dry_run, asset_type, composite, tier,
         option_type, strike, dte, spot, closed_at if status == "closed" else None),
    )
    conn.commit()


@pytest.fixture()
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "learning.sqlite3")
    init_db(path)
    return path


def rows_by_group(report, name):
    return {row["group"]: row for row in report["groups"][name]["rows"]}


def test_empty_book_says_so(db):
    report = learning_report.run(db_path=db, write=False)
    assert report["overall"] is None and report["dataset"]["closed_trades"] == 0
    assert "No paper trade has closed yet" in report["markdown"]


def test_only_closed_paper_trades_count_and_shorts_are_signed(db):
    with connect(db) as conn:
        insert_trade(conn, entry=100.0, exit_price=104.0)                           # long, +4%
        insert_trade(conn, ticker="TSLA", side="sell", entry=100.0, exit_price=95.0)  # short, +5%
        insert_trade(conn, ticker="AMD", side="sell", entry=100.0, exit_price=103.0)  # short, -3%
        insert_trade(conn, ticker="MSFT", status="paper_open")                      # still open
        insert_trade(conn, ticker="META", dry_run=1, exit_price=150.0)              # simulated only

    report = learning_report.run(db_path=db, write=False)

    assert report["dataset"]["closed_trades"] == 3 and report["dataset"]["open_trades"] == 1
    overall = report["overall"]
    assert overall["trades"] == 3 and overall["wins"] == 2
    assert overall["mean_return_pct"]["mean"] == pytest.approx(2.0)                 # (4 + 5 - 3) / 3
    assert overall["total_pl"] == pytest.approx(20.0 + 25.0 - 15.0)
    assert overall["reading"] == "too few trades to judge"
    direction = rows_by_group(report, "direction")
    assert direction["short"]["trades"] == 2 and direction["long"]["trades"] == 1
    assert direction["short"]["mean_return_pct"]["mean"] == pytest.approx(1.0)
    assert "Fewer than 30 trades have closed" in report["markdown"]


def test_readings_follow_the_stated_rules(db):
    with connect(db) as conn:
        for i in range(30):          # all above zero, tight spread -> ahead
            insert_trade(conn, ticker="NVDA", exit_price=102.0 + (i % 3) * 0.5, composite=78.0,
                         strategies=("winner",), source="catalyst_radar")
        for i in range(30):          # all below zero -> behind
            insert_trade(conn, ticker="AMD", exit_price=98.0 - (i % 3) * 0.5, composite=55.0, tier="watchlist",
                         strategies=("loser",), source="daily_market_brief")
        for i in range(30):          # alternating -> interval straddles zero
            insert_trade(conn, ticker="MSFT", exit_price=103.0 if i % 2 else 97.0, composite=64.0,
                         tier="watchlist", strategies=("coin flip",), source="after_hours_btc")
        for i in range(29):          # one short of the minimum
            insert_trade(conn, ticker="META", exit_price=110.0, composite=85.0, tier="high_conviction",
                         strategies=("thin",), source="manual")

    report = learning_report.run(db_path=db, write=False)

    strategy = rows_by_group(report, "strategy")
    assert strategy["winner"]["reading"] == "ahead so far"
    assert strategy["loser"]["reading"] == "behind so far"
    assert strategy["coin flip"]["reading"] == "no clear edge"
    assert strategy["thin"]["reading"] == "too few trades to judge"
    lane = rows_by_group(report, "lane")
    assert lane["shares: passed the alpha gate"]["trades"] == 59
    assert lane["shares: below the alpha gate"]["trades"] == 60
    bands = rows_by_group(report, "composite_band")
    assert {band: bands[band]["trades"] for band in bands} == {
        "70 to 80": 30, "50 to 60": 30, "60 to 70": 30, "80 and up": 29}
    assert rows_by_group(report, "source")["daily_market_brief"]["reading"] == "behind so far"


def test_a_trade_counts_under_each_of_its_strategy_tags(db):
    with connect(db) as conn:
        insert_trade(conn, strategies=("breakout", "learning funnel"))
        insert_trade(conn, ticker="AMD", strategies=())
    strategy = rows_by_group(learning_report.run(db_path=db, write=False), "strategy")
    assert strategy["breakout"]["trades"] == 1 and strategy["learning funnel"]["trades"] == 1
    assert strategy["untagged"]["trades"] == 1


def test_option_styles_are_read_from_expiry_and_strike_distance(db):
    with connect(db) as conn:
        insert_trade(conn, ticker="NVDA260821C00180000", asset_type="option", entry=4.0, exit_price=6.0,
                     option_type="call", strike=180.0, dte=10, spot=179.0, pl=200.0)
        insert_trade(conn, ticker="NVDA260918C00190000", asset_type="option", entry=1.0, exit_price=0.4,
                     option_type="call", strike=190.0, dte=35, spot=180.0, pl=-60.0)
        insert_trade(conn, ticker="SPY260918P00650000", asset_type="option", entry=2.0, exit_price=1.0,
                     option_type="put", strike=650.0, dte=35, spot=700.0, pl=-100.0)
        insert_trade(conn, ticker="AMD")

    report = learning_report.run(db_path=db, write=False)

    styles = rows_by_group(report, "option_style")
    assert set(styles) == {"2 weeks or less, at the money", "3 to 8 weeks, out of the money"}
    assert styles["3 to 8 weeks, out of the money"]["trades"] == 2          # the far call and the far put
    assert styles["2 weeks or less, at the money"]["mean_return_pct"]["mean"] == pytest.approx(50.0)
    assert rows_by_group(report, "asset_class")["options"]["total_pl"] == pytest.approx(40.0)
    direction = rows_by_group(report, "direction")
    assert direction["calls"]["trades"] == 2 and direction["puts"]["trades"] == 1
    # The alpha-gate comparison keeps options apart from shares; score bands are shares only.
    assert set(rows_by_group(report, "lane")) == {"options: passed the alpha gate", "shares: passed the alpha gate"}
    assert sum(row["trades"] for row in report["groups"]["composite_band"]["rows"]) == 1


def test_since_filter_and_stable_fingerprint(db):
    with connect(db) as conn:
        insert_trade(conn, closed_at="2026-12-05 18:00:00")
        insert_trade(conn, ticker="AMD", closed_at="2026-12-12 18:00:00")
    full = learning_report.run(db_path=db, write=False)
    recent = learning_report.run(db_path=db, write=False, since="2026-12-10")
    assert full["dataset"]["closed_trades"] == 2 and recent["dataset"]["closed_trades"] == 1
    assert full["dataset"]["fingerprint"] != recent["dataset"]["fingerprint"]
    assert full["dataset"]["fingerprint"] == learning_report.run(db_path=db, write=False)["dataset"]["fingerprint"]


def test_report_is_read_only_and_writes_files_only_where_told(db, tmp_path):
    with connect(db) as conn:
        insert_trade(conn)
    conn = telemetry.connect_readonly(db)
    try:
        learning_report.build_report(conn)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM trades")
    finally:
        conn.close()
    out = tmp_path / "out"
    report = learning_report.run(db_path=db, out_dir=out)
    written = sorted(p.suffix for p in out.iterdir())
    assert written == [".json", ".md"] and Path(report["written_to"]).exists()
    assert learning_report.main(["--db", str(tmp_path / "missing.sqlite3"), "--no-write"]) == 2


def test_unreconciled_rows_carry_no_result_and_are_left_out(db):
    """A row the exit pass retired (no broker position stood behind it) has an
    unknown outcome, so it must not appear as a closed trade or as an open one."""
    with connect(db) as conn:
        insert_trade(conn, entry=100.0, exit_price=104.0)
        insert_trade(conn, ticker="AMD", status="unreconciled")
        insert_trade(conn, ticker="NVDA270115C00180000", asset_type="option", status="unreconciled")
        conn.execute("UPDATE trades SET realized_pl = NULL WHERE status = 'unreconciled'")
        conn.commit()

    report = learning_report.run(db_path=db, write=False)

    assert report["dataset"]["closed_trades"] == 1
    assert report["dataset"]["open_trades"] == 0
    assert report["dataset"]["left_out_no_result"] == 2
    assert report["dataset"]["left_out_options"] == 1
    assert report["overall"]["total_pl"] == pytest.approx(20.0)
    assert "2 more paper trade(s) ended without a usable result" in report["markdown"]
    assert "Option contracts among them: 1." in report["markdown"]
    assert "too favourable" in report["markdown"]
