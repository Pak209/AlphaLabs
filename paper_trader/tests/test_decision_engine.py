from pathlib import Path

from paper_trader.audit_log import AuditLog
from paper_trader.decision_engine import evaluate_signal, serialize_decision
from paper_trader.models import RiskConfig, Signal


class FakeBroker:
    def __init__(self, positions=None, market_open=True, account=None, price=100):
        self.positions = positions or []
        self.market_open = market_open
        self.account = account or {"equity": "100000", "cash": "100000", "last_equity": "100000"}
        self.price = price

    def get_account(self):
        return self.account

    def get_positions(self):
        return self.positions

    def get_clock(self):
        return {"is_open": self.market_open}

    def get_latest_trade_price(self, symbol):
        return self.price


def config():
    return RiskConfig(
        min_confidence=0.75,
        max_position_size_usd=500,
        max_equity_pct_per_trade=0.02,
        max_trades_per_day=5,
        max_open_positions=3,
        approved_tickers={"NVDA"},
        stop_loss_pct=0.04,
        take_profit_pct=0.08,
        max_daily_drawdown_pct=0.03,
    )


def crypto_config(**overrides):
    base = {
        "min_confidence": 0.75,
        "max_position_size_usd": 250,
        "max_equity_pct_per_trade": 0.01,
        "max_trades_per_day": 3,
        "max_open_positions": 2,
        "approved_tickers": {"BTC/USD", "ETH/USD", "SOL/USD"},
        "stop_loss_pct": 0.03,
        "take_profit_pct": 0.06,
        "max_daily_drawdown_pct": 0.02,
        "allow_short": True,
    }
    base.update(overrides)
    return RiskConfig(**base)


def signal(**overrides):
    payload = {
        "ticker": "NVDA",
        "bias": "bullish",
        "confidence": 0.8,
        "timeframe": "intraday",
        "reason": "relative strength",
        "source": "market_scan_bot",
        "timestamp": "2026-06-04T13:00:00Z",
    }
    payload.update(overrides)
    return Signal.from_dict(payload)


def test_accepts_valid_dry_run(tmp_path: Path):
    decision = evaluate_signal(signal(), config(), FakeBroker(), AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is True
    assert decision.action == "dry_run"
    assert decision.order_payload["symbol"] == "NVDA"
    assert decision.order_payload["notional"] == 500


def test_alpha_rides_through_decision(tmp_path: Path):
    alpha = {"composite_score": 82.5, "tier": "high_conviction"}
    decision = evaluate_signal(
        signal(), config(), FakeBroker(), AuditLog(tmp_path / "log.jsonl"),
        dry_run=True, alpha=alpha,
    )
    assert decision.alpha == alpha
    assert serialize_decision(decision)["alpha"] == alpha


def test_alpha_defaults_to_none(tmp_path: Path):
    decision = evaluate_signal(signal(), config(), FakeBroker(), AuditLog(tmp_path / "log.jsonl"))
    assert decision.alpha is None
    assert serialize_decision(decision)["alpha"] is None


def test_rejects_low_confidence(tmp_path: Path):
    decision = evaluate_signal(signal(confidence=0.5), config(), FakeBroker(), AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    assert "confidence" in decision.reasons[0]


def test_rejects_duplicate_position(tmp_path: Path):
    broker = FakeBroker(positions=[{"symbol": "NVDA"}])
    decision = evaluate_signal(signal(), config(), broker, AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    assert "duplicate position already open" in decision.reasons


def test_rejects_closed_market(tmp_path: Path):
    decision = evaluate_signal(signal(), config(), FakeBroker(market_open=False), AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    assert "market is closed" in decision.reasons


def test_allows_crypto_when_market_is_closed(tmp_path: Path):
    decision = evaluate_signal(
        signal(ticker="BTC/USD", asset_type="crypto"),
        crypto_config(),
        FakeBroker(market_open=False),
        AuditLog(tmp_path / "log.jsonl"),
        dry_run=True,
    )
    assert decision.accepted is True
    assert decision.order_payload["symbol"] == "BTC/USD"


def test_crypto_risk_limits_still_apply_when_market_is_closed(tmp_path: Path):
    decision = evaluate_signal(
        signal(ticker="BTC/USD", asset_type="crypto"),
        crypto_config(max_open_positions=1),
        FakeBroker(market_open=False, positions=[{"symbol": "ETH/USD"}]),
        AuditLog(tmp_path / "log.jsonl"),
        dry_run=True,
    )
    assert decision.accepted is False
    assert "max open positions reached" in decision.reasons


def test_crypto_duplicate_position_normalizes_slash_symbols(tmp_path: Path):
    decision = evaluate_signal(
        signal(ticker="BTC/USD", asset_type="crypto"),
        crypto_config(),
        FakeBroker(market_open=False, positions=[{"symbol": "BTCUSD"}]),
        AuditLog(tmp_path / "log.jsonl"),
        dry_run=True,
    )
    assert decision.accepted is False
    assert "duplicate position already open" in decision.reasons


def test_rejects_daily_drawdown(tmp_path: Path):
    broker = FakeBroker(account={"equity": "96000", "last_equity": "100000"})
    decision = evaluate_signal(signal(), config(), broker, AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    assert "max daily drawdown reached" in decision.reasons


# ─── Dollar stop for the day (optional; on top of the percentage stop) ───

def dollar_stop_config(limit):
    base = config()
    return RiskConfig(**{**base.__dict__, "max_daily_loss_usd": limit})


def daily_gate(decision):
    return next(record for record in decision.gate_results if record["gate"] == "daily_drawdown")


def test_dollar_day_stop_rejects_inside_the_percentage_stop(tmp_path: Path):
    # Down $300 of $100,000 is 0.3%, well inside the 3% stop.
    broker = FakeBroker(account={"equity": "99700", "last_equity": "100000"})
    decision = evaluate_signal(signal(), dollar_stop_config(300.0), broker, AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    assert decision.reasons == ["max daily drawdown reached"]
    record = daily_gate(decision)
    assert record["passed"] is False
    assert record["observed"] == 300.0 and record["threshold"] == 300.0
    assert decision.gate_context["daily_loss_usd"] == 300.0
    assert decision.gate_context["config"]["max_daily_loss_usd"] == 300.0


def test_dollar_day_stop_allows_a_smaller_loss_and_a_gain(tmp_path: Path):
    for equity in ("99700.01", "100000", "101500"):
        broker = FakeBroker(account={"equity": equity, "last_equity": "100000"})
        decision = evaluate_signal(signal(), dollar_stop_config(300.0), broker,
                                   AuditLog(tmp_path / f"{equity}.jsonl"), dry_run=True)
        assert decision.accepted is True, equity


def test_without_a_dollar_stop_only_the_percentage_stop_applies(tmp_path: Path):
    broker = FakeBroker(account={"equity": "97100", "last_equity": "100000"})      # down $2,900, 2.9%
    decision = evaluate_signal(signal(), config(), broker, AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is True
    assert config().max_daily_loss_usd is None
    record = daily_gate(decision)
    assert record["observed"] == 0.029 and record["threshold"] == 0.03


def test_percentage_stop_still_binds_when_the_dollar_stop_is_looser(tmp_path: Path):
    # A $50,000 dollar stop on a $100,000 account never binds before 3% does.
    broker = FakeBroker(account={"equity": "96000", "last_equity": "100000"})
    decision = evaluate_signal(signal(), dollar_stop_config(50000.0), broker, AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    record = daily_gate(decision)
    assert record["observed"] == 0.04 and record["threshold"] == 0.03


# ─── Gate-trace telemetry (observability only; decisions must be unchanged) ───

def test_accepted_decision_records_all_gates_passed(tmp_path: Path):
    decision = evaluate_signal(signal(), config(), FakeBroker(), AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is True
    assert decision.gate_results is not None
    assert all(record["passed"] for record in decision.gate_results)
    gate_names = [record["gate"] for record in decision.gate_results]
    assert "confidence" in gate_names
    assert "watchlist" in gate_names
    assert "market_open" in gate_names
    # Bullish equity signal: short-guards do not apply and must not be recorded.
    assert "short_allowed" not in gate_names
    assert "crypto_long_only" not in gate_names
    assert serialize_decision(decision)["first_failed_gate"] is None


def test_rejected_confidence_records_observed_vs_threshold(tmp_path: Path):
    decision = evaluate_signal(signal(confidence=0.5), config(), FakeBroker(), AuditLog(tmp_path / "log.jsonl"))
    assert decision.accepted is False
    assert decision.reasons == ["confidence 0.50 below threshold 0.75"]
    record = next(r for r in decision.gate_results if r["gate"] == "confidence")
    assert record["passed"] is False
    assert record["observed"] == 0.5
    assert record["threshold"] == 0.75
    assert record["comparator"] == ">="
    assert record["detail"] == "confidence 0.50 below threshold 0.75"
    assert serialize_decision(decision)["first_failed_gate"] == "confidence"


def test_gate_trace_records_first_failure_in_gate_order(tmp_path: Path):
    # Low confidence AND closed market: both recorded, confidence fails first.
    decision = evaluate_signal(
        signal(confidence=0.5), config(), FakeBroker(market_open=False), AuditLog(tmp_path / "log.jsonl")
    )
    failed = [r["gate"] for r in decision.gate_results if not r["passed"]]
    assert failed == ["confidence", "market_open"]
    assert serialize_decision(decision)["first_failed_gate"] == "confidence"


def test_bearish_crypto_records_long_only_gate(tmp_path: Path):
    decision = evaluate_signal(
        signal(ticker="BTC/USD", asset_type="crypto", bias="bearish"),
        crypto_config(),
        FakeBroker(market_open=False),
        AuditLog(tmp_path / "log.jsonl"),
    )
    assert decision.accepted is False
    record = next(r for r in decision.gate_results if r["gate"] == "crypto_long_only")
    assert record["passed"] is False
    # Crypto never evaluates the equity market-open gate.
    assert "market_open" not in [r["gate"] for r in decision.gate_results]


def test_gate_context_captures_broker_state_inputs(tmp_path: Path):
    broker = FakeBroker(positions=[{"symbol": "NVDA"}], account={"equity": "96000", "last_equity": "100000"})
    decision = evaluate_signal(signal(), config(), broker, AuditLog(tmp_path / "log.jsonl"))
    context = decision.gate_context
    assert context["open_positions"] == 1
    assert context["position_tickers"] == ["NVDA"]
    assert context["has_position_in_ticker"] is True
    assert context["equity"] == 96000.0
    assert context["last_equity"] == 100000.0
    assert context["drawdown_pct"] == 0.04
    assert context["config"]["min_confidence"] == 0.75
    # Behavior unchanged: same rejection reasons as before instrumentation.
    assert "duplicate position already open" in decision.reasons
    assert "max daily drawdown reached" in decision.reasons


def option_contract(symbol="NVDA260821C00180000", cost=300.0):
    return {"contract_symbol": symbol, "estimated_cost_usd": cost}


def test_option_signal_not_blocked_by_equity_position(tmp_path: Path):
    # PR-A: holding NVDA shares no longer blocks a defined-risk NVDA option.
    broker = FakeBroker(positions=[{"symbol": "NVDA"}])
    decision = evaluate_signal(
        signal(asset_type="option"), config(), broker, AuditLog(tmp_path / "log.jsonl"),
        dry_run=True, option=option_contract(),
    )
    assert decision.accepted is True
    assert decision.order_payload["symbol"] == "NVDA260821C00180000"


def test_option_signal_blocked_by_option_position_on_same_underlying(tmp_path: Path):
    broker = FakeBroker(positions=[{"symbol": "NVDA260821C00180000"}])
    decision = evaluate_signal(
        signal(asset_type="option"), config(), broker, AuditLog(tmp_path / "log.jsonl"),
        dry_run=True, option=option_contract("NVDA260918P00170000"),
    )
    assert decision.accepted is False
    assert "duplicate position already open" in decision.reasons


def test_equity_signal_unaffected_by_option_position(tmp_path: Path):
    # Pre-existing semantics preserved: an option position never blocked equity.
    broker = FakeBroker(positions=[{"symbol": "NVDA260821C00180000"}])
    decision = evaluate_signal(signal(), config(), broker, AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is True


def test_option_duplicate_does_not_false_match_prefix_tickers(tmp_path: Path):
    # 'A' option signal must not match an AAPL contract via startswith.
    broker = FakeBroker(positions=[{"symbol": "AAPL260821C00180000"}])
    decision = evaluate_signal(
        signal(ticker="A", asset_type="option"),
        RiskConfig(min_confidence=0.75, max_position_size_usd=500, max_equity_pct_per_trade=0.02,
                   max_trades_per_day=5, max_open_positions=3, approved_tickers={"A"},
                   stop_loss_pct=0.04, take_profit_pct=0.08, max_daily_drawdown_pct=0.03),
        broker, AuditLog(tmp_path / "log.jsonl"), dry_run=True, option=option_contract("A260821C00050000", 90.0),
    )
    assert decision.accepted is True


# ─── order shapes Alpaca accepts ─────────────────────────────────────────────
# A notional (fractional) equity order is only accepted with time_in_force
# "day", and a short sale cannot be fractional. Both used to be sent in a shape
# the broker answers with HTTP 422, so a swing long or any equity short could
# pass every gate and still never be placed.

def short_config(**overrides):
    base = dict(min_confidence=0.75, max_position_size_usd=500, max_equity_pct_per_trade=0.02,
                max_trades_per_day=5, max_open_positions=3, approved_tickers={"NVDA"},
                stop_loss_pct=0.04, take_profit_pct=0.08, max_daily_drawdown_pct=0.03, allow_short=True)
    base.update(overrides)
    return RiskConfig(**base)


def test_swing_equity_buy_is_a_day_order(tmp_path: Path):
    decision = evaluate_signal(signal(timeframe="swing"), config(), FakeBroker(),
                               AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is True
    assert decision.order_payload == {"symbol": "NVDA", "side": "buy", "type": "market",
                                      "time_in_force": "day", "notional": 500.0}


def test_crypto_order_stays_gtc(tmp_path: Path):
    decision = evaluate_signal(signal(ticker="BTC/USD", asset_type="crypto", timeframe="swing"),
                               crypto_config(), FakeBroker(market_open=False),
                               AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.order_payload["time_in_force"] == "gtc"


def test_equity_short_is_sized_in_whole_shares_rounded_down(tmp_path: Path):
    decision = evaluate_signal(signal(bias="bearish"), short_config(), FakeBroker(price=130),
                               AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is True
    assert decision.qty == 3.0                                   # $500 / $130 = 3.85 -> 3 shares
    assert isinstance(decision.order_payload["qty"], int)        # sent as 3, never 3.0
    assert decision.order_payload == {"symbol": "NVDA", "side": "sell", "type": "market",
                                      "time_in_force": "day", "qty": 3.0}


def test_equity_short_below_one_share_is_rejected_with_a_reason(tmp_path: Path):
    decision = evaluate_signal(signal(bias="bearish"), short_config(), FakeBroker(price=640),
                               AuditLog(tmp_path / "log.jsonl"), dry_run=True)
    assert decision.accepted is False
    assert decision.reasons == ["per-trade budget is below one whole share; shorts cannot be fractional"]
    gate = decision.gate_results[-1]
    assert gate["gate"] == "short_whole_share" and gate["passed"] is False and gate["stage"] == "sizing"
