"""Learning mode (docs/LEARNING_MODE.md): one switch that trades the paper account widely.

Contract under test:

* Off (the default) changes nothing: the standing gates still block.
* On, paper orders are placed for ideas the alpha gate would have blocked,
  at the learning size, labelled with their lane, with the gate still
  recorded as telemetry.
* On never widens the things that are not about measuring: a neutral idea, a
  reviewer-rejected idea, the daily trade cap and the hard config ceilings all
  still stop an order.
* The learning rules reach a real order only while the scheduler is armed.
  Unarmed, an order placed by hand meets the standing gates.
* On, every position gets an exit: stop, target, time limit, and for options
  a close before expiry. A trade row is settled only on a real fill, and a row
  no broker position stands behind is retired without a result.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alpha_lab import learning
from alpha_lab.catalysts import LEARNING_FUNNEL_TAG, SAMPLE_CATALYSTS, get_catalyst_radar
from alpha_lab.database import connect
from alpha_lab.live_sources import DEFAULT_WATCHLIST
from alpha_lab.market_data import TRENDING_STOCK_UNIVERSE
from alpha_lab.repository import AlphaLabRepository
from alpha_lab.service import AlphaLabService
from alpha_lab.tests.test_alpha_lab import (
    crypto_market_payload, force_alpha, idea_payload, service,
)
from paper_trader.alpaca_client import AlpacaSafetyError
from paper_trader.config import ConfigError, load_config
from paper_trader.simulated_broker import SimulatedPaperBroker

CONFIG = "alpha_lab/config.example.json"


def learning_lab(tmp_path, monkeypatch, *, on=True, armed=True, config_path=None, broker=None):
    """A service wired to one simulated broker, with the switches set."""
    for name in ("ALPHALAB_LEARNING_OPTIONS", "ALPHALAB_LEARNING_CRYPTO",
                 "ALPHALAB_REQUIRE_PAPER_APPROVAL", "ALPHALAB_REQUIRE_OPTION_APPROVAL",
                 "ALPHALAB_OPTIONS_AUTOMATION", "ALPHALAB_EXIT_MANAGEMENT"):
        monkeypatch.delenv(name, raising=False)
    if on:
        monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "on")
    else:
        monkeypatch.delenv("ALPHALAB_LEARNING_MODE", raising=False)
    if armed:
        monkeypatch.setenv("ALPHALAB_SCHEDULER_MODE", "paper")
        monkeypatch.setenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "true")
    else:
        monkeypatch.setenv("ALPHALAB_SCHEDULER_MODE", "dry_run")
        monkeypatch.delenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", raising=False)
    lab = AlphaLabService(
        db_path=str(tmp_path / "learning.sqlite3"),
        risk_config_path=config_path or CONFIG,
        audit_log_path=str(tmp_path / "audit.jsonl"),
    )
    broker = broker or SimulatedPaperBroker()
    monkeypatch.setattr(lab, "_broker", lambda dry_run=True: broker)
    return lab, broker


def contract(symbol="NVDA260821C00180000", cost=180.0):
    # Priced to fit the learning option cap ($200 a contract) unless a test asks otherwise.
    return {"contract_symbol": symbol, "underlying": symbol[:4], "option_type": "call",
            "strike": 180.0, "expiry": "2026-08-21", "dte": 10, "underlying_price": 178.0,
            "bid": 1.7, "ask": 1.8, "mid": 1.75, "spread_pct": 5.7, "estimated_cost_usd": cost}


def last_audit(lab) -> dict:
    with connect(lab.db_path) as conn:
        row = conn.execute("SELECT * FROM execution_audit ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row)


def alpha_gate(result) -> dict:
    return next(g for g in result["gate_results"] if g["gate"] == "alpha_composite_tier")


# ─── the switch itself ───────────────────────────────────────────────────────

def test_off_by_default_and_standing_profiles(monkeypatch):
    monkeypatch.delenv("ALPHALAB_LEARNING_MODE", raising=False)
    assert learning.learning_mode() is False
    assert learning.risk_profile("equity") == "default"
    assert learning.risk_profile("option") == "default"
    assert learning.risk_profile("crypto") == "crypto"
    assert learning.feature_enabled("options") is False
    assert learning.status()["summary"].startswith("off")


@pytest.mark.parametrize("value,expected", [("on", True), ("ON", True), ("true", True),
                                            ("off", False), ("", False), ("paper", False),
                                            ("wind_down", False)])
def test_only_explicit_on_values_switch_it_on(monkeypatch, value, expected):
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", value)
    assert learning.learning_mode() is expected


def test_on_selects_learning_profiles_and_features_can_be_held_back(monkeypatch):
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "on")
    assert learning.risk_profile("equity") == "learning"
    assert learning.risk_profile("option") == "learning_option"
    assert learning.risk_profile("crypto") == "learning_crypto"
    assert learning.feature_enabled("options") is True
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    assert learning.feature_enabled("options") is False
    assert learning.feature_enabled("crypto") is True


def test_a_mistyped_feature_switch_turns_the_feature_off_not_on(monkeypatch):
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "on")
    for value in ("disabled", "none", "0ff", ""):
        monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", value)
        assert learning.feature_enabled("options") is False, value
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "ON")
    assert learning.feature_enabled("options") is True


def test_learning_rules_reach_a_real_order_only_when_armed(monkeypatch):
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "on")
    monkeypatch.setenv("ALPHALAB_SCHEDULER_MODE", "dry_run")
    monkeypatch.delenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", raising=False)
    assert learning.applies(dry_run=True) is True          # previews follow the mode
    assert learning.applies(dry_run=False) is False        # real orders do not
    assert learning.risk_profile("equity", dry_run=False) == "default"
    assert learning.risk_profile("crypto", dry_run=False) == "crypto"
    status = learning.status()
    assert status["learning_mode"] is True and status["places_orders"] is False
    assert "standing gates" in status["summary"]

    from alpha_lab import scheduler
    safety = scheduler.scheduler_safety_status()
    assert safety["learning_mode"] is True
    assert safety["learning_mode_places_orders"] is False
    assert safety["paper_trades_can_be_triggered_by_scheduler"] is False

    monkeypatch.setenv("ALPHALAB_SCHEDULER_MODE", "paper")
    monkeypatch.setenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "true")
    assert learning.applies(dry_run=False) is True
    assert learning.risk_profile("equity", dry_run=False) == "learning"


def test_unarmed_manual_order_meets_the_standing_gates(tmp_path, monkeypatch):
    """Learning mode on, scheduler not armed: the dashboard's paper-trade button
    must behave exactly as it does with the mode off."""
    lab, broker = learning_lab(tmp_path, monkeypatch, armed=False)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())

    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    blocked = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)
    assert blocked["action"] == "paper_execution_blocked" and broker.orders == []
    assert alpha_gate(blocked)["enforced"] is True
    assert "lane" not in blocked and "learning_mode" not in blocked

    # An idea below the standing confidence floor is refused by the engine.
    low = lab.place_trade(lab.create_idea({**idea_payload(), "confidence": 0.65, "thesis": "low"})["id"],
                          dry_run=False)
    assert low["accepted"] is False and low["first_failed_gate"] == "confidence"

    # An option order still waits for the human approval tap.
    option = lab.place_trade(lab.create_idea({**idea_payload(), "thesis": "opt"})["id"],
                             dry_run=False, as_option=True)
    assert option["action"] == "needs_human_approval" and broker.orders == []

    # An idea that clears the standing gates trades at the standing size,
    # with no option leg and no learning label.
    force_alpha(lab, monkeypatch, tier="tradeable", composite=74.0)
    placed = lab.place_trade(lab.create_idea({**idea_payload(), "thesis": "good"})["id"], dry_run=False)
    assert placed["accepted"] is True and "paired_option" not in placed
    assert [o["symbol"] for o in broker.orders] == ["NVDA"]
    assert broker.orders[0]["notional"] == 1900.0
    assert "lane" not in placed and "learning_mode" not in placed
    assert "learning_mode" not in json.loads(last_audit(lab)["payload_json"])["_execution"]

    # A preview, by contrast, shows what the learning rules would do.
    preview = lab.place_trade(lab.create_idea({**idea_payload(), "ticker": "AMD", "thesis": "p"})["id"],
                              dry_run=True)
    assert preview["learning_mode"] is True and preview["risk_profile"] == "learning"
    assert len(broker.orders) == 1


# ─── risk profiles ───────────────────────────────────────────────────────────

def test_learning_profiles_trade_more_names_more_often_at_smaller_size():
    default = load_config(CONFIG)
    learn = load_config(CONFIG, profile="learning")
    assert learn.min_confidence < default.min_confidence
    assert learn.max_trades_per_day > default.max_trades_per_day
    assert learn.max_position_size_usd < default.max_position_size_usd
    assert default.approved_tickers <= learn.approved_tickers
    # Exit distances and the daily drawdown stop are NOT loosened.
    assert learn.stop_loss_pct == default.stop_loss_pct
    assert learn.take_profit_pct == default.take_profit_pct
    assert learn.max_daily_drawdown_pct == default.max_daily_drawdown_pct

    crypto = load_config(CONFIG, profile="crypto")
    learn_crypto = load_config(CONFIG, profile="learning_crypto")
    assert learn_crypto.approved_tickers == crypto.approved_tickers
    assert learn_crypto.max_daily_drawdown_pct == crypto.max_daily_drawdown_pct
    # One shared daily counter, so the learning caps must agree.
    assert learn_crypto.max_trades_per_day == learn.max_trades_per_day
    # The option cap is its own number: the most one contract may cost, which
    # is also the most that trade can lose.
    assert load_config(CONFIG, profile="learning_option").max_position_size_usd == 200.0


def test_a_coin_the_paper_account_never_fills_is_in_neither_crypto_list():
    """HYPE/USD: Alpaca's paper account takes the order and never fills it."""
    from alpha_lab.market_data import CRYPTO_ALLOWLIST

    assert "HYPE/USD" not in CRYPTO_ALLOWLIST                       # the scanner does not look at it
    for profile in ("crypto", "learning_crypto"):
        approved = load_config(CONFIG, profile=profile).approved_tickers
        assert not {"HYPE/USD", "HYPEUSD"} & approved, profile      # the gate would refuse it anyway
    # Every coin the scanner looks at can pass the gate.
    assert set(CRYPTO_ALLOWLIST) <= load_config(CONFIG, profile="learning_crypto").approved_tickers


def test_learning_watchlist_covers_every_name_the_scanners_emit():
    approved = load_config(CONFIG, profile="learning").approved_tickers
    assert set(TRENDING_STOCK_UNIVERSE) <= approved
    assert set(DEFAULT_WATCHLIST) <= approved


def test_hard_ceilings_still_bind_a_learning_overlay(tmp_path):
    data = json.loads(Path(CONFIG).read_text())
    data["learning"]["risk"]["max_equity_pct_per_trade"] = 0.5
    path = tmp_path / "too_big.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="max_equity_pct_per_trade"):
        load_config(path, profile="learning")
    assert load_config(path).max_equity_pct_per_trade == 0.02   # standing profile untouched


def test_learning_profile_fails_closed_when_not_configured(tmp_path):
    data = json.loads(Path(CONFIG).read_text())
    del data["learning"]
    path = tmp_path / "no_learning.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="no usable 'learning.risk' block"):
        load_config(path, profile="learning")
    with pytest.raises(ConfigError, match="profile must be one of"):
        load_config(path, profile="anything_else")
    assert load_config(path).max_position_size_usd == 1900.0     # standing profiles still load


@pytest.mark.parametrize("profile,block,damage", [
    ("learning", "risk", "delete"),
    ("learning", "risk", "rename"),
    ("learning", "risk", "not_a_dict"),
    ("learning", "risk", "empty"),
    ("learning_option", "option_risk", "delete"),
    ("learning_option", "risk", "delete"),
    ("learning_crypto", "crypto_risk", "empty"),
])
def test_a_damaged_learning_block_never_falls_back_to_standing_limits(tmp_path, profile, block, damage):
    """Without this, a typo would trade the standing size ($1,900) with the
    alpha gate and approvals switched off."""
    data = json.loads(Path(CONFIG).read_text())
    if damage == "delete":
        del data["learning"][block]
    elif damage == "rename":
        data["learning"][block + "_limits"] = data["learning"].pop(block)
    elif damage == "not_a_dict":
        data["learning"][block] = "see above"
    else:
        data["learning"][block] = {}
    path = tmp_path / "damaged.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match=f"no usable 'learning.{block}' block"):
        load_config(path, profile=profile)


# ─── Loss caps: the dollar stop for the day, the option cost cap, the option stop ───

def test_shipped_loss_caps():
    """The three numbers that bound a learning-mode loss, as shipped."""
    for profile in ("learning", "learning_option", "learning_crypto"):
        assert load_config(CONFIG, profile=profile).max_daily_loss_usd == 300.0
    # The standing profiles keep the percentage stop only.
    assert load_config(CONFIG).max_daily_loss_usd is None
    assert load_config(CONFIG, profile="crypto").max_daily_loss_usd is None
    assert load_config(CONFIG, profile="learning_option").max_position_size_usd == 200.0
    assert learning.settings(CONFIG)["options"]["stop_loss_pct"] == 0.3
    assert learning.status(CONFIG)["loss_caps"] == {
        "max_daily_loss_usd": 300, "option_max_cost_usd": 200, "option_stop_loss_pct": 0.3}


@pytest.mark.parametrize("profile,block", [("learning", "risk"), ("learning_option", "risk"),
                                           ("learning_crypto", "crypto_risk")])
def test_a_learning_profile_without_the_dollar_day_stop_does_not_load(tmp_path, profile, block):
    """A misspelled or deleted key must not leave the mode trading under the
    percentage stop alone (3% of the account, far more dollars)."""
    data = json.loads(Path(CONFIG).read_text())
    data["learning"][block]["max_daily_loss"] = data["learning"][block].pop("max_daily_loss_usd")
    path = tmp_path / "no_day_stop.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match=f"learning profile '{profile}' must set max_daily_loss_usd"):
        load_config(path, profile=profile)
    assert load_config(path).max_daily_loss_usd is None           # standing profiles still load


@pytest.mark.parametrize("bad", [0, -50, "three hundred", None, float("nan"), float("inf")])
def test_a_dollar_day_stop_that_is_not_a_usable_number_is_refused(tmp_path, bad):
    data = json.loads(Path(CONFIG).read_text())
    data["learning"]["risk"]["max_daily_loss_usd"] = bad
    path = tmp_path / "bad_day_stop.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="max_daily_loss_usd"):
        load_config(path, profile="learning")


def test_no_new_learning_trade_once_the_day_is_down_the_dollar_stop(tmp_path, monkeypatch):
    """Down $310 on a $100k account is 0.31%: far inside the 3% stop, past the $300 one."""
    class DownOnTheDay(SimulatedPaperBroker):
        def get_account(self):
            return {"equity": "99690", "cash": "99690", "last_equity": "100000"}

    lab, broker = learning_lab(tmp_path, monkeypatch, broker=DownOnTheDay())
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())
    idea = lab.create_idea(idea_payload())

    result = lab.place_trade(idea["id"], dry_run=False)

    assert result["accepted"] is False
    assert "max daily drawdown reached" in result["reasons"]
    assert broker.orders == []                                    # neither the shares nor the option


@pytest.mark.parametrize("profile,block", [("learning", "risk"), ("learning_option", "option_risk"),
                                           ("learning_crypto", "crypto_risk")])
def test_every_learning_block_must_state_its_own_size_cap(tmp_path, profile, block):
    data = json.loads(Path(CONFIG).read_text())
    data["learning"][block]["max_position_size"] = data["learning"][block].pop("max_position_size_usd")
    path = tmp_path / "misspelled.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match=f"'learning.{block}' must set max_position_size_usd"):
        load_config(path, profile=profile)


# ─── the alpha gate becomes advisory, and only that ──────────────────────────

def test_switch_off_low_composite_is_still_blocked(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch, on=False)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    result = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)

    assert result["action"] == "paper_execution_blocked"
    assert broker.orders == []
    assert alpha_gate(result)["enforced"] is True
    assert "lane" not in result and "learning_mode" not in result
    assert "learning_mode" not in json.loads(last_audit(lab)["payload_json"])["_execution"]


def test_switch_on_low_composite_trades_at_learning_size(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    result = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)

    assert result["accepted"] is True and result["action"] == "submit_order"
    assert broker.orders == [{"symbol": "NVDA", "side": "buy", "type": "market",
                              "time_in_force": "day", "notional": 500.0}]
    gate = alpha_gate(result)
    assert gate["passed"] is False and gate["enforced"] is False     # recorded, not enforced
    assert result["lane"] == "learning" and result["paper_eligible"] is False
    assert result["risk_profile"] == "learning" and result["learning_mode"] is True
    audit = last_audit(lab)
    assert audit["status"] == "submitted" and audit["dry_run"] == 0
    assert json.loads(audit["payload_json"])["_execution"]["learning_mode"] is True
    trade = lab.list_trades()[0]
    assert trade["status"] == "paper_open" and trade["notional"] == 500.0


def test_switch_on_idea_that_passes_the_gate_is_labelled_core(tmp_path, monkeypatch):
    lab, _ = learning_lab(tmp_path, monkeypatch)
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    force_alpha(lab, monkeypatch, tier="tradeable", composite=74.0)

    result = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)

    assert result["accepted"] is True and result["lane"] == "core"
    assert alpha_gate(result)["passed"] is True


def test_learning_confidence_floor_admits_what_the_standing_floor_rejects(tmp_path, monkeypatch):
    payload = {**idea_payload(), "confidence": 0.65}
    lab, broker = learning_lab(tmp_path, monkeypatch, on=False)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    off = lab.place_trade(lab.create_idea(payload)["id"], dry_run=False)
    assert off["accepted"] is False and off["first_failed_gate"] == "confidence"

    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "on")
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    on = lab.place_trade(lab.create_idea({**payload, "thesis": "second idea"})["id"], dry_run=False)
    assert on["accepted"] is True and len(broker.orders) == 1


def test_switch_on_does_not_rescue_a_neutral_idea(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    result = lab.place_trade(lab.create_idea({**idea_payload(), "bias": "neutral"})["id"], dry_run=False)

    assert result["accepted"] is False and "bias is not actionable" in result["reasons"]
    assert broker.orders == []


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("decision", ["rejected", "expired"])
def test_reviewer_refused_idea_never_executes(tmp_path, monkeypatch, on, decision):
    """A plain equity idea that would otherwise trade: the refusal alone stops it,
    with the mode on or off."""
    lab, broker = learning_lab(tmp_path, monkeypatch, on=on)
    force_alpha(lab, monkeypatch, tier="tradeable", composite=74.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())
    idea = lab.create_idea(idea_payload())
    with connect(lab.db_path) as conn:
        AlphaLabRepository(conn).queue_idea_for_review(idea["id"])
    if decision == "rejected":
        lab.reject_idea_for_execution(idea["id"], "no")
    else:
        lab.expire_idea(idea["id"])

    result = lab.place_trade(idea["id"], dry_run=False)

    assert result["action"] == f"approval_{decision}" and broker.orders == []
    assert result["first_failed_gate"] == "human_approval"


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("decision", ["rejected", "expired"])
def test_refused_idea_put_back_up_for_review_still_waits_for_a_human(tmp_path, monkeypatch, on, decision):
    """Regenerating an explanation resets a refused idea to needs_review. With
    paper approval not required (the runner's setting) that used to let the
    equity order through. A refusal on record now always needs a fresh approval."""
    from alpha_lab import service as service_module

    real_explanation = service_module.build_trade_explanation
    monkeypatch.setattr(service_module, "build_trade_explanation",
                        lambda idea, context: {**real_explanation(idea, context), "analyst_assisted": True})
    lab, broker = learning_lab(tmp_path, monkeypatch, on=on)
    monkeypatch.setenv("ALPHALAB_REQUIRE_PAPER_APPROVAL", "false")
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())
    force_alpha(lab, monkeypatch, tier="tradeable", composite=74.0)
    idea = lab.create_idea(idea_payload())
    (lab.reject_idea_for_execution if decision == "rejected" else lab.expire_idea)(idea["id"], "no")

    assert lab.place_trade(idea["id"], dry_run=False)["action"] == f"approval_{decision}"
    lab.regenerate_trade_explanation(idea["id"])                 # back to needs_review
    second = lab.place_trade(idea["id"], dry_run=False)

    assert second["action"] == "needs_human_approval" and broker.orders == []
    assert "turned down by a reviewer before" in second["reasons"][0]

    lab.approve_idea_for_execution(idea["id"], "second look: fine")
    third = lab.place_trade(idea["id"], dry_run=False)
    assert third["accepted"] is True and broker.orders[0]["symbol"] == "NVDA"


def test_option_order_needs_no_approval_tap_when_on(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())

    result = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False, as_option=True)

    assert result["action"] == "submit_order"
    assert broker.orders[-1]["symbol"] == "NVDA260821C00180000" and broker.orders[-1]["qty"] == 1
    assert result["risk_profile"] == "learning_option"
    # The record says what happened: sign-off was not given and not enforced.
    approval = next(g for g in result["gate_results"] if g["gate"] == "human_approval")
    assert approval["passed"] is False and approval["enforced"] is False
    assert approval["observed"] == "pending"


def test_a_real_approval_is_still_recorded_as_one(tmp_path, monkeypatch):
    lab, _ = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())
    idea = lab.create_idea(idea_payload())
    with connect(lab.db_path) as conn:
        AlphaLabRepository(conn).queue_idea_for_review(idea["id"])
    lab.approve_idea_for_execution(idea["id"], "ok")

    result = lab.place_trade(idea["id"], dry_run=False, as_option=True)

    approval = next(g for g in result["gate_results"] if g["gate"] == "human_approval")
    assert approval["passed"] is True and approval["enforced"] is True


# ─── the daily trade cap now counts service orders ───────────────────────────

def test_daily_trade_cap_counts_and_binds(tmp_path, monkeypatch):
    data = json.loads(Path(CONFIG).read_text())
    data["learning"]["risk"]["max_trades_per_day"] = 2
    path = tmp_path / "cap2.json"
    path.write_text(json.dumps(data))
    lab, broker = learning_lab(tmp_path, monkeypatch, config_path=str(path))
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    results = [
        lab.place_trade(lab.create_idea({**idea_payload(), "ticker": ticker, "thesis": ticker})["id"], dry_run=False)
        for ticker in ("NVDA", "AMD", "MSFT")
    ]

    assert [r["accepted"] for r in results] == [True, True, False]
    assert results[2]["reasons"] == ["max trades per day reached"]
    assert results[2]["gate_context"]["orders_submitted_today"] == 2
    assert len(broker.orders) == 2


def test_dry_run_orders_are_not_counted(tmp_path, monkeypatch):
    lab, _ = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=True)
    second = lab.place_trade(lab.create_idea({**idea_payload(), "thesis": "again"})["id"], dry_run=True)
    assert second["gate_context"]["orders_submitted_today"] == 0


# ─── paired option leg ───────────────────────────────────────────────────────

def test_equity_trade_also_places_one_option_contract(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    monkeypatch.setattr(lab, "_select_option_contract",
                        lambda idea, **kw: {**contract(), "style": "atm_1_to_2_weeks"})
    idea = lab.create_idea(idea_payload())

    result = lab.place_trade(idea["id"], dry_run=False)

    assert [o["symbol"] for o in broker.orders] == ["NVDA", "NVDA260821C00180000"]
    paired = result["paired_option"]
    assert paired["accepted"] is True and paired["style"] == "atm_1_to_2_weeks"
    trades = {t["ticker"]: t for t in lab.list_trades()}
    assert set(trades) == {"NVDA", "NVDA260821C00180000"}
    assert trades["NVDA260821C00180000"]["asset_type"] == "option"
    assert trades["NVDA260821C00180000"]["contracts"] == 1
    with connect(lab.db_path) as conn:
        assert AlphaLabRepository(conn).get_idea(idea["id"])["status"] == "traded"
        submitted = conn.execute(
            "SELECT COUNT(*) AS c FROM execution_audit WHERE status = 'submitted'").fetchone()["c"]
    assert submitted == 2                                   # one audit row per leg
    # The idea's outcome record keeps the share fill as its reference price;
    # the option premium (1.75) must not overwrite it.
    with connect(lab.db_path) as conn:
        assert AlphaLabRepository(conn).get_signal_evaluation(idea["id"])["alert_price"] == 100.0


def test_failed_option_leg_leaves_the_equity_trade_standing(tmp_path, monkeypatch):
    from alpha_lab.options_selector import OptionSelectionError

    lab, broker = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    def no_contract(idea, **kwargs):
        raise OptionSelectionError("spread too wide")

    monkeypatch.setattr(lab, "_select_option_contract", no_contract)
    idea = lab.create_idea(idea_payload())

    result = lab.place_trade(idea["id"], dry_run=False)

    assert result["accepted"] is True
    assert [o["symbol"] for o in broker.orders] == ["NVDA"]
    assert result["paired_option"]["accepted"] is False
    assert result["paired_option"]["action"] == "no_option_contract"
    with connect(lab.db_path) as conn:
        assert AlphaLabRepository(conn).get_idea(idea["id"])["status"] == "traded"


def test_option_over_budget_is_refused_and_equity_stands(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract(cost=2400.0))
    idea = lab.create_idea(idea_payload())

    result = lab.place_trade(idea["id"], dry_run=False)

    assert [o["symbol"] for o in broker.orders] == ["NVDA"]
    assert result["paired_option"]["accepted"] is False
    assert "exceeds per-trade budget $200" in result["paired_option"]["reasons"][0]
    with connect(lab.db_path) as conn:
        assert AlphaLabRepository(conn).get_idea(idea["id"])["status"] == "traded"


def test_refused_option_leg_is_not_read_as_the_ideas_own_outcome(tmp_path, monkeypatch):
    """The idea traded (its shares). The diagnostics that ask "which gate stopped
    this idea?" must keep reading the equity attempt, not the option leg."""
    from alpha_lab.attribution import gate_regret_report
    from alpha_lab.outcomes import _latest_gate_info

    lab, _ = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract(cost=2400.0))
    idea = lab.create_idea(idea_payload())

    lab.place_trade(idea["id"], dry_run=False)

    with connect(lab.db_path) as conn:
        rows = [json.loads(r["payload_json"]) for r in conn.execute(
            "SELECT payload_json FROM execution_audit WHERE idea_id = ? ORDER BY id", (idea["id"],))]
    assert [row.get("_leg") for row in rows] == [None, "paired_option"]
    assert rows[1]["_first_failed_gate"] == "option_cost_within_budget"
    assert _latest_gate_info(lab.db_path)[idea["id"]]["first_failed_gate"] is None
    assert gate_regret_report(lab.db_path)["gates"] == []


def test_option_leg_that_blows_up_still_leaves_an_audit_row(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    def broken(idea, **kwargs):
        raise KeyError("unexpected option-chain shape")

    monkeypatch.setattr(lab, "_select_option_contract", broken)
    idea = lab.create_idea(idea_payload())

    result = lab.place_trade(idea["id"], dry_run=False)

    assert result["accepted"] is True and [o["symbol"] for o in broker.orders] == ["NVDA"]
    assert result["paired_option"]["action"] == "error"
    audit = last_audit(lab)
    assert audit["status"] == "error" and "paired option leg failed" in audit["rejection_reason"]
    assert json.loads(audit["payload_json"])["_leg"] == "paired_option"
    with connect(lab.db_path) as conn:
        assert AlphaLabRepository(conn).get_idea(idea["id"])["status"] == "traded"


def test_no_option_leg_when_options_are_held_back_or_mode_is_off(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch)
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    force_alpha(lab, monkeypatch, tier="tradeable", composite=74.0)
    monkeypatch.setattr(lab, "_select_option_contract", lambda idea, **kw: contract())

    result = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)
    assert "paired_option" not in result and len(broker.orders) == 1

    monkeypatch.delenv("ALPHALAB_LEARNING_MODE")
    result = lab.place_trade(lab.create_idea({**idea_payload(), "ticker": "AMD", "thesis": "amd"})["id"], dry_run=False)
    assert "paired_option" not in result and len(broker.orders) == 2


def test_option_styles_rotate_by_idea_and_reach_the_selector(tmp_path, monkeypatch):
    lab, _ = learning_lab(tmp_path, monkeypatch)
    calls = []

    def fake_select(underlying, bias, **kwargs):
        calls.append(kwargs)
        return contract()

    monkeypatch.setattr("alpha_lab.service.select_atm_contract", fake_select)
    styles = [lab._select_option_contract({"id": n, "ticker": "NVDA", "bias": "bullish"}, learning_rules=True)["style"]
              for n in (1, 2, 3, 4)]

    assert styles == ["otm5_about_5_weeks", "atm_1_to_2_weeks", "otm5_about_5_weeks", "atm_1_to_2_weeks"]
    assert calls[0] == {"min_dte": 28, "max_dte": 45, "otm_pct": 0.05}
    assert calls[1] == {"min_dte": 7, "max_dte": 14, "otm_pct": 0.0}

    # Without the learning rules (mode off, or a real order while unarmed)
    # the standing selection is used: no extra arguments.
    calls.clear()
    assert "style" not in lab._select_option_contract({"id": 1, "ticker": "NVDA", "bias": "bullish"})
    monkeypatch.delenv("ALPHALAB_LEARNING_MODE")
    assert "style" not in lab._select_option_contract({"id": 1, "ticker": "NVDA", "bias": "bullish"},
                                                      learning_rules=True)
    assert calls == [{}, {}]


def test_selector_out_of_the_money_target(monkeypatch):
    from alpha_lab import options_selector as sel

    requested = {}

    def fake_get(url):
        if "/v2/options/contracts" in url:
            requested["url"] = url
            return {"option_contracts": [
                {"symbol": f"XYZ270115C00{strike}000", "expiration_date": "2027-01-15", "strike_price": str(strike)}
                for strike in (100, 105, 110)
            ]}
        raise AssertionError(url)

    monkeypatch.setattr(sel, "_get", fake_get)
    monkeypatch.setattr(sel, "_trading_host", lambda: "https://paper-api.alpaca.markets")
    monkeypatch.setattr(sel, "_underlying_price", lambda underlying: 100.0)
    monkeypatch.setattr(sel, "_latest_quote", lambda symbol: {"bp": 1.0, "ap": 1.1})
    monkeypatch.setattr(sel, "_snapshot", lambda symbol: {})

    assert sel.select_atm_contract("XYZ", "bullish")["strike"] == 100.0
    assert "strike_price_gte=95.0" in requested["url"] and "strike_price_lte=105.0" in requested["url"]
    assert sel.select_atm_contract("XYZ", "bullish", otm_pct=0.05)["strike"] == 105.0
    assert "strike_price_gte=99.75" in requested["url"] and "strike_price_lte=110.25" in requested["url"]


# ─── crypto scanner ──────────────────────────────────────────────────────────

def crypto_scan(lab, monkeypatch):
    def fake_market(ticker="BTC/USD"):
        if ticker != "BTC/USD":
            raise RuntimeError("unit-test data unavailable")
        return crypto_market_payload("BTC/USD")

    monkeypatch.setattr("alpha_lab.service.get_crypto_market", fake_market)
    return lab.poll_crypto_24_7()


def test_crypto_scanner_places_paper_orders_when_on_and_armed(tmp_path, monkeypatch):
    lab, broker = learning_lab(tmp_path, monkeypatch, broker=SimulatedPaperBroker(market_open=False))
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    result = crypto_scan(lab, monkeypatch)

    assert result["test_result"]["execution_mode"] == "paper"
    assert [o["symbol"] for o in broker.orders] == ["BTC/USD"]
    assert broker.orders[0]["time_in_force"] == "gtc" and broker.orders[0]["notional"] == 250.0
    run = lab.list_scanner_runs()[0]
    assert run["run_type"] == "paper_scan"
    assert run["payload"]["dry_run"] is False
    assert run["payload"]["safety_gates"]["paper_orders_allowed"] is True
    assert run["payload"]["safety_gates"]["dry_run_only"] is False


@pytest.mark.parametrize("armed,crypto_flag", [(False, None), (True, "off")])
def test_crypto_scanner_stays_dry_run_unless_armed_and_allowed(tmp_path, monkeypatch, armed, crypto_flag):
    lab, broker = learning_lab(tmp_path, monkeypatch, armed=armed,
                               broker=SimulatedPaperBroker(market_open=False))
    if crypto_flag:
        monkeypatch.setenv("ALPHALAB_LEARNING_CRYPTO", crypto_flag)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    result = crypto_scan(lab, monkeypatch)

    assert result["test_result"]["execution_mode"] == "dry_run"
    assert broker.orders == []
    assert lab.list_scanner_runs()[0]["run_type"] == "dry_run_scan"


# ─── radar floor ─────────────────────────────────────────────────────────────

RADAR_PAYLOAD = {"catalysts": [
    {"ticker": "AMD", "headline": "AMD raises guidance after strong data center demand", "summary": "",
     "source": "Yahoo Finance", "published_at": "2026-12-01T14:00:00Z"},
    {"ticker": "AMD", "headline": "AMD wins contract", "summary": "", "source": "blog",
     "published_at": "2026-12-01T14:00:00Z"},
    # The built-in sample row that scores as a low-actionability article.
    next(item for item in SAMPLE_CATALYSTS if item["ticker"] == "AAPL"),
]}


def test_learning_radar_adds_tagged_sub_floor_catalysts_only_when_asked():
    radar_floor = learning.settings(CONFIG)["radar"]
    standing = get_catalyst_radar(RADAR_PAYLOAD)
    widened = get_catalyst_radar(RADAR_PAYLOAD, learning_radar=radar_floor)

    def scored(radar):
        return [(c["ticker"], c["headline"], c["catalyst_score"], c["confidence"], c["trade_candidate"])
                for c in radar["catalysts"]]

    assert scored(standing) == scored(widened)                      # scoring itself is untouched
    standing_reasons = {s["reason"] for s in standing["signals"]}
    added = [s for s in widened["signals"] if s["reason"] not in standing_reasons]
    assert len(widened["signals"]) == len(standing["signals"]) + len(added)
    assert added, "fixture should contain a catalyst between the two floors"
    for signal in added:
        assert signal["learning_candidate"] is True
        assert LEARNING_FUNNEL_TAG in signal["strategy_tags"]
        assert signal["bias"] in {"bullish", "bearish"}
        assert signal["confidence"] >= radar_floor["min_confidence"]
    assert all(LEARNING_FUNNEL_TAG not in s["strategy_tags"] for s in standing["signals"])
    # A low-actionability article stays out under both floors.
    aapl = next(c for c in widened["catalysts"] if c["ticker"] == "AAPL")
    assert aapl["category"] == "low_actionability"
    assert all(s["ticker"] != "AAPL" for s in widened["signals"])


def test_service_passes_the_radar_floor_only_while_on(tmp_path, monkeypatch):
    seen = []

    def fake_radar(payload=None, live=False, **kwargs):
        seen.append(kwargs)
        return {"status": "ok", "mode": "custom_payload", "live_status": None, "catalysts": [], "signals": []}

    monkeypatch.setattr("alpha_lab.service.get_catalyst_radar", fake_radar)
    lab, _ = learning_lab(tmp_path, monkeypatch, on=False)
    lab.catalyst_intelligence(payload=RADAR_PAYLOAD, live=False, persist=False)
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "on")
    lab.catalyst_intelligence(payload=RADAR_PAYLOAD, live=False, persist=False)

    assert seen[0] == {}
    assert seen[1] == {"learning_radar": {"min_catalyst_score": 50, "min_confidence": 0.6, "min_actionability": 2.0}}


# ─── exits ───────────────────────────────────────────────────────────────────

class ExitBroker:
    """Positions plus a record of what was closed. No order lookup, so a close
    counts as filled at the mark (the standing exit tests use the same shape)."""

    def __init__(self, positions):
        self.positions = positions
        self.closed: list[str] = []

    def get_positions(self):
        return self.positions

    def close_position(self, symbol):
        self.closed.append(symbol)
        return {"id": f"order-{symbol}"}


class OrderBroker(ExitBroker):
    """Closing orders behave like Alpaca's: the reply to the close carries no
    fill, and the order has a status the test controls."""

    def __init__(self, positions, status="accepted", fill=None, fail=False):
        super().__init__(positions)
        self.status, self.fill, self.fail = status, fill, fail
        self.orders: dict[str, dict] = {}
        self.cancelled: list[str] = []
        self.cancel_fails = False

    def close_position(self, symbol):
        if self.fail:
            raise RuntimeError("403 insufficient qty available for order")
        self.closed.append(symbol)
        position = next(p for p in self.positions if p["symbol"] == symbol)
        order_id = f"order-{len(self.closed)}"
        self.orders[order_id] = {
            "id": order_id, "symbol": symbol, "status": self.status,
            "side": "buy" if float(position["qty"]) < 0 else "sell",
            "filled_qty": "0", "filled_avg_price": None,
        }
        if self.status == "filled":
            self.fill_order(order_id, self.fill)
        return {"id": order_id, "status": "accepted", "filled_avg_price": None}

    def get_order(self, order_id):
        return self.orders[order_id]

    def cancel_order(self, order_id):
        if self.cancel_fails:
            raise RuntimeError("422 order is not cancelable")
        self.cancelled.append(order_id)
        self.orders[order_id]["status"] = "canceled"

    def fill_order(self, order_id, price):
        order = self.orders[order_id]
        position = next(p for p in self.positions if p["symbol"] == order["symbol"])
        order.update(status="filled", filled_avg_price=str(price),
                     filled_qty=str(abs(float(position["qty"]))))
        self.positions.remove(position)

    def fill_part_then_cancel(self, order_id, qty, price):
        """Part of the closing order fills, then the rest is cancelled."""
        order = self.orders[order_id]
        position = next(p for p in self.positions if p["symbol"] == order["symbol"])
        order.update(status="canceled", filled_avg_price=str(price), filled_qty=str(qty))
        position["qty"] = float(position["qty"]) - qty


def pos(symbol, entry, current, qty=10.0):
    return {"symbol": symbol, "avg_entry_price": entry, "current_price": current,
            "qty": qty, "market_value": current * qty}


def open_trade(lab, ticker, *, side="buy", quantity=None, notional=None, entry=100.0,
               days_ago=0.0, asset_type="equity", contracts=None):
    with connect(lab.db_path) as conn:
        repo = AlphaLabRepository(conn)
        trade_id = repo.create_trade({
            "ticker": ticker, "side": side, "quantity": quantity, "notional": notional,
            "entry_price": entry, "status": "paper_open", "dry_run": False,
            "asset_type": asset_type, "contracts": contracts,
        })
        opened = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE trades SET opened_at = ? WHERE id = ?", (opened, trade_id))
        conn.commit()
    return trade_id


def trade_row(lab, trade_id):
    with connect(lab.db_path) as conn:
        return dict(conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())


def alert_titles(lab):
    with connect(lab.db_path) as conn:
        return [row["title"] for row in conn.execute("SELECT title FROM alerts ORDER BY id")]


def exit_orders(lab):
    with connect(lab.db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM exit_orders ORDER BY id")]


def age_exit_orders(lab, minutes):
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    with connect(lab.db_path) as conn:
        conn.execute("UPDATE exit_orders SET created_at = ?", (stamp,))
        conn.commit()


def exit_setup(tmp_path, monkeypatch, positions, *, on=True, armed=True, market_open=True, broker=None):
    broker = broker or ExitBroker(positions)
    lab, _ = learning_lab(tmp_path, monkeypatch, on=on, armed=armed, broker=broker)
    monkeypatch.setattr(lab, "_equity_market_open", lambda: market_open)
    monkeypatch.setattr("time.sleep", lambda seconds: None)      # fill polling waits between tries
    return lab, broker


def far_expiry(days=30, kind="C"):
    day = datetime.now(timezone.utc).date() + timedelta(days=days)
    return f"NVDA{day:%y%m%d}{kind}00180000"


def test_learning_mode_turns_exits_on_without_the_exit_switch(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos("NVDA", 100.0, 95.5)])
    assert lab._exit_management_mode() == "on"
    result = lab.manage_exits()
    assert result["live"] is True and broker.closed == ["NVDA"]

    monkeypatch.delenv("ALPHALAB_LEARNING_MODE")
    assert lab._exit_management_mode() == "off"


def test_exits_stay_shadow_when_not_armed(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos("NVDA", 100.0, 95.5)], armed=False)
    stale = open_trade(lab, "AMD", notional=500.0, days_ago=40)      # no AMD position at the broker
    result = lab.manage_exits()
    assert result["live"] is False and broker.closed == []
    assert result["decisions"][0]["verdict"] == "stop_loss"
    assert trade_row(lab, stale)["status"] == "paper_open"           # a shadow pass changes no rows


def test_time_limit_closes_a_stale_position_and_books_notional_sized_profit(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [
        pos("NVDA", 100.0, 102.0, qty=5.0),     # +2%: inside stop/target, but held 10 days
        pos("MSFT", 100.0, 102.0, qty=5.0),     # +2%, held 1 day: stays open
    ])
    stale = open_trade(lab, "NVDA", notional=500.0, days_ago=10)
    fresh = open_trade(lab, "MSFT", notional=500.0, days_ago=1)

    result = lab.manage_exits()

    assert broker.closed == ["NVDA"]
    decision = result["decisions"][0]
    assert decision["verdict"] == "time_limit" and decision["held_days"] >= 10
    settled = trade_row(lab, stale)
    assert settled["status"] == "closed" and settled["exit_price"] == 102.0
    # The row stores a dollar amount and no share count; the broker held 5 shares.
    assert settled["realized_pl"] == pytest.approx(10.0)
    assert trade_row(lab, fresh)["status"] == "paper_open"


def test_no_time_limit_outside_learning_mode(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos("NVDA", 100.0, 102.0)], on=False)
    monkeypatch.setenv("ALPHALAB_EXIT_MANAGEMENT", "on")
    open_trade(lab, "NVDA", notional=500.0, days_ago=30)
    result = lab.manage_exits()
    assert result["decisions"] == [] and broker.closed == []


def test_short_positions_are_judged_on_the_shorts_own_result(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [
        pos("TSLA", 100.0, 91.0, qty=-5.0),     # price fell 9%: the short's target
        pos("AMD", 100.0, 105.0, qty=-5.0),     # price rose 5%: the short's stop
        pos("META", 100.0, 97.0, qty=-5.0),     # +3% for the short: hold
    ])
    winner = open_trade(lab, "TSLA", side="sell", quantity=5.0, notional=500.0)
    loser = open_trade(lab, "AMD", side="sell", quantity=5.0, notional=500.0)

    result = lab.manage_exits()

    verdicts = {d["symbol"]: d["verdict"] for d in result["decisions"]}
    assert verdicts == {"TSLA": "take_profit", "AMD": "stop_loss"}
    assert sorted(broker.closed) == ["AMD", "TSLA"]
    assert trade_row(lab, winner)["realized_pl"] == pytest.approx(45.0)      # (100 - 91) * 5
    assert trade_row(lab, loser)["realized_pl"] == pytest.approx(-25.0)      # (100 - 105) * 5


def test_crypto_exit_settles_the_trade_row_despite_the_symbol_spelling(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos("BTCUSD", 100.0, 93.0, qty=2.5)], market_open=False)
    trade_id = open_trade(lab, "BTC/USD", notional=250.0, asset_type="crypto")

    result = lab.manage_exits()

    assert broker.closed == ["BTCUSD"] and result["closed"][0]["trades_settled"] == 1
    row = trade_row(lab, trade_id)
    assert row["status"] == "closed" and row["realized_pl"] == pytest.approx(-17.5)   # 2.5 units * -$7


def test_option_positions_get_premium_stop_target_and_expiry_exits(tmp_path, monkeypatch):
    stop, target, hold, expiring = (far_expiry(30), far_expiry(31), far_expiry(32), far_expiry(1))
    lab, broker = exit_setup(tmp_path, monkeypatch, [
        pos(stop, 4.0, 1.9, qty=1),          # -52.5% of premium
        pos(target, 4.0, 8.4, qty=1),        # +110%
        pos(hold, 4.0, 4.4, qty=1),          # +10%, 32 days left
        pos(expiring, 4.0, 4.4, qty=1),      # +10% but expires tomorrow
    ])
    ids = {symbol: open_trade(lab, symbol, quantity=1, notional=400.0, entry=4.0,
                              asset_type="option", contracts=1)
           for symbol in (stop, target, expiring)}

    result = lab.manage_exits()

    verdicts = {d["symbol"]: d["verdict"] for d in result["decisions"]}
    assert verdicts == {stop: "stop_loss", target: "take_profit", expiring: "expiry_close"}
    assert sorted(broker.closed) == sorted([stop, target, expiring])
    assert trade_row(lab, ids[stop])["realized_pl"] == pytest.approx(-210.0)      # (1.9 - 4.0) * 100
    assert trade_row(lab, ids[target])["realized_pl"] == pytest.approx(440.0)     # (8.4 - 4.0) * 100
    assert trade_row(lab, ids[expiring])["realized_pl"] == pytest.approx(40.0)


def test_option_result_is_measured_from_the_brokers_entry_not_the_pre_trade_quote(tmp_path, monkeypatch):
    """The row holds the mid quoted before the order (4.45); the fill was 4.50."""
    symbol = far_expiry(30)
    lab, _ = exit_setup(tmp_path, monkeypatch, [pos(symbol, 4.50, 9.50, qty=1)])
    trade_id = open_trade(lab, symbol, quantity=1, notional=445.0, entry=4.45,
                          asset_type="option", contracts=1)

    lab.manage_exits()

    row = trade_row(lab, trade_id)
    assert row["entry_price"] == 4.50
    assert row["realized_pl"] == pytest.approx(500.0)                # (9.50 - 4.50) * 100, not 505


def test_option_exits_wait_for_the_market(tmp_path, monkeypatch):
    symbol = far_expiry(1)
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos(symbol, 4.0, 1.0, qty=1)], market_open=False)
    assert lab.manage_exits()["decisions"] == [] and broker.closed == []


def test_an_open_contract_is_managed_even_after_new_option_trades_are_switched_off(tmp_path, monkeypatch):
    symbol = far_expiry(1)                                        # -75% and expiring tomorrow
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos(symbol, 4.0, 1.0, qty=1)])
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")

    result = lab.manage_exits()

    assert result["decisions"][0]["verdict"] == "stop_loss" and broker.closed == [symbol]


def test_wind_down_stops_new_learning_trades_and_keeps_the_exits(tmp_path, monkeypatch):
    symbol = far_expiry(30)
    lab, broker = exit_setup(tmp_path, monkeypatch, [
        pos(symbol, 4.0, 1.0, qty=1),                    # option at -75%
        pos("MSFT", 100.0, 101.0, qty=5.0),              # +1%, held 9 days
    ])
    old = open_trade(lab, "MSFT", notional=500.0, days_ago=9)
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "wind_down")
    assert learning.learning_mode() is False and learning.exits_active() is True
    assert learning.status()["summary"].startswith("winding down")
    assert lab._exit_management_mode() == "on"

    result = lab.manage_exits()

    verdicts = {d["symbol"]: d["verdict"] for d in result["decisions"]}
    assert verdicts == {symbol: "stop_loss", "MSFT": "time_limit"}
    assert trade_row(lab, old)["status"] == "closed"

    # A new order meets the standing gates again.
    order_lab, order_broker = learning_lab(tmp_path / "orders", monkeypatch)
    monkeypatch.setenv("ALPHALAB_LEARNING_MODE", "wind_down")
    force_alpha(order_lab, monkeypatch, tier="watchlist", composite=55.0)
    blocked = order_lab.place_trade(order_lab.create_idea(idea_payload())["id"], dry_run=False)
    assert blocked["action"] == "paper_execution_blocked" and order_broker.orders == []


def test_options_are_left_to_their_own_lifecycle_when_the_mode_is_off(tmp_path, monkeypatch):
    symbol = far_expiry(1)
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos(symbol, 4.0, 1.0, qty=1)], on=False)
    monkeypatch.setenv("ALPHALAB_EXIT_MANAGEMENT", "on")
    result = lab.manage_exits()
    assert result["decisions"] == [] and broker.closed == []
    reasons = {r["reason"] for r in lab.list_scanner_runs()[0]["payload"]["top_rejection_reasons"]}
    assert "option position (own lifecycle)" in reasons


def test_exit_uses_the_real_fill_when_the_broker_reports_one(tmp_path, monkeypatch):
    broker = SimulatedPaperBroker(price=100.0, close_price=94.0)
    lab, _ = learning_lab(tmp_path, monkeypatch, broker=broker)
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    monkeypatch.setattr(lab, "_equity_market_open", lambda: True)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    placed = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)
    broker._positions["NVDA"].update(current_price="95.0", qty="5.0")     # $500 / $100; the mark says -5%

    result = lab.manage_exits()

    closed = result["closed"][0]
    assert closed["verdict"] == "stop_loss" and closed["exit_fill"] == 94.0
    row = trade_row(lab, placed["trade_id"])
    assert row["exit_price"] == 94.0                              # the fill, not the mark
    assert row["realized_pl"] == pytest.approx((94.0 - 100.0) * 5)


def test_price_is_derived_from_market_value_when_the_position_carries_no_quote(tmp_path, monkeypatch):
    """Options are quoted per share (market value / contracts / 100); a short's
    market value is negative, like its quantity, so the price stays positive."""
    option = far_expiry(30)
    lab, broker = exit_setup(tmp_path, monkeypatch, [
        {"symbol": option, "avg_entry_price": 4.0, "qty": 2, "market_value": 300.0},        # 1.50 a share
        {"symbol": "TSLA", "avg_entry_price": 100.0, "qty": -5.0, "market_value": -455.0},  # 91.00 a share
    ])

    result = lab.manage_exits()

    by_symbol = {d["symbol"]: d for d in result["decisions"]}
    assert by_symbol[option]["current"] == 1.5 and by_symbol[option]["verdict"] == "stop_loss"
    assert by_symbol["TSLA"]["current"] == 91.0 and by_symbol["TSLA"]["verdict"] == "take_profit"


# ─── a trade row is settled only on a real fill ──────────────────────────────

def test_unfilled_close_is_not_settled_until_the_order_fills(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 95.0, qty=5.0)], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "NVDA", notional=500.0, entry=None)      # the entry price was never recorded

    first = lab.manage_exits()

    assert first["closed"][0]["pending"] is True and first["closed"][0]["trades_settled"] == 0
    row = trade_row(lab, trade_id)
    assert row["status"] == "paper_open" and row["exit_price"] is None
    assert row["entry_price"] == 100.0                                  # the broker's entry, written back
    run = lab.list_scanner_runs()[0]["payload"]
    assert run["ideas_persisted"] == 0 and "not yet filled" in run["note"]

    # Next pass, order still working: the position is left alone, not closed twice.
    second = lab.manage_exits()
    assert broker.closed == ["NVDA"] and second["closed"] == []
    reasons = {r["reason"] for r in lab.list_scanner_runs()[0]["payload"]["top_rejection_reasons"]}
    assert "earlier closing order still working" in reasons

    broker.fill_order("order-1", 94.5)
    third = lab.manage_exits()

    assert third["closed"][0]["verdict"] == "earlier_exit_filled"
    row = trade_row(lab, trade_id)
    assert row["status"] == "closed" and row["exit_price"] == 94.5
    assert row["realized_pl"] == pytest.approx((94.5 - 100.0) * 5)


@pytest.mark.parametrize("status,fail", [("rejected", False), ("canceled", False), ("accepted", True)])
def test_a_close_that_does_not_happen_is_recorded_and_alerted(tmp_path, monkeypatch, status, fail):
    broker = OrderBroker([pos("NVDA", 100.0, 95.0, qty=5.0)], status=status, fail=fail)
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "NVDA", notional=500.0)

    result = lab.manage_exits()

    closed = result["closed"][0]
    assert "error" in closed and closed["trades_settled"] == 0
    assert trade_row(lab, trade_id)["status"] == "paper_open"
    run = lab.list_scanner_runs()[0]["payload"]
    assert run["ideas_persisted"] == 0 and run["rejected"] == 1
    assert "FAILED" in run["note"] and run["exit_results"][0]["error"] == closed["error"]
    assert any(title.startswith("Exit FAILED: NVDA") for title in alert_titles(lab))


def test_a_refused_close_is_tried_again_on_the_next_pass(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 95.0, qty=5.0)], status="rejected")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "NVDA", notional=500.0)
    lab.manage_exits()

    broker.status, broker.fill = "filled", 94.0
    lab.manage_exits()

    assert broker.closed == ["NVDA", "NVDA"]
    row = trade_row(lab, trade_id)
    assert row["status"] == "closed" and row["realized_pl"] == pytest.approx(-30.0)


@pytest.mark.parametrize("symbol_kind,qty,entry,mark,fill,expected", [
    ("short", -5.0, 100.0, 91.0, 90.5, 47.5),        # (100 - 90.5) * 5
    ("option", 2, 4.0, 8.4, 8.2, 840.0),             # (8.2 - 4.0) * 2 contracts * 100
])
@pytest.mark.parametrize("late", [False, True])
def test_shorts_and_options_settle_at_the_real_fill_now_or_on_a_later_pass(
        tmp_path, monkeypatch, symbol_kind, qty, entry, mark, fill, expected, late):
    symbol = "TSLA" if symbol_kind == "short" else far_expiry(30)
    broker = OrderBroker([pos(symbol, entry, mark, qty=qty)],
                         status="accepted" if late else "filled", fill=fill)
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, symbol, side="sell" if symbol_kind == "short" else "buy",
                          quantity=abs(qty), notional=500.0, entry=entry,
                          asset_type="equity" if symbol_kind == "short" else "option",
                          contracts=abs(qty) if symbol_kind == "option" else None)

    lab.manage_exits()
    if late:
        assert trade_row(lab, trade_id)["status"] == "paper_open"
        broker.fill_order("order-1", fill)
        lab.manage_exits()

    row = trade_row(lab, trade_id)
    assert row["status"] == "closed" and row["exit_price"] == fill
    assert row["realized_pl"] == pytest.approx(expected)
    assert [e["state"] for e in exit_orders(lab)] == ["filled"]


def test_closing_orders_are_kept_out_of_the_orders_table(tmp_path, monkeypatch):
    """Three existing reports read every row in "orders" as an entry order."""
    broker = SimulatedPaperBroker(price=100.0, close_price=94.0)
    lab, _ = learning_lab(tmp_path, monkeypatch, broker=broker)
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    monkeypatch.setattr(lab, "_equity_market_open", lambda: True)
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)
    placed = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)
    broker._positions["NVDA"].update(current_price="95.0", qty="5.0")

    lab.manage_exits()

    with connect(lab.db_path) as conn:
        orders = [dict(row) for row in conn.execute("SELECT trade_id, side, status FROM orders")]
    assert orders == [{"trade_id": placed["trade_id"], "side": "buy", "status": "submitted"}]
    recorded = exit_orders(lab)
    assert len(recorded) == 1 and recorded[0]["trade_id"] == placed["trade_id"]
    assert recorded[0]["state"] == "filled" and recorded[0]["verdict"] == "stop_loss"


def test_a_position_with_no_trade_row_is_not_closed_again_while_its_order_works(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 95.0, qty=5.0)], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)

    for _ in range(3):
        lab.manage_exits()

    assert broker.closed == ["NVDA"]
    assert not any(title.startswith("Exit FAILED") for title in alert_titles(lab))


def test_a_close_that_fills_in_two_pieces_is_booked_for_all_of_it(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 95.0, qty=5.0)], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "NVDA", notional=500.0)
    lab.manage_exits()                                   # closing order sent, still working

    broker.fill_part_then_cancel("order-1", qty=2.0, price=94.0)     # 2 shares sold, 3 left
    broker.status, broker.fill = "filled", 93.0
    lab.manage_exits()                                   # the rest is closed at 93

    row = trade_row(lab, trade_id)
    assert row["status"] == "closed"
    assert row["exit_price"] == pytest.approx(93.4)                  # (2 * 94 + 3 * 93) / 5
    assert row["realized_pl"] == pytest.approx((93.4 - 100.0) * 5)   # all five shares, not just three
    assert [(e["state"], e["filled_qty"]) for e in exit_orders(lab)] == [("ended", 2.0), ("filled", 3.0)]


def test_late_fill_against_a_stale_position_list_is_not_closed_twice(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 95.0, qty=5.0)], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "NVDA", notional=500.0)
    lab.manage_exits()

    broker.fill_order("order-1", 94.5)
    broker.positions.append(pos("NVDA", 100.0, 95.0, qty=5.0))      # the list was read before the fill
    result = lab.manage_exits()

    assert broker.closed == ["NVDA"]                                 # no second close
    assert [c["verdict"] for c in result["closed"]] == ["earlier_exit_filled"]
    assert trade_row(lab, trade_id)["realized_pl"] == pytest.approx(-27.5)
    assert not any(title.startswith("Exit FAILED") for title in alert_titles(lab))


def test_a_closing_order_stuck_for_over_an_hour_raises_an_alert(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 60.0, qty=5.0)], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    open_trade(lab, "NVDA", notional=500.0)
    lab.manage_exits()
    assert not any("still not filled" in title for title in alert_titles(lab))

    age_exit_orders(lab, minutes=90)
    lab.manage_exits()

    assert broker.closed == ["NVDA"]                                 # still not closed twice
    assert "Closing order still not filled: NVDA" in alert_titles(lab)


def test_an_unreadable_closing_order_is_given_up_on_after_an_hour(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 60.0, qty=5.0)], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    open_trade(lab, "NVDA", notional=500.0)
    lab.manage_exits()

    def unreadable(order_id):
        raise RuntimeError("404 order not found")

    monkeypatch.setattr(broker, "get_order", unreadable)
    lab.manage_exits()
    assert broker.closed == ["NVDA"]                                 # within the hour: keep waiting

    age_exit_orders(lab, minutes=90)
    lab.manage_exits()

    assert broker.closed == ["NVDA", "NVDA"]                         # judged again, close re-sent
    assert any(title.startswith("Exit FAILED: NVDA") for title in alert_titles(lab))
    assert exit_orders(lab)[0]["state"] == "ended"


# ─── rows the broker no longer stands behind ─────────────────────────────────

def test_a_leftover_row_lends_neither_its_age_nor_its_price_to_a_new_position(tmp_path, monkeypatch):
    lab, broker = exit_setup(tmp_path, monkeypatch, [pos("NVDA", 100.0, 102.0, qty=5.0)])
    leftover = open_trade(lab, "NVDA", notional=500.0, entry=80.0, days_ago=20)   # closed by hand long ago
    current = open_trade(lab, "NVDA", notional=500.0, entry=100.0, days_ago=1)

    result = lab.manage_exits()

    assert result["decisions"] == [] and broker.closed == []       # one day old: no time limit
    assert result["unreconciled"] == 1
    gone = trade_row(lab, leftover)
    assert gone["status"] == "unreconciled" and gone["realized_pl"] is None and gone["exit_price"] is None
    assert trade_row(lab, current)["status"] == "paper_open"


def test_a_row_with_no_position_is_retired_only_after_the_grace_period(tmp_path, monkeypatch):
    lab, _ = exit_setup(tmp_path, monkeypatch, [])
    long_gone = open_trade(lab, "AMD", notional=500.0, days_ago=2)
    just_placed = open_trade(lab, "MSFT", notional=500.0, days_ago=0)      # its fill may not show yet

    result = lab.manage_exits()

    assert result["unreconciled"] == 1
    assert trade_row(lab, long_gone)["status"] == "unreconciled"
    assert trade_row(lab, just_placed)["status"] == "paper_open"
    assert "1 trade row(s) marked unreconciled" in lab.list_scanner_runs()[0]["payload"]["note"]


def test_a_row_is_kept_while_its_entry_order_may_still_fill(tmp_path, monkeypatch):
    broker = OrderBroker([], status="accepted")
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "AMD", notional=500.0, days_ago=0.1)      # 2.4 hours, past the grace period
    broker.orders["entry-1"] = {"id": "entry-1", "symbol": "AMD", "status": "accepted"}
    with connect(lab.db_path) as conn:
        AlphaLabRepository(conn).create_order({
            "trade_id": trade_id, "alpaca_order_id": "entry-1", "ticker": "AMD", "side": "buy",
            "payload": {}, "response": {}, "status": "submitted", "dry_run": False})

    assert lab.manage_exits()["unreconciled"] == 0
    assert trade_row(lab, trade_id)["status"] == "paper_open"
    assert broker.cancelled == []                                        # a waiting day order is left alone

    broker.orders["entry-1"]["status"] = "canceled"                      # it will never fill
    assert lab.manage_exits()["unreconciled"] == 1
    assert trade_row(lab, trade_id)["status"] == "unreconciled"


def entry_order(lab, broker, trade_id, ticker, order_id, status="new"):
    """Give a trade row the entry order that opened it, in the state the broker reports."""
    broker.orders[order_id] = {"id": order_id, "symbol": ticker, "status": status}
    with connect(lab.db_path) as conn:
        AlphaLabRepository(conn).create_order({
            "trade_id": trade_id, "alpaca_order_id": order_id, "ticker": ticker, "side": "buy",
            "payload": {}, "response": {}, "status": "submitted", "dry_run": False})


def test_a_crypto_entry_that_never_fills_is_cancelled_and_its_row_retired(tmp_path, monkeypatch):
    broker = OrderBroker([])
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    fresh = open_trade(lab, "SOL/USD", notional=250.0, days_ago=0)        # inside the grace period
    stale = open_trade(lab, "HYPE/USD", notional=250.0, days_ago=0.1)     # 2.4 hours: past it
    entry_order(lab, broker, fresh, "SOL/USD", "entry-sol")
    entry_order(lab, broker, stale, "HYPE/USD", "entry-hype")

    assert lab.manage_exits()["unreconciled"] == 1

    assert broker.cancelled == ["entry-hype"]                             # nothing left resting at the broker
    assert trade_row(lab, stale)["status"] == "unreconciled" and trade_row(lab, stale)["realized_pl"] is None
    assert trade_row(lab, fresh)["status"] == "paper_open"
    assert broker.orders["entry-sol"]["status"] == "new"


def test_an_older_row_is_not_retired_over_an_entry_order_that_is_still_open(tmp_path, monkeypatch):
    broker = OrderBroker([])
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    older = open_trade(lab, "AMD", notional=500.0, days_ago=0.2)
    newer = open_trade(lab, "AMD", notional=500.0, days_ago=0.1)
    entry_order(lab, broker, older, "AMD", "entry-1", status="accepted")
    entry_order(lab, broker, newer, "AMD", "entry-2", status="accepted")

    assert lab.manage_exits()["unreconciled"] == 1

    assert broker.cancelled == ["entry-1"]                                # the retired row's order goes with it
    assert trade_row(lab, older)["status"] == "unreconciled"
    assert trade_row(lab, newer)["status"] == "paper_open"                # still waiting on its own order


def test_a_row_stays_open_while_its_entry_order_cannot_be_cancelled(tmp_path, monkeypatch):
    broker = OrderBroker([])
    broker.cancel_fails = True
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    trade_id = open_trade(lab, "HYPE/USD", notional=250.0, days_ago=0.1)
    entry_order(lab, broker, trade_id, "HYPE/USD", "entry-1")

    assert lab.manage_exits()["unreconciled"] == 0
    assert trade_row(lab, trade_id)["status"] == "paper_open"             # the order is live: keep the row
    assert alert_titles(lab).count("Entry order may be left open: HYPE/USD") == 1

    lab.manage_exits()
    assert alert_titles(lab).count("Entry order may be left open: HYPE/USD") == 1   # said once per order

    broker.cancel_fails = False
    assert lab.manage_exits()["unreconciled"] == 1
    assert broker.cancelled == ["entry-1"] and trade_row(lab, trade_id)["status"] == "unreconciled"


def test_an_entry_order_the_broker_cannot_read_holds_its_row_for_a_day_only(tmp_path, monkeypatch):
    broker = OrderBroker([])
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    recent = open_trade(lab, "HYPE/USD", notional=250.0, days_ago=0.1)
    old = open_trade(lab, "AMD", notional=500.0, days_ago=2)
    entry_order(lab, broker, recent, "HYPE/USD", "entry-1")
    entry_order(lab, broker, old, "AMD", "entry-2", status="accepted")

    def unreadable(order_id):
        raise RuntimeError("503 service unavailable")

    monkeypatch.setattr(broker, "get_order", unreadable)

    assert lab.manage_exits()["unreconciled"] == 1
    assert trade_row(lab, recent)["status"] == "paper_open"               # may still be live: wait
    assert trade_row(lab, old)["status"] == "unreconciled"                # retired as before, but said aloud
    assert alert_titles(lab) == ["Entry order may be left open: AMD"]
    assert broker.cancelled == []


def test_a_filled_entry_order_is_never_cancelled_when_its_row_is_retired(tmp_path, monkeypatch):
    broker = OrderBroker([pos("NVDA", 100.0, 102.0, qty=5.0)])
    lab, _ = exit_setup(tmp_path, monkeypatch, [], broker=broker)
    leftover = open_trade(lab, "NVDA", notional=500.0, entry=80.0, days_ago=20)
    current = open_trade(lab, "NVDA", notional=500.0, entry=100.0, days_ago=1)
    entry_order(lab, broker, leftover, "NVDA", "entry-1", status="filled")
    entry_order(lab, broker, current, "NVDA", "entry-2", status="filled")

    assert lab.manage_exits()["unreconciled"] == 1

    assert broker.cancelled == []
    assert trade_row(lab, leftover)["status"] == "unreconciled"
    assert trade_row(lab, current)["status"] == "paper_open"


def test_retired_rows_show_no_result_in_the_training_view(tmp_path, monkeypatch):
    lab, _ = exit_setup(tmp_path, monkeypatch, [])
    trade_id = open_trade(lab, "AMD", notional=500.0, days_ago=2)
    lab.manage_exits()

    with connect(lab.db_path) as conn:
        row = dict(conn.execute(
            "SELECT trade_status, realized_return, holding_period_hours FROM training_rows WHERE trade_id = ?",
            (trade_id,)).fetchone())
    assert row == {"trade_status": "unreconciled", "realized_return": None, "holding_period_hours": None}


def test_many_newer_rows_do_not_hide_the_open_one(tmp_path, monkeypatch):
    lab, _ = exit_setup(tmp_path, monkeypatch, [pos("NVDA", 100.0, 95.0, qty=5.0)])
    trade_id = open_trade(lab, "NVDA", notional=500.0, days_ago=3)
    with connect(lab.db_path) as conn:
        conn.executemany(
            "INSERT INTO trades (ticker, side, notional, entry_price, status, dry_run) VALUES (?, 'buy', 100, 10, 'dry_run', 1)",
            [(f"T{n}",) for n in range(600)],
        )
        conn.commit()

    result = lab.manage_exits()

    assert result["closed"][0]["trades_settled"] == 1
    assert trade_row(lab, trade_id)["status"] == "closed"


def test_live_pass_needs_the_real_account_and_never_reconciles_against_a_stand_in(tmp_path, monkeypatch):
    lab, _ = exit_setup(tmp_path, monkeypatch, [])
    trade_id = open_trade(lab, "AMD", notional=500.0, days_ago=5)

    def no_credentials(dry_run=True):
        if not dry_run:
            raise AlpacaSafetyError("Alpaca credentials are not configured")
        return SimulatedPaperBroker()                     # reports an empty book

    monkeypatch.setattr(lab, "_broker", no_credentials)

    result = lab.manage_exits()

    assert result["status"] == "unavailable"
    assert trade_row(lab, trade_id)["status"] == "paper_open"


def test_bad_numbers_in_the_learning_block_do_not_stop_the_exit_pass(tmp_path, monkeypatch):
    data = json.loads(Path(CONFIG).read_text())
    data["learning"]["options"].update(stop_loss_pct=None, close_at_dte="two", max_holding_days=-1)
    data["learning"]["max_holding_days"] = "a week"
    data["learning"]["radar"]["min_confidence"] = None
    path = tmp_path / "typos.json"
    path.write_text(json.dumps(data))
    cfg = learning.settings(path)
    assert cfg["options"]["stop_loss_pct"] == 0.3 and cfg["options"]["close_at_dte"] == 2
    assert cfg["options"]["max_holding_days"] == 7 and cfg["max_holding_days"] == 7
    assert cfg["radar"]["min_confidence"] == 0.6

    for styles in (True, 5, "atm", {"name": "x"}):                # not a list: use the default styles
        data["learning"]["options"]["styles"] = styles
        path.write_text(json.dumps(data))
        assert learning.settings(path)["options"]["styles"] == learning.DEFAULTS["options"]["styles"]
    data["learning"]["options"].update(
        stop_loss_pct=0, take_profit_pct=0,                       # 0 would close everything at once
        styles=[{"name": "far", "min_dte": 1e400, "max_dte": True, "otm_pct": float("nan")}])
    path.write_text(json.dumps(data))
    cfg = learning.settings(path)
    assert cfg["options"]["stop_loss_pct"] == 0.3 and cfg["options"]["take_profit_pct"] == 1.0
    assert cfg["options"]["styles"] == [{"name": "far", "min_dte": 7, "max_dte": 14, "otm_pct": 0.0}]
    data["learning"]["options"]["styles"] = learning.DEFAULTS["options"]["styles"]
    data["learning"]["options"].update(stop_loss_pct=None)
    path.write_text(json.dumps(data))

    symbol = far_expiry(30)
    broker = ExitBroker([pos(symbol, 4.0, 1.0, qty=1), pos("NVDA", 100.0, 95.0, qty=5.0)])
    lab, _ = learning_lab(tmp_path, monkeypatch, config_path=str(path), broker=broker)
    monkeypatch.setattr(lab, "_equity_market_open", lambda: True)

    result = lab.manage_exits()

    assert sorted(broker.closed) == sorted([symbol, "NVDA"]) and result["status"] == "ok"


def test_dashboard_shows_the_exit_rule_that_actually_governs_an_option(tmp_path, monkeypatch):
    symbol = far_expiry(30)
    broker = SimulatedPaperBroker(price=4.0)
    broker.place_order({"symbol": symbol, "side": "buy", "qty": 1})
    lab, _ = learning_lab(tmp_path, monkeypatch, broker=broker)

    plan = lab.portfolio_report()["positions"][0]["exit_plan"]
    assert plan["type"] == "stop_target" and plan["stop_price"] == 2.8 and plan["target_price"] == 8.0

    monkeypatch.delenv("ALPHALAB_LEARNING_MODE")
    assert lab.portfolio_report()["positions"][0]["exit_plan"]["type"] == "options_lifecycle"


def test_audit_log_write_failure_is_raised_as_an_alert(tmp_path, monkeypatch):
    from alpha_lab import service as service_module

    class FlakyAuditLog(service_module.AuditLog):
        def write(self, event, payload):
            if event == "order_submitted":
                raise OSError("disk full")
            return super().write(event, payload)

    monkeypatch.setattr(service_module, "AuditLog", FlakyAuditLog)
    lab, broker = learning_lab(tmp_path, monkeypatch)
    monkeypatch.setenv("ALPHALAB_LEARNING_OPTIONS", "off")
    force_alpha(lab, monkeypatch, tier="watchlist", composite=55.0)

    result = lab.place_trade(lab.create_idea(idea_payload())["id"], dry_run=False)

    assert result["accepted"] is True and len(broker.orders) == 1
    assert "Audit log write failed" in alert_titles(lab)


# ─── helpers ─────────────────────────────────────────────────────────────────

def test_option_expiry_parsing():
    assert learning.option_expiry("PLTR260918C00170000").isoformat() == "2026-09-18"
    assert learning.option_expiry("SPY270115P00725000").isoformat() == "2027-01-15"
    assert learning.option_expiry("NVDA") is None
    assert learning.option_expiry("BTCUSD") is None
    assert learning.option_expiry("NVDA269999C00170000") is None


def test_trading_days_until_expiry_skips_the_weekend():
    from datetime import date
    friday, monday = date(2026, 12, 11), date(2026, 12, 14)
    assert friday.weekday() == 4 and monday.weekday() == 0
    assert learning.trading_days_until(monday, friday) == 1          # not 3
    assert learning.trading_days_until(monday, date(2026, 12, 10)) == 2
    assert learning.trading_days_until(monday, monday) == 0
    assert learning.trading_days_until(friday, monday) == 0          # already past
    assert learning.trading_days_until(date(2026, 12, 18), monday) == 4


def test_settings_fall_back_to_defaults(tmp_path):
    path = tmp_path / "bare.json"
    path.write_text(json.dumps({"learning": {"options": {"close_at_dte": 3, "styles": []}}}))
    cfg = learning.settings(path)
    assert cfg["options"]["close_at_dte"] == 3
    assert cfg["options"]["stop_loss_pct"] == 0.3
    assert cfg["options"]["styles"] == learning.DEFAULTS["options"]["styles"]
    assert cfg["max_holding_days"] == 7
    assert learning.settings(tmp_path / "missing.json")["radar"]["min_catalyst_score"] == 50
