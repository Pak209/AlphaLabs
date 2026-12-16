from __future__ import annotations

import contextvars
import json
import os
from pathlib import Path
from typing import Any
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from paper_trader.alpaca_client import AlpacaAPIError, AlpacaClient, AlpacaSafetyError, load_credentials_from_env
from paper_trader.audit_log import AuditLog
from paper_trader.config import load_config
from paper_trader.decision_engine import evaluate_signal, serialize_decision
from paper_trader.models import Signal
from paper_trader.simulated_broker import SimulatedPaperBroker

from . import learning
from .analyst import build_market_briefing, build_trade_explanation, chat_reply
from .database import connect, init_db, resolve_db_path
from .models import normalize_idea_payload
from .notifications import NotificationCenter, live_execution_enabled
from .options_selector import OptionSelectionError, select_atm_contract
from .catalysts import get_catalyst_radar, import_catalysts_payload
from .crypto_signals import btc_signal_from_market
from .scanning import (
    CRYPTO_SCAN_COOLDOWN_MINUTES, MAX_SIMULATED_CRYPTO_IDEAS_PER_DAY,
    catalyst_source_accounting, crypto_scanner_summary, crypto_signal_log,
    scanner_summary,
)
from .market_context import (
    current_market_regime, latest_briefing_context,
    regular_equity_session_open, safe_market_payload, validation_price,
)
from .daily_brief import build_daily_market_brief
from .live_sources import fetch_intraday
from .market_data import (
    CRYPTO_ALLOWLIST,
    CRYPTO_COINS,
    build_trending_stock_signals,
    get_bitcoin_market,
    get_crypto_market,
    get_business_brief,
    get_liquidity_flows,
    normalize_crypto_symbol,
)
from .repository import AlphaLabRepository
from .review_api import build_review_briefing, build_review_opportunity
from .performance import build_performance_report
from .scoring_engine import (
    composite, score_catalyst, score_narrative, score_macro, score_price_volume,
    catalyst_inputs_from_idea, narrative_inputs_for_ticker,
)
from .scoring_models import MacroInputs, PriceVolumeInputs
from .waterfall import build_rejection_waterfall
from .options_flow import (
    OptionsFlowProvider, StubOptionsFlowProvider, PolygonOptionsFlowProvider, score_options_flow,
    component_from_signal as options_component_from_signal,
)
from .dark_pool import (
    DarkPoolProvider, StubDarkPoolProvider, score_institutional,
    component_from_signal as institutional_component_from_signal,
)
from .futures_pulse import (
    FuturesDataProvider, PolygonFuturesProvider, StubFuturesDataProvider,
    build_pulse_report, report_to_strategy_signals,
)


DEFAULT_RISK_CONFIG = "alpha_lab/config.example.json"
DEFAULT_AUDIT_LOG = "alpha_lab/data/audit.jsonl"
FALSE_ENV_VALUES = {"0", "false", "no", "off"}
# OCC option suffix (underlying + YYMMDD + C/P + strike) — exit manager skips these.
_OCC_SUFFIX_RE_SERVICE = __import__("re").compile(r"\d{6}[CP]\d{8}$")

# Set while learning mode places the option leg that accompanies an equity
# trade. _log_execution_attempt stamps it on the audit row as "_leg", and the
# per-idea diagnostics skip rows that carry it.
PAIRED_OPTION_LEG = "paired_option"
_ATTEMPT_LEG: contextvars.ContextVar = contextvars.ContextVar("alphalab_attempt_leg", default=None)

# How long an open paper trade may have no matching broker position before
# the exit pass stops waiting for it and marks the row unreconciled.
_UNRECONCILED_GRACE_MINUTES = 30
# How long a closing order may stay unfilled, or unreadable, before the exit
# pass says so in an alert.
_EXIT_ORDER_PATIENCE_MINUTES = 60
# An order in one of these states can still fill.
_ORDER_WORKING_STATES = {
    "new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding",
    "held", "calculated", "pending_replace", "replaced", "pending_cancel", "stopped",
}


class AlphaLabService:
    # Single source of truth lives in scanning.py (Phase 2 PR8); the class
    # attributes remain for the Tier-B DB accessors that read them via self.
    _CRYPTO_SCAN_COOLDOWN_MINUTES = CRYPTO_SCAN_COOLDOWN_MINUTES
    _MAX_SIMULATED_CRYPTO_IDEAS_PER_DAY = MAX_SIMULATED_CRYPTO_IDEAS_PER_DAY

    def __init__(
        self,
        db_path: str | None = None,
        risk_config_path: str = DEFAULT_RISK_CONFIG,
        audit_log_path: str = DEFAULT_AUDIT_LOG,
        options_flow_provider: OptionsFlowProvider | None = None,
        dark_pool_provider: DarkPoolProvider | None = None,
        futures_data_provider: FuturesDataProvider | None = None,
    ):
        # Resolve the DB path once, here: an explicit db_path (tests, callers)
        # wins; otherwise production entry points that loaded .env get
        # ALPHA_LAB_DB_PATH, and local dev falls back to the default. Every
        # method below uses self.db_path, so the whole service stays on one DB.
        self.db_path = resolve_db_path(db_path)
        self.risk_config_path = risk_config_path
        self.audit_log_path = audit_log_path
        # Signal-source providers default to stubs ("no data" -> neutral, no
        # conviction effect). Inject a live feed to activate the modifiers.
        self.options_flow_provider = options_flow_provider or StubOptionsFlowProvider()
        self.dark_pool_provider = dark_pool_provider or StubDarkPoolProvider()
        # Futures Pulse reads from Polygon/Massive Futures v1 when POLYGON_API_KEY
        # is set; otherwise the live provider returns no data (neutral) per call.
        self.futures_data_provider = futures_data_provider or PolygonFuturesProvider()
        # Notification center is lazily built (shares this service's DB path) so
        # event-driven alerts can be fired without constructing one per call.
        self._notifications: NotificationCenter | None = None
        init_db(self.db_path)
        with connect(self.db_path) as conn:
            AlphaLabRepository(conn).seed_defaults()

    @property
    def notifications(self) -> NotificationCenter:
        if self._notifications is None:
            self._notifications = NotificationCenter(db_path=self.db_path)
        return self._notifications

    # ----------------------------------------------------------------------- #
    # DB identity, heartbeat, and status — used by /api/health, the status
    # command, and the runtime verifier to PROVE the API and scheduler share one
    # database file (same path AND same inode/device), not just the same string.
    # ----------------------------------------------------------------------- #
    def db_identity(self) -> dict[str, Any]:
        """Resolved DB path plus filesystem identity (device:inode) when it exists.

        Two processes that report the same device:inode are demonstrably writing
        the SAME file even if symlinks or differing relative paths are involved.
        """
        path = Path(self.db_path).expanduser().resolve()
        identity: dict[str, Any] = {"db_path": str(path), "db_exists": path.exists()}
        if path.exists():
            st = path.stat()
            identity["db_inode"] = f"{st.st_dev}:{st.st_ino}"
            identity["db_size_bytes"] = st.st_size
            identity["db_modified"] = datetime.fromtimestamp(st.st_mtime, timezone.utc).astimezone().isoformat()
        else:
            identity["db_inode"] = None
        return identity

    def record_scheduler_heartbeat(self, label: str = "scheduler") -> dict[str, Any]:
        """Upsert a single liveness row into app_config on the SHARED DB.

        The scheduler calls this on startup and on a periodic job, so the status
        command / dashboard can show that the always-on writer is alive AND prove
        it is writing the same database the dashboard reads (db_path is stamped).
        """
        beat = {
            "timestamp": datetime.now(timezone.utc).astimezone().isoformat(),
            "pid": os.getpid(),
            "label": label,
            "db_path": str(Path(self.db_path).expanduser().resolve()),
            "scheduler_mode": os.getenv("ALPHALAB_SCHEDULER_MODE", "dry_run").strip().lower() or "dry_run",
        }
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO app_config (key, value_json, updated_at) VALUES ('scheduler_heartbeat', ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=CURRENT_TIMESTAMP",
                (json.dumps(beat, sort_keys=True),),
            )
            conn.commit()
        return beat

    def get_scheduler_heartbeat(self) -> dict[str, Any] | None:
        """Return the last recorded scheduler heartbeat, or None if never written."""
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value_json, updated_at FROM app_config WHERE key='scheduler_heartbeat'"
            ).fetchone()
        if not row:
            return None
        try:
            beat = json.loads(row["value_json"])
        except (TypeError, ValueError):
            beat = {}
        beat.setdefault("updated_at", row["updated_at"])
        return beat

    def db_status(self) -> dict[str, Any]:
        """One-shot operational snapshot of the active database.

        Powers `python -m alpha_lab.db_status` and the /api/health summary:
        active path, existence, idea/trade counts, and the latest scheduler
        heartbeat + scanner-run timestamps (the scheduler's "is it alive" signal).
        """
        status = self.db_identity()
        with connect(self.db_path) as conn:
            status["ideas_count"] = int(conn.execute("SELECT COUNT(*) FROM alpha_ideas").fetchone()[0])
            status["trades_count"] = int(conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0])
            status["catalyst_events_count"] = int(
                conn.execute("SELECT COUNT(*) FROM catalyst_events").fetchone()[0]
            )
            last_run = conn.execute(
                "SELECT source, created_at FROM scanner_runs ORDER BY datetime(created_at) DESC, id DESC LIMIT 1"
            ).fetchone()
        status["last_scanner_run_at"] = last_run["created_at"] if last_run else None
        status["last_scanner_run_source"] = last_run["source"] if last_run else None
        heartbeat = self.get_scheduler_heartbeat()
        status["scheduler_heartbeat_at"] = heartbeat.get("timestamp") if heartbeat else None
        status["scheduler_heartbeat"] = heartbeat
        return status


    def rejection_waterfall(self, limit: int = 5000) -> dict[str, Any]:
        """Read-only rejection waterfall across the whole pipeline.

        Delegates to alpha_lab.waterfall.build_rejection_waterfall — extracted
        in Phase 2 PR1 (docs/PHASE2_PLAN.md); output contract pinned by
        tests/test_waterfall_golden.py. Never mutates anything.
        """
        return build_rejection_waterfall(self.db_path, limit=limit)

    def _score_idea(self, idea: dict[str, Any]) -> Any:
        """
        Full Alpha Score for an idea: catalyst + price/volume + narrative +
        options-flow + institutional + macro, with the CRITICAL-RULE hard gate
        enforced inside composite(). Flow/institutional come from the configured
        providers (stubs by default -> neutral). The agent signals are returned
        alongside the score so they can be logged with the trade.
        """
        ticker = idea.get("ticker")
        options_signal = score_options_flow(self.options_flow_provider.fetch(ticker), ticker)
        institutional_signal = score_institutional(self.dark_pool_provider.fetch(ticker), ticker)
        pv_inputs = self._price_volume_inputs(idea)
        alpha = composite(
            # The live gap doubles as the catalyst "surprise" input — without it
            # surprise sat frozen at its floor (gap 0 -> 20) for every idea.
            catalyst=score_catalyst(catalyst_inputs_from_idea(idea, gap_pct=pv_inputs.gap_pct)),
            narrative=score_narrative(narrative_inputs_for_ticker(ticker)),
            macro=score_macro(MacroInputs()),
            price_volume=score_price_volume(pv_inputs),
            options=options_component_from_signal(options_signal),
            institutional=institutional_component_from_signal(institutional_signal),
        )
        return alpha, options_signal, institutional_signal

    # A move smaller than this (in %) is treated as no clear directional read, so
    # market noise neither confirms nor penalizes the thesis.
    _PV_GAP_DEADBAND_PCT = 0.25

    def _price_volume_inputs(self, idea: dict[str, Any]) -> PriceVolumeInputs:
        """
        Build price/volume confirmation inputs for the hard gate.

        Equities/options: pull a live Polygon intraday snapshot (gap %, relative
        volume) and decide whether price ACTION confirms the idea's bias. Price
        direction drives the gate; elevated volume can boost confirmation but
        low/early-session volume stays neutral (never a penalty). On any miss
        (no POLYGON_API_KEY, bad ticker, network) we fall back to neutral, so the
        gate behaves exactly as before — conservative, not broken.

        Crypto/other: left neutral here (no equity snapshot applies).
        """
        bias = str(idea.get("bias") or "neutral").lower()
        asset_type = str(idea.get("asset_type") or "").lower()
        ticker = str(idea.get("ticker") or "").strip()
        if asset_type not in {"equity", "option"} or not ticker:
            return PriceVolumeInputs(bias=bias)

        snap = fetch_intraday(ticker)
        if snap.get("status") != "ok":
            return PriceVolumeInputs(bias=bias)

        gap = snap.get("gap_pct")
        rv = snap.get("relative_volume")

        trend_confirms = None
        if isinstance(gap, (int, float)) and abs(gap) >= self._PV_GAP_DEADBAND_PCT:
            if bias == "bullish":
                trend_confirms = gap > 0
            elif bias == "bearish":
                trend_confirms = gap < 0

        # Volume only counts as confirmation when it accompanies a price move IN
        # the thesis direction. High volume on a move AGAINST the bias is
        # disconfirming, not confirming, so we don't let it lift the score — it
        # stays neutral and price action drags the component below the gate.
        # Sub-1.0 (early-session cumulative) volume also stays neutral.
        relative_volume = (
            rv if (trend_confirms is True and isinstance(rv, (int, float)) and rv >= 1.0) else None
        )

        return PriceVolumeInputs(
            bias=bias,
            relative_volume=relative_volume,
            gap_pct=float(gap) if isinstance(gap, (int, float)) else 0.0,
            trend_confirms=trend_confirms,
        )

    def create_idea(self, payload: dict[str, Any]) -> dict[str, Any]:
        idea = normalize_idea_payload(payload)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            idea["market_regime"] = idea.get("market_regime") or current_market_regime(repo)
            created = repo.create_idea(idea)
            validation_price = self._validation_price(created["ticker"])
            repo.upsert_signal_evaluation(
                created["id"],
                self._initial_signal_evaluation(created, validation_price),
            )
            analyst_context = {**latest_briefing_context(conn), "reference_price": validation_price}
            explanation = build_trade_explanation({**idea, "id": created["id"]}, analyst_context)
            repo.create_trade_explanation(created["id"], explanation, {"source_payload": payload})
            if created.get("catalyst_event_id"):
                repo.link_catalyst_event_to_idea(int(created["catalyst_event_id"]), int(created["id"]))
            return self._with_business_brief(repo.get_idea(created["id"]))

    def import_ideas(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        raw_ideas = payload.get("signals") if isinstance(payload.get("signals"), list) else payload.get("ideas")
        if raw_ideas is None:
            raw_ideas = [payload]
        return [self.create_idea(item) for item in raw_ideas]

    def list_ideas(self, limit: int = 100) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return [self._with_business_brief(idea) for idea in AlphaLabRepository(conn).list_ideas(limit)]

    def import_and_test(self, payload: dict[str, Any]) -> dict[str, Any]:
        requested_mode = str(payload.get("execution_mode", "dry_run")).strip().lower()
        if requested_mode not in {"dry_run", "paper"}:
            raise ValueError("execution_mode must be dry_run or paper")
        if requested_mode == "paper" and os.getenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "").lower() != "true":
            raise ValueError("automation paper trading is disabled; set ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES=true to enable")

        dry_run = requested_mode != "paper"
        ideas = self.import_ideas(payload)
        results = []
        for idea in ideas:
            try:
                trade_result = self.place_trade(idea["id"], dry_run=dry_run)
            except Exception as exc:
                trade_result = {"accepted": False, "action": "error", "reasons": [str(exc)], "ticker": idea.get("ticker")}
            results.append({"idea": idea, "test_result": trade_result})
        return {"execution_mode": requested_mode, "dry_run": dry_run, "results": results}

    def test_new_ideas(self, dry_run: bool = True) -> dict[str, Any]:
        if not dry_run and os.getenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "").lower() != "true":
            raise ValueError("paper testing is disabled; set ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES=true to enable")
        ideas = [idea for idea in self.list_ideas(limit=500) if idea.get("status") == "new"]
        results = []
        for idea in ideas:
            try:
                results.append({"idea": idea, "test_result": self.place_trade(idea["id"], dry_run=dry_run)})
            except Exception as exc:
                results.append({"idea": idea, "test_result": {"accepted": False, "action": "error", "reasons": [str(exc)]}})
        return {"dry_run": dry_run, "results": results}

    def test_trending_strategies(self, dry_run: bool = True, limit: int = 3) -> dict[str, Any]:
        if not dry_run and os.getenv("ALPHALAB_ALLOW_MANUAL_PAPER_TRADES", "true").lower() != "true":
            raise ValueError("manual paper trading is disabled; set ALPHALAB_ALLOW_MANUAL_PAPER_TRADES=true to enable")
        if not self._equity_market_open():
            generated = self.generate_after_hours_btc_idea()
            return {
                "dry_run": dry_run,
                "mode": "after_hours_btc",
                "signals_created": 1,
                "results": [{"idea": generated["idea"], "test_result": {"accepted": False, "action": "needs_human_approval", "reasons": ["After-hours BTC idea created for approval before paper execution."]}}],
            }
        limit = max(1, min(int(limit), 5))
        signals = build_trending_stock_signals(limit=limit)
        ideas = [self.create_idea(signal) for signal in signals]
        results = []
        for idea in ideas:
            try:
                results.append({"idea": idea, "test_result": self.place_trade(idea["id"], dry_run=dry_run)})
            except Exception as exc:
                results.append({"idea": idea, "test_result": {"accepted": False, "action": "error", "reasons": [str(exc)]}})
        return {"dry_run": dry_run, "signals_created": len(ideas), "results": results}

    def poll_live_catalysts(self, dry_run: bool = True) -> dict[str, Any]:
        if not dry_run and os.getenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "").lower() != "true":
            raise ValueError("automation paper trading is disabled; set ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES=true to enable")
        intelligence = self.catalyst_intelligence(live=True, persist=True, generate_ideas=False)
        payload = {
            "signals": intelligence.get("signals", []),
            "catalysts": intelligence.get("catalysts", []),
            "live_status": intelligence.get("live_status"),
            "mode": intelligence.get("mode"),
            "source": "catalyst_intelligence",
            "timestamp": datetime.now(ZoneInfo("UTC")).isoformat(),
        }
        existing = self._recent_catalyst_theses()
        equity_market_open = self._equity_market_open()
        signals = []
        duplicates = 0
        deferred_market_closed = 0
        for signal in payload["signals"]:
            if signal["reason"] in existing:
                duplicates += 1
                continue
            # Defer equity/option signals while the market is closed instead of
            # creating an idea that is instantly rejected ("market is closed")
            # AND then permanently dedupe-blocked from re-testing after the
            # open. The catalyst stays fresh; the next in-session poll (every 3
            # minutes) imports it while it is actually tradeable.
            if str(signal.get("asset_type") or "equity") != "crypto" and not equity_market_open:
                deferred_market_closed += 1
                continue
            signals.append(signal)
        if not signals:
            summary = self._scanner_summary(
                candidates_found=len(payload.get("catalysts") or []),
                ideas_persisted=0,
                rejected=len(payload.get("catalysts") or []),
                skipped=duplicates + deferred_market_closed,
                reasons={"duplicate ticker/catalyst": duplicates, "deferred: equity market closed": deferred_market_closed, "not trade candidate": len(payload.get("catalysts") or []) - len(payload.get("signals") or [])},
                dry_run=dry_run,
                note="no new catalyst signals",
            )
            summary.update(self._catalyst_source_accounting(payload))
            self._record_scanner_run(
                "catalyst_radar",
                "poll_live",
                summary,
            )
            return {**payload, "signals": [], "test_result": {"dry_run": dry_run, "results": [], "note": "no new catalyst signals"}}
        result = self.import_and_test({"signals": signals, "execution_mode": "dry_run" if dry_run else "paper"})
        summary = self._scanner_summary(
            candidates_found=len(payload.get("catalysts") or []),
            ideas_persisted=len(result.get("results") or []),
            rejected=max(0, len(payload.get("catalysts") or []) - len(result.get("results") or [])),
            skipped=duplicates + deferred_market_closed,
            reasons={"duplicate ticker/catalyst": duplicates, "deferred: equity market closed": deferred_market_closed, "not trade candidate": len(payload.get("catalysts") or []) - len(payload.get("signals") or [])},
            dry_run=dry_run,
        )
        summary.update(self._catalyst_source_accounting(payload))
        self._record_scanner_run(
            "catalyst_radar",
            "poll_live",
            summary,
        )
        return {**payload, "signals": signals, "test_result": result}

    def catalyst_intelligence(
        self,
        payload: dict[str, Any] | None = None,
        live: bool = True,
        persist: bool = True,
        generate_ideas: bool = False,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Run Catalyst Intelligence: collect/score, optionally persist and test ideas."""
        # Learning mode lowers the radar floor so weaker catalysts are also
        # measured. The argument is only passed while the mode is on; with it
        # off the call is the standing one.
        radar_kwargs: dict[str, Any] = {}
        if learning.learning_mode():
            radar_kwargs["learning_radar"] = learning.settings(self.risk_config_path)["radar"]
        radar = get_catalyst_radar(payload, live=live, **radar_kwargs)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            regime = current_market_regime(repo)
            persisted = []
            for event in radar.get("catalysts", []):
                event = {**event, "market_regime": event.get("market_regime") or regime}
                if persist:
                    event = repo.upsert_catalyst_event(event)
                persisted.append(event)
            events_by_key = {
                (event.get("ticker"), event.get("headline"), event.get("source"), event.get("published_at")): event
                for event in persisted
            }
            signals = []
            for signal in radar.get("signals", []):
                key = (
                    signal.get("ticker"),
                    next((c.get("headline") for c in persisted if c.get("ticker") == signal.get("ticker") and (c.get("summary") == signal.get("catalyst") or c.get("headline") in signal.get("reason", ""))), ""),
                    None,
                    None,
                )
                event = next(
                    (
                        item for item in persisted
                        if item.get("ticker") == signal.get("ticker")
                        and item.get("catalyst_score") == signal.get("catalyst_score")
                        and (item.get("summary") == signal.get("catalyst") or item.get("headline") in signal.get("reason", ""))
                    ),
                    None,
                )
                signal = {**signal, "market_regime": signal.get("market_regime") or regime}
                if event:
                    signal["catalyst_event_id"] = event.get("id")
                    signal["catalyst_type"] = event.get("catalyst_type")
                    signal["catalyst_score"] = event.get("catalyst_score")
                    signal["strategy_tags"] = list(dict.fromkeys([event.get("strategy_label"), event.get("catalyst_type"), *signal.get("strategy_tags", [])]))
                    signal["source_refs"] = event.get("supporting_evidence") or signal.get("source_refs", [])
                signals.append(signal)
            test_result = None
            if generate_ideas and signals:
                test_result = self.import_and_test({"signals": signals, "execution_mode": "dry_run" if dry_run else "paper"})
                if persist and test_result:
                    for result in test_result.get("results", []):
                        idea = result.get("idea") or {}
                        event_id = idea.get("catalyst_event_id")
                        if event_id and idea.get("id"):
                            repo.link_catalyst_event_to_idea(int(event_id), int(idea["id"]))
            dashboard = repo.catalyst_intelligence_dashboard()
        return {
            **radar,
            "source": "catalyst_intelligence",
            "market_regime": dashboard.get("market_regime", None) or (persisted[0].get("market_regime") if persisted else "unknown"),
            "catalysts": persisted,
            "signals": signals,
            "dashboard": dashboard,
            "test_result": test_result,
        }

    def build_daily_brief(self, live_catalysts: bool = True) -> dict[str, Any]:
        return build_daily_market_brief(live_catalysts=live_catalysts)

    def futures_pulse(
        self,
        session_date: str | None = None,
        catalyst_ts: str | None = None,
        persist: bool = True,
        score_signals: bool = True,
        provider: FuturesDataProvider | None = None,
    ) -> dict[str, Any]:
        """Overnight Futures Pulse: build the premarket regime read from overnight
        futures aggregates, optionally persist it for backtesting, and attach a
        READ-ONLY strategy-scoring preview. This never places or approves a trade.

        ``provider`` overrides the default data provider for this call only — the
        scheduled nightly pull passes a throttled provider so the full board fills
        the backtest tables without tripping the free-plan rate limit.
        """
        report_model = build_pulse_report(
            provider or self.futures_data_provider, session_date=session_date, catalyst_ts=catalyst_ts,
        )
        # Build candidate signals from the typed model, then serialize to JSON.
        signals = report_to_strategy_signals(report_model) if score_signals else []
        report = report_model.model_dump()

        # Feed the watchlist into the existing scoring engine as a read-only
        # preview (tier/composite only) — no idea is created, no order is placed.
        scored: list[dict[str, Any]] = []
        for signal in signals:
            try:
                alpha = composite(
                    catalyst=score_catalyst(catalyst_inputs_from_idea(signal)),
                    narrative=score_narrative(narrative_inputs_for_ticker(signal.get("ticker"))),
                    macro=score_macro(MacroInputs()),
                    price_volume=score_price_volume(PriceVolumeInputs(bias=signal.get("bias", "neutral"))),
                )
                scored.append({
                    "ticker": signal["ticker"],
                    "bias": signal["bias"],
                    "composite_score": alpha.composite_score,
                    "tier": alpha.tier,
                    "thesis": signal["thesis"],
                    "strategy_tags": signal.get("strategy_tags", []),
                })
            except Exception as exc:
                scored.append({"ticker": signal.get("ticker"), "error": str(exc).splitlines()[0][:160]})

        report["strategy_signals"] = signals
        report["strategy_scoring_preview"] = scored

        if persist and report.get("status") == "ok":
            try:
                with connect(self.db_path) as conn:
                    snapshot_id = AlphaLabRepository(conn).save_futures_pulse(report)
                report["snapshot_id"] = snapshot_id
            except Exception as exc:
                report.setdefault("notes", []).append(
                    f"Snapshot persistence failed: {str(exc).splitlines()[0][:160]}")
        return report

    def run_overnight_futures_pull(
        self,
        session_date: str | None = None,
        catalyst_ts: str | None = None,
    ) -> dict[str, Any]:
        """Scheduled early-morning pull of the completed overnight session.

        Runs the pulse with a THROTTLED provider (default 13s/request, honoring
        POLYGON_FUTURES_MIN_INTERVAL_SEC) so the full 12-contract board stays under
        the free "Futures Basic" 5-requests/minute cap, then persists the snapshot
        into the SQLite backtest tables. Read-only — no idea is created, no order
        is placed. A no-op (nothing persisted) when POLYGON_API_KEY is unset.
        """
        interval = float(os.getenv("POLYGON_FUTURES_MIN_INTERVAL_SEC", "13") or 13)
        provider = PolygonFuturesProvider(min_interval_sec=interval)
        report = self.futures_pulse(
            session_date=session_date, catalyst_ts=catalyst_ts,
            persist=True, score_signals=True, provider=provider,
        )
        print(
            f"[alphalab-futures] overnight pull session={report.get('session_date')} "
            f"status={report.get('status')} regime={report.get('regime', {}).get('regime')} "
            f"snapshot_id={report.get('snapshot_id')}",
            flush=True,
        )
        return report

    def run_pv_source_compare(self) -> dict[str, Any]:
        """Scheduled Polygon-vs-Alpaca PV comparison for the renewal decision.

        Read-only: pulls both intraday snapshots for the equity book, records
        per-ticker gap%/rel-volume and whether the confirmation VERDICT would
        differ, and appends one evidence JSON to alpha_lab/data/pv_compare/.
        No idea, no order — pure measurement that accumulates the body of
        evidence for whether the free Alpaca route can replace paid Polygon.
        A no-op-ish empty result when neither source is configured."""
        from scripts.pv_source_compare import compare_pv_sources
        try:
            result = compare_pv_sources(write=True)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)[:200]}
        return {"status": "ok", **result["summary"], "report_path": result["report_path"]}

    def run_options_flow_preview(
        self,
        watchlist: list[str] | None = None,
        session_date: str | None = None,
        provider: OptionsFlowProvider | None = None,
    ) -> dict[str, Any]:
        """Read-only options-flow pre-scan preview with scanner accounting.

        This only fetches/grades context for a small watchlist and writes one
        scanner_runs summary. It never creates ideas, trades, orders, approvals,
        or broker calls.
        """
        symbols = self._options_preview_watchlist(watchlist)
        interval = float(os.getenv("POLYGON_OPTIONS_MIN_INTERVAL_SEC", "13") or 13)
        flow_provider = provider or PolygonOptionsFlowProvider(
            min_interval_sec=interval,
            session_date=session_date,
            max_contracts_per_side=int(os.getenv("POLYGON_OPTIONS_MAX_CONTRACTS_PER_SIDE", "4") or 4),
        )
        results = []
        has_data = 0
        no_data = 0
        bullish_or_bearish = 0
        for symbol in symbols:
            try:
                signal = score_options_flow(flow_provider.fetch(symbol), symbol)
            except Exception as exc:
                signal = score_options_flow(None, symbol)
                item = signal.model_dump()
                item["error"] = str(exc).splitlines()[0][:160]
                results.append(item)
                no_data += 1
                continue
            item = signal.model_dump()
            results.append(item)
            if signal.has_data:
                has_data += 1
                if signal.bias in {"bullish", "bearish"}:
                    bullish_or_bearish += 1
            else:
                no_data += 1
        reasons = {}
        if no_data:
            reasons["no options data or not entitled"] = no_data
        if has_data and not bullish_or_bearish:
            reasons["neutral options flow"] = has_data
        summary = self._scanner_summary(
            candidates_found=has_data,
            ideas_persisted=0,
            rejected=no_data,
            skipped=no_data,
            reasons=reasons,
            dry_run=True,
            note="read-only options-flow preview; no ideas/trades/orders created",
        )
        summary.update(
            {
                "enabled": bool(os.getenv("POLYGON_API_KEY", "").strip()) or provider is not None,
                "requests_attempted": len(symbols),
                "responses_received": has_data,
                "raw_items": len(symbols),
                "candidates_filtered": no_data,
                "source_problems": [] if has_data else ["no data, missing entitlement, missing key, or provider returned empty"],
            }
        )
        self._record_scanner_run("options_flow", "preview", summary)
        return {
            "status": "ok",
            "source": "options_flow",
            "read_only": True,
            "watchlist": symbols,
            "session_date": session_date,
            "summary": summary,
            "results": results,
        }

    def list_futures_snapshots(self, limit: int = 30) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_futures_snapshots(limit)

    def after_hours_btc(self) -> dict[str, Any]:
        btc = safe_market_payload(get_bitcoin_market)
        liquidity = safe_market_payload(get_liquidity_flows)
        crypto_flow = next((group for group in liquidity.get("groups", []) if group.get("name") == "Crypto Majors"), {})
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            pending = [
                idea for idea in repo.list_ideas(100)
                if str(idea.get("asset_type", "")).lower() == "crypto" and idea.get("status") in {"new", "needs_review", "approved"}
            ]
        return {
            "status": "ok" if btc.get("status") == "ok" else "unavailable",
            "mode": "after_hours_crypto",
            "asset_type": "crypto",
            "market_hours_note": "Equities/options stay restricted to market hours; BTC/crypto analysis is available 24/7.",
            "current_btc_thesis": btc,
            "crypto_flow": crypto_flow,
            "pending_crypto_ideas": pending,
            "approval_status": self._crypto_approval_summary(pending),
            "risk_status": self._crypto_risk_status(),
        }

    def generate_after_hours_btc_idea(self) -> dict[str, Any]:
        return self._generate_crypto_idea("BTC/USD")

    def _generate_crypto_idea(self, ticker: str) -> dict[str, Any]:
        market = get_crypto_market(ticker)
        signal = self._btc_signal_from_market(market)
        idea = normalize_idea_payload(signal)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            idea["market_regime"] = current_market_regime(repo)
            created = repo.create_idea(idea)
            explanation = build_trade_explanation({**idea, "id": created["id"]}, {"market_context": market.get("summary", ""), "source": market.get("source", "")})
            explanation["analyst_assisted"] = True
            repo.create_trade_explanation(created["id"], explanation, {"source_payload": signal, "btc_market": market})
            return {"idea": self._with_business_brief(repo.get_idea(created["id"])), "explanation": explanation, "btc": market}

    def generate_after_hours_crypto_ideas(self) -> dict[str, Any]:
        """Generate one after-hours idea per Alpaca-tradeable coin (BTC/LINK/HYPE)."""
        results: list[dict[str, Any]] = []
        for ticker in CRYPTO_COINS:
            try:
                results.append({"ticker": ticker, **self._generate_crypto_idea(ticker)})
            except Exception as exc:  # one coin's data failure must not block the rest
                results.append({"ticker": ticker, "status": "error", "error": str(exc)})
        return {"status": "ok", "asset_type": "crypto", "results": results}

    def generate_and_save_market_briefing(self, live_catalysts: bool = True) -> dict[str, Any]:
        base_brief = self.build_daily_brief(live_catalysts=live_catalysts)
        briefing = build_market_briefing(base_brief)
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).save_market_briefing(briefing)

    def list_market_briefings(self, limit: int = 20) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_market_briefings(limit)

    def review_briefing(self, limit: int = 50) -> dict[str, Any]:
        """Read-only review.v1 briefing: assemble the latest regime snapshot,
        stored market briefing, reviewable ideas, and pending approvals into the
        PM Approval UX contract. Never mutates state or places a trade."""
        from .scheduler import scheduler_safety_status  # local import avoids service<->scheduler cycle
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            futures_snapshots = repo.list_futures_snapshots(1)
            market_briefings = repo.list_market_briefings(1)
            ideas = repo.list_ideas(limit)
            pending = repo.list_pending_approvals(limit)
        return build_review_briefing(
            safety=scheduler_safety_status(),
            futures_snapshots=futures_snapshots,
            market_briefings=market_briefings,
            ideas=ideas,
            pending_approvals=pending,
        )

    def review_opportunity(self, idea_id: int) -> dict[str, Any]:
        """Read-only review.v1 Screen B detail for a single idea: fetch the idea
        and its latest analyst explanation and shape them into the OpportunityDetail
        contract. Never mutates state or places a trade. Raises KeyError if the idea
        does not exist (the API layer maps that to a 404)."""
        from .scheduler import scheduler_safety_status  # local import avoids service<->scheduler cycle
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            idea = repo.get_idea(idea_id)  # raises KeyError if missing
            explanation = repo.get_trade_explanation(idea_id)  # None when absent
        return build_review_opportunity(
            idea=idea,
            explanation=explanation,
            safety=scheduler_safety_status(),
        )

    def import_daily_brief_and_test(self, dry_run: bool = True, live_catalysts: bool = True) -> dict[str, Any]:
        if not dry_run and os.getenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "").lower() != "true":
            raise ValueError("automation paper trading is disabled; set ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES=true to enable")
        brief = self.build_daily_brief(live_catalysts=live_catalysts)
        existing = self._recent_daily_brief_theses()
        signals = [signal for signal in brief["signals"] if signal["reason"] not in existing]
        duplicates = len(brief.get("signals") or []) - len(signals)
        if not signals:
            self._record_scanner_run(
                "daily_market_brief",
                "import_and_test",
                self._scanner_summary(
                    candidates_found=len(brief.get("signals") or []),
                    ideas_persisted=0,
                    rejected=len(brief.get("signals") or []),
                    skipped=duplicates,
                    reasons={"duplicate thesis": duplicates, "no actionable signal": 0},
                    dry_run=dry_run,
                    note="no new daily brief signals",
                ),
            )
            return {**brief, "signals": [], "test_result": {"dry_run": dry_run, "results": [], "note": "no new daily brief signals"}}
        result = self.import_and_test({"signals": signals, "execution_mode": "dry_run" if dry_run else "paper"})
        self._record_scanner_run(
            "daily_market_brief",
            "import_and_test",
            self._scanner_summary(
                candidates_found=len(brief.get("signals") or []),
                ideas_persisted=len(result.get("results") or []),
                rejected=max(0, len(brief.get("signals") or []) - len(result.get("results") or [])),
                skipped=duplicates,
                reasons={"duplicate thesis": duplicates},
                dry_run=dry_run,
            ),
        )
        return {**brief, "signals": signals, "test_result": result}

    def poll_crypto_24_7(self) -> dict[str, Any]:
        """Crypto scanner that is independent from equity hours.

        Dry-run only, whatever the scheduler mode, with one exception: while
        learning mode is on and both arming switches are set it sends its
        signals for paper execution (docs/LEARNING_MODE.md).
        """
        paper = learning.feature_enabled("crypto") and learning.paper_armed()
        execution_mode = "paper" if paper else "dry_run"
        run_type = "paper_scan" if paper else "dry_run_scan"
        queued_reason = "queued for paper order" if paper else "queued for dry-run simulation"
        recent = self._recent_crypto_theses()
        cooldown = self._crypto_symbols_in_cooldown()
        open_positions = self._open_crypto_position_symbols()
        ideas_today = self._crypto_ideas_created_today()
        signals: list[dict[str, Any]] = []
        signal_logs: list[dict[str, Any]] = []
        unavailable = 0
        duplicates = 0
        skipped = 0
        daily_cap_skips = 0
        cooldown_skips = 0
        duplicate_position_skips = 0
        no_short_skips = 0
        for ticker in CRYPTO_ALLOWLIST:
            canonical = normalize_crypto_symbol(ticker)
            if ideas_today >= self._MAX_SIMULATED_CRYPTO_IDEAS_PER_DAY:
                daily_cap_skips += 1
                skipped += 1
                signal_logs.append(self._crypto_signal_log(canonical, reason="max simulated crypto ideas per day reached"))
                continue
            if canonical in open_positions:
                duplicate_position_skips += 1
                skipped += 1
                signal_logs.append(self._crypto_signal_log(canonical, reason="duplicate open crypto position"))
                continue
            if canonical in cooldown:
                cooldown_skips += 1
                skipped += 1
                signal_logs.append(self._crypto_signal_log(canonical, reason="per-symbol cooldown active"))
                continue
            market = safe_market_payload(lambda t=ticker: get_crypto_market(t))
            if market.get("status") not in {None, "ok"}:
                unavailable += 1
                signal_logs.append(
                    self._crypto_signal_log(
                        canonical,
                        reason=market.get("error") or "crypto market data unavailable",
                        freshness=market.get("last_updated") or market.get("fetched_at"),
                    )
                )
                continue
            signal = self._btc_signal_from_market(market)
            signal["ticker"] = canonical
            if signal.get("thesis") in recent:
                duplicates += 1
                skipped += 1
                signal_logs.append(
                    self._crypto_signal_log(
                        canonical,
                        signal=signal,
                        reason="duplicate thesis",
                        freshness=market.get("last_updated") or market.get("fetched_at"),
                    )
                )
                continue
            if signal.get("bias") == "bearish":
                no_short_skips += 1
                skipped += 1
                signal_logs.append(
                    self._crypto_signal_log(
                        canonical,
                        signal=signal,
                        reason="no shorts: Alpaca crypto is long-only",
                        freshness=market.get("last_updated") or market.get("fetched_at"),
                    )
                )
                continue
            signals.append(signal)
            signal_logs.append(
                self._crypto_signal_log(
                    canonical,
                    signal=signal,
                    reason=queued_reason,
                    freshness=market.get("last_updated") or market.get("fetched_at"),
                )
            )
            ideas_today += 1
        if not signals:
            note = "no new crypto signal" if (duplicates or not unavailable) else "crypto market data unavailable"
            status = "unavailable" if unavailable and not duplicates else "ok"
            summary = self._crypto_scanner_summary(
                candidates_found=len(CRYPTO_ALLOWLIST) - unavailable,
                ideas_persisted=0,
                rejected=unavailable + no_short_skips + duplicate_position_skips + daily_cap_skips,
                skipped=skipped,
                reasons={
                    "duplicate thesis": duplicates,
                    "crypto market data unavailable": unavailable,
                    "per-symbol cooldown active": cooldown_skips,
                    "duplicate open crypto position": duplicate_position_skips,
                    "max simulated crypto ideas per day reached": daily_cap_skips,
                    "no shorts: Alpaca crypto is long-only": no_short_skips,
                },
                note=note,
                signal_logs=signal_logs,
                **({"paper_orders_allowed": True} if paper else {}),
            )
            self._record_scanner_run("crypto_24_7", run_type, summary)
            return {"status": status, "asset_type": "crypto", "signals": [],
                    "test_result": {"dry_run": not paper, "results": [], "note": note}, "signal_logs": signal_logs}
        result = self.import_and_test({"signals": signals, "execution_mode": execution_mode})
        for item in result.get("results") or []:
            idea = item.get("idea") or {}
            test_result = item.get("test_result") or {}
            symbol = normalize_crypto_symbol(str(idea.get("ticker") or ""))
            for log in signal_logs:
                if log.get("symbol") == symbol:
                    alpha = test_result.get("alpha") or {}
                    log["alpha_tier"] = alpha.get("tier")
                    log["alpha_composite"] = alpha.get("composite_score")
                    log["paper_eligible"] = bool(test_result.get("paper_eligible"))
                    log["paper_eligibility_reason"] = test_result.get("paper_eligibility_reason") or "; ".join(test_result.get("reasons") or [])
                    log["dry_run_action"] = test_result.get("action")
                    break
        summary = self._crypto_scanner_summary(
                candidates_found=len(signals),
                ideas_persisted=len(result.get("results") or []),
                rejected=unavailable + no_short_skips + duplicate_position_skips + daily_cap_skips,
                skipped=skipped,
                reasons={
                    "duplicate thesis": duplicates,
                    "crypto market data unavailable": unavailable,
                    "per-symbol cooldown active": cooldown_skips,
                    "duplicate open crypto position": duplicate_position_skips,
                    "max simulated crypto ideas per day reached": daily_cap_skips,
                    "no shorts: Alpaca crypto is long-only": no_short_skips,
                },
                signal_logs=signal_logs,
                **({"paper_orders_allowed": True} if paper else {}),
        )
        self._record_scanner_run("crypto_24_7", run_type, summary)
        return {"status": "ok", "asset_type": "crypto", "signals": signals, "test_result": result, "signal_logs": signal_logs}

    def poll_weekend_crypto(self, dry_run: bool = True) -> dict[str, Any]:
        return self.poll_crypto_24_7()

    def analyst_chat(self, message: str, history: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Advisory markets chat grounded in current AlphaLab data (read-only).

        Assembles a compact live context (recent catalysts, scored ideas, latest
        brief) and asks the LLM analyst. This NEVER places or approves a trade —
        it only reads context and returns text.
        """
        message = str(message or "").strip()
        if not message:
            raise ValueError("message is required")
        context = self._chat_context()
        return chat_reply(message, context=context, history=history or [])

    def _chat_context(self) -> dict[str, Any]:
        from .catalysts import get_catalyst_radar
        ctx: dict[str, Any] = {}
        try:
            radar = get_catalyst_radar(live=True)
            items = radar.get("catalysts") or radar.get("items") or []
            ctx["recent_catalysts"] = [
                {"ticker": c.get("ticker"), "headline": c.get("headline"),
                 "source": c.get("source"), "published_at": c.get("published_at")}
                for c in items[:15]
            ]
        except Exception as exc:
            ctx["recent_catalysts_error"] = str(exc).splitlines()[0][:160]
        try:
            ctx["scored_ideas"] = [
                {"ticker": i.get("ticker"), "bias": i.get("bias"), "status": i.get("status"),
                 "confidence": i.get("confidence"), "thesis": str(i.get("thesis") or "")[:200]}
                for i in self.list_ideas(limit=15)
            ]
        except Exception as exc:
            ctx["scored_ideas_error"] = str(exc).splitlines()[0][:160]
        try:
            briefs = self.list_market_briefings(limit=1)
            if briefs:
                b = briefs[0]
                ctx["latest_brief"] = {
                    "generated_at": b.get("generated_at") or b.get("created_at"),
                    "tone": b.get("broad_market_tone"),
                    "themes": b.get("themes"),
                    "candidates": b.get("candidate_tickers_to_monitor"),
                }
        except Exception as exc:
            ctx["latest_brief_error"] = str(exc).splitlines()[0][:160]
        return ctx

    def set_idea_status(self, idea_id: int, status: str, reason: str = "") -> dict[str, Any]:
        with connect(self.db_path) as conn:
            return self._with_business_brief(AlphaLabRepository(conn).update_idea_status(idea_id, status, reason))

    def run_decision(self, idea_id: int, dry_run: bool = True, as_option: bool = False) -> dict[str, Any]:
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            idea = repo.get_idea(idea_id)
            # Learning rules govern a preview whenever the mode is on, and a
            # real order only while the scheduler is armed (learning.applies).
            learning_rules = learning.applies(dry_run)
            selection = None
            if as_option:
                # The standing call keeps its one-argument shape.
                selection = (self._select_option_contract(idea, learning_rules=True) if learning_rules
                             else self._select_option_contract(idea))
            signal = self._signal_from_idea(idea, as_option=as_option)
            broker = self._broker(dry_run=True)
            # Standing profiles unless the learning rules apply, in which case
            # the learning limits do (more names and trades, smaller size).
            config_profile = learning.risk_profile(signal.asset_type, dry_run=dry_run)
            alpha_score, options_signal, institutional_signal = self._score_idea(idea)
            alpha = alpha_score.model_dump()
            decision = evaluate_signal(
                signal,
                load_config(self.risk_config_path, profile=config_profile),
                broker,
                AuditLog(self.audit_log_path),
                dry_run=dry_run,
                alpha=alpha,
                option=selection,
            )
            payload = serialize_decision(decision)
            payload["options_flow"] = options_signal.model_dump()
            payload["institutional"] = institutional_signal.model_dump()
            if selection:
                payload["option"] = selection
            if learning_rules:
                payload["learning_mode"] = True
                payload["risk_profile"] = config_profile
            decision_log_id = repo.log_decision(idea_id, payload["action"], payload["reasons"], payload)
            payload["decision_log_id"] = decision_log_id
            if not decision.accepted:
                repo.update_idea_status(idea_id, "rejected", "; ".join(decision.reasons))
            elif dry_run:
                repo.update_idea_status(idea_id, "accepted")
            return payload

    def place_trade(self, idea_id: int, dry_run: bool = True, as_option: bool = False) -> dict[str, Any]:
        pre_gate_records: list[dict[str, Any]] = []
        if not dry_run:
            approval_error, approval_record = self._paper_execution_approval_check(idea_id, as_option=as_option)
            if approval_error:
                self._log_execution_attempt(idea_id, approval_error, dry_run=dry_run)
                if approval_error.get("action") == "needs_human_approval":
                    self._notify_approval_required(idea_id, approval_error)
                return approval_error
            pre_gate_records.append(approval_record)
        try:
            decision = self.run_decision(idea_id, dry_run=dry_run, as_option=as_option)
        except OptionSelectionError as exc:
            reason = f"No tradeable option contract: {exc}"
            with connect(self.db_path) as conn:
                repo = AlphaLabRepository(conn)
                ticker = "unknown"
                try:
                    ticker = repo.get_idea(idea_id).get("ticker", "unknown")
                except Exception:
                    pass
                repo.update_idea_status(idea_id, "rejected", reason)
            result = {
                "accepted": False,
                "action": "no_option_contract",
                "reasons": [reason],
                "ticker": ticker,
                "notional": None,
                "qty": None,
                "order_payload": None,
                "order_response": {"submitted": False, "message": "No Alpaca paper order was placed."},
            }
            self._log_execution_attempt(idea_id, result, dry_run=dry_run)
            return result
        except (AlpacaAPIError, AlpacaSafetyError, OSError) as exc:
            reason = self._friendly_broker_error(exc)
            ticker = "unknown"
            with connect(self.db_path) as conn:
                repo = AlphaLabRepository(conn)
                try:
                    ticker = repo.get_idea(idea_id).get("ticker", "unknown")
                except Exception:
                    pass
                repo.update_idea_status(idea_id, "rejected", reason)
            result = {
                "accepted": False,
                "action": "broker_unavailable",
                "reasons": [reason],
                "ticker": ticker,
                "notional": None,
                "qty": None,
                "order_payload": None,
                "order_response": {"submitted": False, "message": "No Alpaca paper order was placed."},
            }
            self._log_execution_attempt(idea_id, result, dry_run=dry_run)
            return result
        if pre_gate_records:
            decision["gate_results"] = pre_gate_records + list(decision.get("gate_results") or [])
        if not decision["accepted"]:
            self._log_execution_attempt(idea_id, decision, dry_run=dry_run)
            return decision

        eligibility_error = self._paper_order_eligibility_error(decision)
        # Telemetry: record the alpha gate outcome on EVERY accepted decision.
        # In dry-run it is advisory (enforced=False, the trade still simulates);
        # in paper mode it blocks. Recording both lets the waterfall answer
        # "how many dry-run trades would the alpha gate have stopped?".
        # Learning mode makes it advisory for paper orders too: the order is
        # placed at the learning size and the trade is labelled with the lane
        # it belongs to, so results can be compared across the gate.
        learning_on = learning.applies(dry_run)
        alpha_gate_enforced = not dry_run and not learning_on
        if learning_on:
            decision["lane"] = "core" if eligibility_error is None else "learning"
        alpha_payload = decision.get("alpha") or {}
        decision["gate_results"] = list(decision.get("gate_results") or []) + [{
            "stage": "paper_eligibility",
            "gate": "alpha_composite_tier",
            "passed": eligibility_error is None,
            "observed": alpha_payload.get("composite_score"),
            "threshold": 70,
            "comparator": ">=",
            "tier": alpha_payload.get("tier"),
            "detail": "" if eligibility_error is None else eligibility_error["reasons"][0],
            "enforced": alpha_gate_enforced,
        }]
        if eligibility_error:
            decision["paper_eligible"] = False
            decision["paper_eligibility_reason"] = eligibility_error["reasons"][0]
            if alpha_gate_enforced:
                result = {**decision, **eligibility_error}
                result["first_failed_gate"] = result.get("first_failed_gate") or "alpha_composite_tier"
                with connect(self.db_path) as conn:
                    AlphaLabRepository(conn).update_idea_status(
                        idea_id,
                        "rejected",
                        result["paper_eligibility_reason"],
                    )
                self._log_execution_attempt(idea_id, result, dry_run=dry_run)
                return result
        else:
            decision["paper_eligible"] = True

        self._maybe_record_option_routing(idea_id, decision, as_option)
        broker = self._broker(dry_run=dry_run)
        order_payload = decision["order_payload"]
        try:
            response = {"dry_run": True, "message": "No order placed"} if dry_run else broker.place_order(order_payload)
        except (AlpacaAPIError, AlpacaSafetyError, OSError) as exc:
            reason = self._friendly_broker_error(exc)
            with connect(self.db_path) as conn:
                AlphaLabRepository(conn).update_idea_status(idea_id, "rejected", reason)
            result = {**decision, "accepted": False, "action": "broker_unavailable", "reasons": [reason], "order_response": {"submitted": False, "message": "No Alpaca paper order was placed."}}
            self._log_execution_attempt(idea_id, result, dry_run=dry_run)
            return result
        if not dry_run:
            # The decision engine's max-trades-per-day gate counts these
            # entries. Nothing on this path wrote them before, so the cap
            # never bound for orders placed by the service.
            try:
                AuditLog(self.audit_log_path).write("order_submitted", {
                    "idea_id": idea_id,
                    "ticker": order_payload.get("symbol"),
                    "asset_type": decision.get("asset_type"),
                    "order_id": response.get("id"),
                })
            except OSError as exc:
                # The order is already placed. Without this entry the daily
                # cap undercounts, so say so loudly instead of passing quietly.
                try:
                    self.notifications.notify_event(
                        "WATCH",
                        "Audit log write failed",
                        f"A paper order for {order_payload.get('symbol')} was placed but could not be "
                        f"written to the audit log ({str(exc)[:120]}). The daily order cap undercounts "
                        "until the log is writable again.",
                        source="paper-execution",
                        dedup_key="audit-log-write-failed",
                    )
                except Exception:
                    pass
        side = order_payload["side"]
        option = decision.get("option")
        # Option fills are priced per-contract; the stock last-trade endpoint does not
        # cover OCC symbols, so fall back to the selected contract's mid/ask.
        if option:
            submitted_price = self._submitted_price(response) or option.get("mid") or option.get("ask")
        else:
            submitted_price = self._submitted_price(response) or self._latest_price(decision["ticker"])

        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            trade_id = repo.create_trade(
                {
                    "idea_id": idea_id,
                    "ticker": (option or {}).get("contract_symbol") or decision["ticker"],
                    "side": side,
                    "quantity": decision.get("qty"),
                    "notional": decision.get("notional"),
                    "entry_price": submitted_price,
                    "status": "dry_run" if dry_run else "paper_open",
                    "dry_run": dry_run,
                    "asset_type": "option" if option else decision.get("asset_type", "equity"),
                    "decision_log_id": decision.get("decision_log_id"),
                    "contracts": decision.get("qty") if option else None,
                    "option": option,
                    "alpha": decision.get("alpha"),
                    "options_flow": decision.get("options_flow"),
                    "institutional": decision.get("institutional"),
                }
            )
            repo.create_order(
                {
                    "trade_id": trade_id,
                    "alpaca_order_id": response.get("id"),
                    "ticker": (option or {}).get("contract_symbol") or decision["ticker"],
                    "side": side,
                    "payload": order_payload,
                    "response": response,
                    "status": "dry_run" if dry_run else "submitted",
                    "dry_run": dry_run,
                }
            )
            # The idea's outcome record measures the UNDERLYING from this
            # reference price. An option fill is a premium, not a share price;
            # writing it here would turn the idea's later move into nonsense
            # (a $4 premium against a $180 share price), so option orders
            # leave the record alone.
            if submitted_price and not dry_run and not option:
                idea = repo.get_idea(idea_id)
                repo.upsert_signal_evaluation(
                    idea_id,
                    self._initial_signal_evaluation(idea, float(submitted_price)),
                )
            repo.update_idea_status(idea_id, "tested" if dry_run else "traded")
        result = {**decision, "order_response": response}
        result["trade_id"] = trade_id
        self._log_execution_attempt(idea_id, result, dry_run=dry_run, submitted_price=submitted_price)
        if not dry_run and not as_option and learning_on:
            self._maybe_place_paired_option(idea_id, result)
        return result

    def _maybe_place_paired_option(self, idea_id: int, equity_result: dict[str, Any]) -> None:
        """Learning mode: also express a traded equity idea with one option contract.

        The same idea then has two measured results, shares and an option, so
        the two ways of acting on a signal can be compared like for like. The
        option leg goes through place_trade with as_option=True, so it meets
        the decision engine's checks (budget, open-position cap, trades per
        day, option-duplicate rule) and leaves its own audit row. Whatever
        happens to the option leg, the equity trade stands.
        """
        if not (learning.feature_enabled("options") and learning.paper_armed()):
            return
        if str(equity_result.get("asset_type") or "equity") != "equity":
            return
        if equity_result.get("bias") not in {"bullish", "bearish"}:
            return
        # Every audit row this leg writes is tagged, so the per-idea
        # diagnostics ("which gate stopped this idea?") keep reading the
        # equity attempt and never mistake a refused option leg for the
        # idea's own outcome.
        token = _ATTEMPT_LEG.set(PAIRED_OPTION_LEG)
        try:
            try:
                paired = self.place_trade(idea_id, dry_run=False, as_option=True)
            except Exception as exc:  # the equity trade must stand regardless
                paired = {
                    "accepted": False,
                    "action": "error",
                    "reasons": [f"paired option leg failed: {str(exc)[:200]}"],
                    "ticker": equity_result.get("ticker"),
                    "order_payload": None,
                    # The failure may have come after the order went out, so
                    # this row must not claim that nothing was placed.
                    "order_response": {"submitted": None,
                                       "message": "Outcome unknown: check the paper account for an option order."},
                }
                try:  # one audit row per attempt, even when the attempt blew up
                    self._log_execution_attempt(idea_id, paired, dry_run=False)
                except Exception:
                    pass
        finally:
            _ATTEMPT_LEG.reset(token)
        traded = bool(paired.get("accepted")) and paired.get("trade_id") is not None
        equity_result["paired_option"] = {
            "accepted": traded,
            "action": paired.get("action"),
            "reasons": paired.get("reasons") or [],
            "trade_id": paired.get("trade_id"),
            "contract_symbol": (paired.get("option") or {}).get("contract_symbol"),
            "style": (paired.get("option") or {}).get("style"),
        }
        if not traded:
            # A refused option leg marks the idea rejected on its way out.
            # The idea did trade (the equity leg), so put that status back.
            try:
                with connect(self.db_path) as conn:
                    AlphaLabRepository(conn).update_idea_status(idea_id, "traded")
            except Exception:
                pass

    def _poll_fill(self, broker, order_id: str, attempts: int = 20, delay: float = 1.5) -> dict[str, Any]:
        """Poll an order until it reaches a terminal state or attempts run out."""
        import time

        order: dict[str, Any] = {}
        for _ in range(max(1, attempts)):
            order = broker.get_order(order_id)
            if str(order.get("status")) in {"filled", "canceled", "rejected", "expired", "done_for_day"}:
                return order
            time.sleep(delay)
        return order

    def refresh_option_entry_fill(self, trade_id: int) -> dict[str, Any]:
        """Poll the entry order and write the realized fill price onto the trade."""
        broker = self._broker(dry_run=False)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            trade = repo.get_trade(trade_id)
            order_id = repo.entry_order_id_for_trade(trade_id)
        if not order_id:
            return trade
        order = self._poll_fill(broker, order_id)
        fill = self._submitted_price(order)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            status = "paper_open" if str(order.get("status")) == "filled" else trade.get("status", "paper_open")
            repo.record_fill(trade_id, fill, status)
            return {"trade": repo.get_trade(trade_id), "order": order, "filled_avg_price": fill}

    def close_option_trade(self, trade_id: int) -> dict[str, Any]:
        """Close an open paper option position and settle realized P/L back onto the trade.

        Long option P/L = (exit_fill - entry_fill) * contracts * 100 (the contract
        multiplier). This populates exit_price / realized_pl / closed_at so the
        training_rows view links entry features to the realized outcome.
        """
        broker = self._broker(dry_run=False)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            trade = repo.get_trade(trade_id)
        symbol = trade.get("contract_symbol") or trade.get("ticker")
        contracts = int(trade.get("contracts") or trade.get("quantity") or 1)
        entry = float(trade.get("entry_price") or 0)
        close_order = broker.close_position(symbol)
        order_id = close_order.get("id")
        if order_id:
            close_order = self._poll_fill(broker, order_id)
        exit_price = self._submitted_price(close_order)
        realized = round(((exit_price or entry) - entry) * contracts * 100, 4)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            settled = repo.close_trade(trade_id, exit_price, realized, "closed")
            positions = []
            try:
                positions = broker.get_positions()
                repo.sync_positions(positions)
            except Exception:
                pass
        return {
            "trade": settled,
            "close_order": close_order,
            "exit_price": exit_price,
            "realized_pl": realized,
            "contracts": contracts,
        }

    def list_pending_approvals(self, limit: int = 100) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_pending_approvals(limit)

    def approve_idea_for_execution(self, idea_id: int, note: str = "") -> dict[str, Any]:
        return self._decide_approval(idea_id, "approved", note)

    def reject_idea_for_execution(self, idea_id: int, note: str = "rejected by reviewer") -> dict[str, Any]:
        return self._decide_approval(idea_id, "rejected", note)

    def expire_idea(self, idea_id: int, note: str = "expired before review") -> dict[str, Any]:
        return self._decide_approval(idea_id, "expired", note)

    def _decide_approval(self, idea_id: int, decision: str, note: str) -> dict[str, Any]:
        """Apply an approval decision AND its audit row in ONE transaction.

        The audit INSERT is staged first (no commit), then set_approval_status
        performs its writes and issues the single commit that flushes BOTH. If
        either step raises, the connect() context manager rolls the whole
        transaction back, so we can never end up with a committed approval whose
        audit row was lost — and an audit failure is surfaced, not swallowed.
        """
        with connect(self.db_path) as conn:
            self._record_approval_decision(conn, idea_id, decision, note)
            return self._with_business_brief(
                AlphaLabRepository(conn).set_approval_status(idea_id, decision, note)
            )

    def _record_approval_decision(self, conn, idea_id: int, decision: str, note: str = "") -> None:
        """Stage the approval audit INSERT (no commit) within the caller's
        transaction.

        Stamps whether live execution was enabled at decision time so the record
        proves under which posture (paper vs. live) sign-off occurred. NOTE:
        ``live_mode`` is audit metadata only — it does not gate execution (live
        trading is blocked at the broker layer). This does NOT commit and does NOT
        swallow errors: the caller's single commit flushes it atomically with the
        approval, and any failure propagates so it is never lost silently.
        """
        conn.execute(
            """
            INSERT INTO approval_decisions (idea_id, decision, decided_by, note, live_mode)
            VALUES (?, ?, 'human', ?, ?)
            """,
            (idea_id, decision, str(note or "")[:500], 1 if live_execution_enabled() else 0),
        )

    def get_trade_explanation(self, idea_id: int) -> dict[str, Any]:
        with connect(self.db_path) as conn:
            explanation = AlphaLabRepository(conn).get_trade_explanation(idea_id)
        if explanation is None:
            raise KeyError(f"trade explanation not found for idea {idea_id}")
        return explanation

    def regenerate_trade_explanation(self, idea_id: int) -> dict[str, Any]:
        """Rebuild and persist an idea's analyst explanation against a fresh price.

        Used to backfill numeric entry/stop/take-profit levels onto ideas whose
        stored explanation predates live-price grounding, without recreating the
        idea. Inserts a new explanation row, which supersedes the prior one.
        """
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            idea = repo.get_idea(idea_id)
            if idea is None:
                raise KeyError(f"idea {idea_id} not found")
            validation_price = self._validation_price(idea["ticker"])
            analyst_context = {**latest_briefing_context(conn), "reference_price": validation_price}
            explanation = build_trade_explanation({**idea, "id": idea_id}, analyst_context)
            return repo.create_trade_explanation(idea_id, explanation, {"regenerated": True})

    def sync_alpaca(self, dry_run: bool = True) -> dict[str, Any]:
        broker = self._broker(dry_run=dry_run)
        account = broker.get_account()
        positions = broker.get_positions()
        with connect(self.db_path) as conn:
            AlphaLabRepository(conn).sync_positions(positions)
        return {"account": account, "positions": positions, "dry_run": dry_run}

    def alpaca_health(self) -> dict[str, Any]:
        try:
            credentials = load_credentials_from_env()
            assert_paper = credentials.base_url == "https://paper-api.alpaca.markets"
            account = AlpacaClient(credentials).get_account()
            return {
                "ok": True,
                "paper_endpoint": assert_paper,
                "account_status": account.get("status"),
                "trading_blocked": account.get("trading_blocked"),
                "account_blocked": account.get("account_blocked"),
                "equity_present": "equity" in account,
                "issue": "",
                "recommendation": "Alpaca paper API is reachable from this network.",
            }
        except AlpacaSafetyError as exc:
            return {
                "ok": False,
                "paper_endpoint": False,
                "issue": str(exc),
                "recommendation": "Check ALPACA_API_KEY, ALPACA_SECRET_KEY, and ALPACA_PAPER_BASE_URL in .env.",
            }
        except (AlpacaAPIError, OSError) as exc:
            raw = str(exc)
            is_html_block = "<!DOCTYPE html>" in raw or "<html" in raw.lower()
            is_403 = " 403 " in raw or "failed: 403" in raw
            is_tls_intercept = "CERTIFICATE_VERIFY_FAILED" in raw or "self signed certificate" in raw.lower()
            if is_html_block and is_403:
                recommendation = "Network/proxy is returning an HTML block page. Use another network, hotspot/VPN, or allowlist paper-api.alpaca.markets."
            elif is_tls_intercept:
                recommendation = "TLS is being intercepted by this network. Use another network/hotspot/VPN or allowlist paper-api.alpaca.markets before sending paper orders."
            elif is_403:
                recommendation = "Alpaca returned 403. Regenerate paper API keys and confirm they are Trading API paper keys."
            else:
                recommendation = "Check network/DNS/TLS access to https://paper-api.alpaca.markets."
            return {
                "ok": False,
                "paper_endpoint": True,
                "issue": raw.splitlines()[0][:240],
                "looks_like_html_block": is_html_block,
                "recommendation": recommendation,
            }

    def dashboard(self) -> dict[str, Any]:
        account_error = ""
        positions = []
        try:
            broker = self._broker(dry_run=True)
            account = broker.get_account()
            try:
                positions = broker.get_positions()
            except (AlpacaAPIError, AlpacaSafetyError, OSError) as exc:
                account_error = str(exc).splitlines()[0][:220]
        except (AlpacaAPIError, AlpacaSafetyError, OSError) as exc:
            account_error = str(exc).splitlines()[0][:220]
            account = SimulatedPaperBroker().get_account()
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            ideas = repo.list_ideas(12)
            trades = repo.list_trades(12)
            stats = repo.strategy_stats()
            counts = repo.dashboard_counts()
            pending_approvals = repo.list_pending_approvals(12)
            catalyst_intelligence = repo.catalyst_intelligence_dashboard(12)
        return {
            "paper_account": account,
            "positions": positions,
            "recent_ideas": ideas,
            "recent_trades": trades,
            "strategy_stats": stats,
            "counts": counts,
            "pending_approvals": pending_approvals,
            "catalyst_intelligence": catalyst_intelligence,
            "mode": "dry-run default",
            "account_error": account_error,
        }

    def list_trades(self) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_trades()

    def strategy_stats(self) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).strategy_stats()

    def strategy_diagnostics(self) -> dict[str, Any]:
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            repo.ensure_trade_strategy_links()
            return repo.strategy_diagnostics()

    def list_execution_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_execution_audit(limit)

    def idea_performance(self, limit: int = 100) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            rows = AlphaLabRepository(conn).list_idea_performance(limit)
        return [self._with_performance_marks(row) for row in rows]

    def strategy_scoreboard(self) -> dict[str, list[dict[str, Any]]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).strategy_scoreboard()

    def performance_report(self, recent_limit: int = 12) -> dict[str, Any]:
        """Alpha Report Card: signal-quality grades, source/regime leaderboards,
        recent graded signals, and the composite AlphaLabs IQ. Built from the same
        marked performance rows that back the idea-performance feed."""
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            rows = repo.list_idea_performance(1000)
            context = self._alpha_iq_context(repo)
        marked = [self._with_performance_marks(row) for row in rows]
        return build_performance_report(marked, recent_limit=recent_limit, context=context)

    def portfolio_report(self) -> dict[str, Any]:
        """Live paper-account portfolio for the dashboard: holdings with P&L,
        the exit plan each position is actually governed by (the same risk-config
        stop/target percentages manage_exits enforces — default profile for
        equities, crypto profile for crypto; options follow their own lifecycle
        unless learning mode is managing them),
        and an honest ACCOUNT grade. Deliberately separate from the report card,
        which grades every scanner signal whether or not it was ever traded."""
        generated_at = datetime.now(timezone.utc).isoformat()
        try:
            broker = self._broker(dry_run=True)
            account = broker.get_account()
            raw_positions = broker.get_positions()
        except Exception as exc:
            return {"status": "unavailable", "detail": str(exc)[:200],
                    "positions": [], "generated_at": generated_at}
        equity_config = load_config(self.risk_config_path)
        try:
            crypto_config = load_config(self.risk_config_path, profile="crypto")
        except Exception:
            crypto_config = equity_config
        learn_exits = learning.settings(self.risk_config_path) if learning.exits_active() else None

        with connect(self.db_path) as conn:
            open_trades = [dict(r) for r in conn.execute(
                "SELECT ticker, contract_symbol, quantity, entry_price, opened_at,"
                " alpha_composite, alpha_tier, asset_type"
                " FROM trades WHERE status = 'paper_open'").fetchall()]
            closed = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(realized_pl), 0), COALESCE(SUM(realized_pl > 0), 0)"
                " FROM trades WHERE status = 'closed' AND realized_pl IS NOT NULL").fetchone()
        trade_context = {}
        for trade in open_trades:
            key = str(trade.get("contract_symbol") or trade.get("ticker") or "").replace("/", "")
            trade_context.setdefault(key, trade)

        positions = []
        total_unrealized = 0.0
        for p in raw_positions:
            symbol = str(p.get("symbol") or "")
            entry = float(p.get("avg_entry_price") or 0)
            side = str(p.get("side") or "long")
            unrealized = float(p.get("unrealized_pl") or 0)
            total_unrealized += unrealized
            asset_class = str(p.get("asset_class") or "")
            is_option = "option" in asset_class.lower() or bool(_OCC_SUFFIX_RE_SERVICE.search(symbol))
            is_crypto = "/" in symbol or (
                symbol.endswith("USD") and symbol[:-3].isalpha() and len(symbol) <= 8)
            cfg = crypto_config if is_crypto else equity_config
            if is_option and learn_exits:
                # Learning mode (or its wind-down) manages option positions too.
                option_rules = learn_exits["options"]
                exit_plan = {"type": "stop_target",
                             "stop_price": round(entry * (1 - option_rules["stop_loss_pct"]), 4),
                             "target_price": round(entry * (1 + option_rules["take_profit_pct"]), 4),
                             "stop_pct": round(option_rules["stop_loss_pct"] * 100, 2),
                             "target_pct": round(option_rules["take_profit_pct"] * 100, 2),
                             "note": (f"learning mode: also closed after {option_rules['max_holding_days']:g} days, "
                                      f"or with {option_rules['close_at_dte']:g} or fewer trading days to expiry")}
            elif is_option:
                exit_plan = {"type": "options_lifecycle",
                             "note": "options follow their own lifecycle path (no stop/target pass)"}
            elif side == "short":
                exit_plan = {"type": "stop_target",
                             "stop_price": round(entry * (1 + cfg.stop_loss_pct), 4),
                             "target_price": round(entry * (1 - cfg.take_profit_pct), 4),
                             "stop_pct": round(cfg.stop_loss_pct * 100, 2),
                             "target_pct": round(cfg.take_profit_pct * 100, 2)}
            else:
                exit_plan = {"type": "stop_target",
                             "stop_price": round(entry * (1 - cfg.stop_loss_pct), 4),
                             "target_price": round(entry * (1 + cfg.take_profit_pct), 4),
                             "stop_pct": round(cfg.stop_loss_pct * 100, 2),
                             "target_pct": round(cfg.take_profit_pct * 100, 2)}
            context = trade_context.get(symbol.replace("/", ""), {})
            positions.append({
                "symbol": symbol,
                "asset_class": asset_class or ("crypto" if is_crypto else "us_equity"),
                "side": side,
                "qty": float(p.get("qty") or 0),
                "avg_entry_price": entry,
                "current_price": float(p.get("current_price") or 0),
                "market_value": float(p.get("market_value") or 0),
                "unrealized_pl": unrealized,
                "unrealized_plpc": float(p.get("unrealized_plpc") or 0) * 100,
                "exit_plan": exit_plan,
                "opened_at": context.get("opened_at"),
                "alpha_composite": context.get("alpha_composite"),
                "alpha_tier": context.get("alpha_tier"),
            })
        positions.sort(key=lambda row: abs(row["market_value"]), reverse=True)

        closed_count, realized_pl, realized_wins = int(closed[0]), float(closed[1]), int(closed[2])
        equity = float(account.get("equity") or 0)
        total_pl = realized_pl + total_unrealized
        baseline = equity - total_pl
        pl_pct = round(total_pl / baseline * 100, 2) if baseline > 0 else None
        # Account grade: total P&L (realized + unrealized) as % of starting
        # capital. Coarse on purpose — the number next to it is the real story.
        if pl_pct is None:
            letter = None
        elif pl_pct >= 5:
            letter = "A"
        elif pl_pct >= 2:
            letter = "B"
        elif pl_pct >= 0:
            letter = "C"
        elif pl_pct >= -3:
            letter = "D"
        else:
            letter = "F"
        return {
            "status": "ok",
            "generated_at": generated_at,
            "account": {"equity": equity,
                        "cash": float(account.get("cash") or 0),
                        "positions_count": len(positions)},
            "grade": {"letter": letter, "pl_pct": pl_pct,
                      "basis": "total P&L (realized + unrealized) as % of starting capital"},
            "unrealized_pl": round(total_unrealized, 2),
            "realized": {"closed_trades": closed_count,
                         "realized_pl": round(realized_pl, 2),
                         "win_rate": round(realized_wins / closed_count * 100, 1) if closed_count else None},
            "exit_management_mode": os.getenv("ALPHALAB_EXIT_MANAGEMENT", "off").strip().lower(),
            "positions": positions,
        }

    def list_signal_evaluations(self, limit: int = 100) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_signal_evaluations(limit)

    def list_scanner_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).list_scanner_runs(limit)

    def catalyst_intelligence_dashboard(self, limit: int = 25) -> dict[str, Any]:
        with connect(self.db_path) as conn:
            return {
                "status": "ok",
                "source": "catalyst_intelligence",
                "dashboard": AlphaLabRepository(conn).catalyst_intelligence_dashboard(limit),
            }

    def evaluate_pending_signals(self, limit: int = 100) -> dict[str, Any]:
        """Evaluate stored signals against current live quotes without placing orders."""
        with connect(self.db_path) as conn:
            ideas = AlphaLabRepository(conn).list_ideas(limit)
        results = []
        for idea in ideas:
            try:
                results.append(self.evaluate_signal_quality(int(idea["id"])))
            except Exception as exc:
                results.append({"idea_id": idea.get("id"), "status": "error", "error": str(exc)})
        status_counts: dict[str, int] = {}
        for result in results:
            status = str(result.get("status") or "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1
        return {"evaluated": len(results), "status_counts": status_counts, "results": results}

    def evaluate_signal_quality(self, idea_id: int) -> dict[str, Any]:
        """Score whether a signal was early/useful, independent of trade P/L."""
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            idea = repo.get_idea(idea_id)
            try:
                existing = repo.get_signal_evaluation(idea_id)
            except KeyError:
                existing = {}
            alert_price = existing.get("alert_price") or self._validation_price(idea["ticker"])
            current_price = self._validation_price(idea["ticker"])
            base = self._initial_signal_evaluation(idea, alert_price)
            if not alert_price or not current_price:
                return repo.upsert_signal_evaluation(
                    idea_id,
                    {
                        **base,
                        "status": "price_unavailable",
                        "payload": {
                            "benchmark_status": "unavailable",
                            "reason": "No live quote was available from configured providers.",
                        },
                    },
                )
            move_after_pct = round(((float(current_price) - float(alert_price)) / float(alert_price)) * 100.0, 4)
            score = self._early_detection_score(idea, move_after_pct)
            return repo.upsert_signal_evaluation(
                idea_id,
                {
                    **base,
                    "alert_price": float(alert_price),
                    "price_after": float(current_price),
                    "move_after_pct": move_after_pct,
                    "benchmark_move_pct": None,
                    "early_detection_score": score,
                    "final_grade": self._grade_for_detection_score(score),
                    "status": "evaluated",
                    "evaluated_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                    "payload": {
                        "benchmark_status": "unavailable",
                        "scoring_basis": "directional move after alert; benchmark not configured",
                    },
                },
            )

    def create_journal(self, payload: dict[str, Any]) -> dict[str, Any]:
        with connect(self.db_path) as conn:
            return AlphaLabRepository(conn).create_journal(payload)

    def _record_scanner_run(self, source: str, run_type: str, summary: dict[str, Any]) -> None:
        try:
            with connect(self.db_path) as conn:
                AlphaLabRepository(conn).log_scanner_run(source, run_type, summary)
        except Exception:
            return

    def _crypto_scanner_summary(self, **kwargs: Any) -> dict[str, Any]:
        # Delegate (Phase 2 PR8): keeps the Codex-active poll bodies untouched.
        return crypto_scanner_summary(**kwargs)
    def _crypto_signal_log(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        return crypto_signal_log(symbol, **kwargs)
    def _open_crypto_position_symbols(self) -> set[str]:
        try:
            positions = self._broker(dry_run=True).get_positions()
        except Exception:
            return set()
        symbols = set()
        for position in positions:
            raw = str(position.get("symbol") or "")
            canonical = normalize_crypto_symbol(raw)
            if canonical in CRYPTO_ALLOWLIST:
                symbols.add(canonical)
        return symbols

    def _crypto_symbols_in_cooldown(self) -> set[str]:
        with connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT ticker FROM alpha_ideas
                WHERE lower(COALESCE(asset_type, '')) = 'crypto'
                  AND datetime(created_at) >= datetime('now', ?)
                """,
                (f"-{self._CRYPTO_SCAN_COOLDOWN_MINUTES} minutes",),
            ).fetchall()
        return {
            canonical
            for row in rows
            if (canonical := normalize_crypto_symbol(str(row["ticker"]))) in CRYPTO_ALLOWLIST
        }

    def _crypto_ideas_created_today(self) -> int:
        with connect(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c FROM alpha_ideas
                WHERE lower(COALESCE(asset_type, '')) = 'crypto'
                  AND date(created_at) = date('now')
                """
            ).fetchone()
        return int(row["c"] or 0)

    def _alpha_iq_context(self, repo: AlphaLabRepository) -> dict[str, Any]:
        futures = {"available": False, "regime": "unknown", "latest_at": ""}
        options = {"available": False, "samples": 0, "latest_at": ""}
        try:
            snapshots = repo.list_futures_snapshots(1)
            if snapshots:
                latest = snapshots[0]
                futures = {
                    "available": bool(latest.get("regime")),
                    "regime": latest.get("regime") or "unknown",
                    "latest_at": latest.get("created_at") or latest.get("generated_at") or "",
                }
        except Exception:
            pass
        try:
            option_runs = [run for run in repo.list_scanner_runs(100) if run.get("source") == "options_flow"]
            samples = sum(int((run.get("payload") or {}).get("responses_received") or 0) for run in option_runs)
            options = {
                "available": samples > 0,
                "samples": samples,
                "latest_at": option_runs[0].get("created_at", "") if option_runs else "",
            }
        except Exception:
            pass
        return {"futures": futures, "options": options}

    def _scanner_summary(self, **kwargs: Any) -> dict[str, Any]:
        return scanner_summary(**kwargs)
    def _options_preview_watchlist(self, watchlist: list[str] | None = None) -> list[str]:
        raw = watchlist
        if raw is None:
            env_value = os.getenv("POLYGON_OPTIONS_WATCHLIST", "").strip()
            raw = env_value.split(",") if env_value else ["SPY", "QQQ", "NVDA"]
        symbols = []
        for item in raw:
            symbol = str(item).strip().upper()
            if symbol and symbol not in symbols:
                symbols.append(symbol)
        return symbols[: max(1, min(len(symbols), int(os.getenv("POLYGON_OPTIONS_PREVIEW_LIMIT", "3") or 3)))]

    def _catalyst_source_accounting(self, payload: dict[str, Any]) -> dict[str, Any]:
        return catalyst_source_accounting(payload)
    def _with_business_brief(self, idea: dict[str, Any]) -> dict[str, Any]:
        if idea.get("ticker"):
            return {**idea, "business_brief": get_business_brief(str(idea["ticker"]))}
        return idea

    def _recent_catalyst_theses(self) -> set[str]:
        with connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT thesis FROM alpha_ideas
                WHERE source = 'catalyst_radar'
                ORDER BY datetime(created_at) DESC
                LIMIT 250
                """
            ).fetchall()
        return {str(row["thesis"]) for row in rows}

    def _recent_daily_brief_theses(self) -> set[str]:
        with connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT thesis FROM alpha_ideas
                WHERE source = 'daily_market_brief'
                ORDER BY datetime(created_at) DESC
                LIMIT 250
                """
            ).fetchall()
        return {str(row["thesis"]) for row in rows}

    def _recent_crypto_theses(self) -> set[str]:
        with connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT thesis FROM alpha_ideas
                WHERE source = 'after_hours_btc'
                ORDER BY datetime(created_at) DESC
                LIMIT 250
                """
            ).fetchall()
        return {str(row["thesis"]) for row in rows}

    def _friendly_broker_error(self, exc: Exception) -> str:
        raw = str(exc)
        if "paper-api.alpaca.markets" in raw and "blocked" in raw.lower():
            return "Alpaca paper endpoint is blocked by the current network policy; no paper order was placed."
        if "HTTP Error 403" in raw:
            return "Alpaca paper API returned 403 Forbidden; no paper order was placed."
        return raw.splitlines()[0][:220]

    def _broker(self, dry_run: bool):
        try:
            return AlpacaClient(load_credentials_from_env())
        except AlpacaSafetyError:
            if dry_run:
                return SimulatedPaperBroker()
            raise

    @staticmethod
    def _options_automation_mode() -> str:
        """ALPHALAB_OPTIONS_AUTOMATION: off | shadow | on (default off).

        'on' deliberately behaves as shadow until the arming PR lands — per
        docs/OPTIONS_AUTOMATION_PLAN.md, arming requires >=5 shadow sessions
        of evidence plus a further explicit human approval. Automation can
        therefore not be enabled by an env edit alone today.
        """
        value = os.getenv("ALPHALAB_OPTIONS_AUTOMATION", "off").strip().lower()
        return value if value in {"off", "shadow", "on"} else "off"

    def _maybe_record_option_routing(self, idea_id: int, decision: dict[str, Any], as_option: bool) -> None:
        """Shadow-mode option routing (PR-B): advisory telemetry, zero orders.

        For accepted EQUITY decisions while the flag is shadow (or 'on', see
        above), evaluate the v1 routing rule — tier == high_conviction — and
        record what WOULD have happened (selected contract or why not) as an
        enforced=False record in the gate trace. Never alters the order path;
        any failure here must never break the trade flow.
        """
        try:
            if as_option or self._options_automation_mode() == "off":
                return
            if str(decision.get("asset_type") or "equity") != "equity":
                return
            alpha = decision.get("alpha") or {}
            tier = str(alpha.get("tier") or "")
            record: dict[str, Any] = {
                "stage": "option_routing", "gate": "option_routing", "passed": False,
                "enforced": False, "observed": tier, "threshold": "high_conviction",
                "comparator": "==", "detail": "",
            }
            if tier != "high_conviction":
                record["detail"] = f"shadow: tier {tier or 'unknown'} below high_conviction; no option routing"
            else:
                with connect(self.db_path) as conn:
                    idea = AlphaLabRepository(conn).get_idea(idea_id)
                try:
                    selection = self._select_option_contract(idea)
                    record["passed"] = True
                    record["detail"] = (
                        f"shadow: would route to {selection.get('contract_symbol')} "
                        f"(dte {selection.get('dte')}, est cost ${selection.get('estimated_cost_usd')})"
                    )
                    record["contract"] = {
                        key: selection.get(key)
                        for key in ("contract_symbol", "dte", "estimated_cost_usd", "spread_pct")
                    }
                except Exception as exc:
                    record["detail"] = f"shadow: selection failed: {str(exc)[:120]}"
            decision.setdefault("gate_results", []).append(record)
        except Exception:
            # Telemetry-only path: swallow everything rather than block a trade.
            pass

    @staticmethod
    def _exit_management_mode() -> str:
        """ALPHALAB_EXIT_MANAGEMENT: off | shadow | on (default off).

        shadow: evaluate stop/target exits on open paper positions and record
        what WOULD close (scanner_runs accounting) — zero orders.
        on: actually close breached positions via Alpaca paper (still requires
        the scheduler paper-arm switches; exits never run in a disarmed setup).

        Learning mode implies on, and so does its wind-down setting: a book
        that never closes fills its slots, blocks re-entry on every held name
        and produces no results to learn from.
        """
        if learning.exits_active():
            return "on"
        value = os.getenv("ALPHALAB_EXIT_MANAGEMENT", "off").strip().lower()
        return value if value in {"off", "shadow", "on"} else "off"

    def manage_exits(self) -> dict[str, Any]:
        """Stop-loss / take-profit exit pass over open paper positions (B6).

        Uses ONLY the existing risk-config percentages (default profile for
        equities, crypto profile for crypto pairs) — no new thresholds. Option
        positions are skipped (they have their own lifecycle path). Equity
        exits only run while the market is open; crypto exits run any time.
        Every pass records scanner_runs accounting; real closes also settle
        the matching trade row and raise a WATCH alert.

        Short positions are judged on the short's own gain or loss (a short
        gains when price falls).

        While learning mode is on or winding down, two things are added, both
        from the config's learning block: a time limit (a position held longer
        than max_holding_days is closed, so every trade ends with a result),
        and exits for option positions (premium stop and target, the time
        limit, and a close a few trading days before expiry so no contract is
        exercised or left to expire). Option exits do not depend on whether
        new option trades are switched on: a contract that is open is managed.

        A live pass first brings the trade rows back in line with the broker
        (see _reconcile_open_trades), so a row no position stands behind can
        neither lend its age to a new position nor be settled at its price.
        """
        mode = self._exit_management_mode()
        if mode == "off":
            return {"status": "disabled", "mode": mode}
        equity_config = load_config(self.risk_config_path)
        crypto_config = load_config(self.risk_config_path, profile="crypto")
        armed = learning.paper_armed()
        live = mode == "on" and armed
        equity_open = self._equity_market_open()
        learn = learning.settings(self.risk_config_path) if learning.exits_active() else None
        today = datetime.now(timezone.utc).date()

        try:
            # A live pass reads the real paper account or nothing: the stand-in
            # broker used when credentials are missing reports an empty book,
            # and reconciling against that would retire every open trade row.
            positions = self._broker(dry_run=not live).get_positions()
        except Exception as exc:
            return {"status": "unavailable", "error": str(exc)[:160], "mode": mode}

        open_rows = self._open_paper_trades_by_symbol()
        held = {self._symbol_key(position.get("symbol")) for position in positions}
        closed: list[dict[str, Any]] = []
        waiting: set[str] = set()
        settled: set[str] = set()
        retired = 0
        if live:
            waiting, settled, retired = self._reconcile_open_trades(open_rows, held, closed)

        evaluated, decisions = 0, []
        skipped: dict[str, int] = {}

        def skip(reason: str) -> None:
            skipped[reason] = skipped.get(reason, 0) + 1

        for position in positions:
            symbol = str(position.get("symbol") or "").upper()
            key = self._symbol_key(symbol)
            is_option = bool(_OCC_SUFFIX_RE_SERVICE.search(symbol))
            if is_option and learn is None:
                skip("option position (own lifecycle)")
                continue
            if key in waiting:
                skip("earlier closing order still working")
                continue
            if key in settled:
                # The earlier closing order filled after the position list
                # was read, so the list still shows a position that is gone.
                skip("closed by an earlier order")
                continue
            entry = float(position.get("avg_entry_price") or 0)
            qty = float(position.get("qty") or 0)
            current = float(position.get("current_price") or 0)
            if current <= 0 and qty:
                # market_value carries the sign of qty, so the quotient is a
                # positive price for shorts too; options are quoted per share.
                current = float(position.get("market_value") or 0) / qty / (100 if is_option else 1)
            if entry <= 0 or current <= 0 or qty == 0:
                skip("missing entry/price data")
                continue
            is_crypto = "/" in symbol or symbol.endswith("USD") and symbol[:-3].isalpha() and len(symbol) <= 8
            config = crypto_config if is_crypto else equity_config
            if not is_crypto and not equity_open:
                skip("equity exits wait for market open")
                continue
            evaluated += 1
            change = (current - entry) / entry
            if qty < 0:
                change = -change
            if is_option:
                stop_pct = learn["options"]["stop_loss_pct"]
                target_pct = learn["options"]["take_profit_pct"]
                hold_limit = learn["options"]["max_holding_days"]
            else:
                stop_pct, target_pct = config.stop_loss_pct, config.take_profit_pct
                hold_limit = None
                if learn:
                    hold_limit = learn["crypto_max_holding_days"] if is_crypto else learn["max_holding_days"]
            # The newest open row on a symbol is the one this position belongs
            # to (only one position per symbol can be open at a time).
            rows = open_rows.get(key) or []
            trade = rows[0] if rows else None
            age = self._days_since(trade.get("opened_at")) if trade else None
            expiry = learning.option_expiry(symbol) if is_option else None
            if change <= -stop_pct:
                verdict = "stop_loss"
            elif change >= target_pct:
                verdict = "take_profit"
            elif expiry is not None and learning.trading_days_until(expiry, today) <= learn["options"]["close_at_dte"]:
                verdict = "expiry_close"
            elif hold_limit and age is not None and age >= float(hold_limit):
                verdict = "time_limit"
            else:
                continue
            record = {"symbol": symbol, "verdict": verdict, "entry": round(entry, 4),
                      "current": round(current, 4), "change_pct": round(change * 100, 2),
                      "stop_pct": stop_pct * 100, "target_pct": target_pct * 100,
                      "mode": "live" if live else "shadow"}
            if age is not None:
                record["held_days"] = round(age, 2)
            decisions.append(record)
            if live:
                closed.append(self._execute_exit(symbol, current, record, trade=trade, position_qty=qty))

        failed = [item for item in closed if item.get("error")]
        pending = [item for item in closed if item.get("pending")]
        done = len(closed) - len(failed) - len(pending)
        note = f"mode={mode} armed={armed}; {len(decisions)} breach(es)"
        if failed:
            note += f"; {len(failed)} close(s) FAILED"
        if pending:
            note += f"; {len(pending)} close(s) not yet filled"
        if retired:
            note += f"; {retired} trade row(s) marked unreconciled"
        summary = self._scanner_summary(
            candidates_found=evaluated,
            ideas_persisted=done,
            rejected=len(failed),
            skipped=sum(skipped.values()),
            reasons=skipped,
            dry_run=not live,
            note=note,
        )
        summary["exit_decisions"] = decisions
        summary["exit_results"] = closed
        self._record_scanner_run("exit_manager", mode, summary)
        return {"status": "ok", "mode": mode, "live": live, "evaluated": evaluated,
                "decisions": decisions, "closed": closed, "unreconciled": retired}

    @staticmethod
    def _symbol_key(symbol: Any) -> str:
        """Broker positions say BTCUSD where trade rows say BTC/USD; compare without the slash."""
        return str(symbol or "").upper().replace("/", "").replace("-", "")

    @staticmethod
    def _days_since(stamp: Any) -> float | None:
        """Days since a stored timestamp (SQLite CURRENT_TIMESTAMP is UTC)."""
        try:
            opened = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return None
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - opened).total_seconds() / 86400.0)

    def _open_paper_trades_by_symbol(self) -> dict[str, list[dict[str, Any]]]:
        """Open paper trade rows grouped by symbol, newest first within each."""
        with connect(self.db_path) as conn:
            rows = AlphaLabRepository(conn).list_open_paper_trades()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(self._symbol_key(row.get("ticker")), []).append(row)
        return grouped

    def _reconcile_open_trades(
        self,
        open_rows: dict[str, list[dict[str, Any]]],
        held: set[str],
        closed: list[dict[str, Any]],
    ) -> tuple[set[str], set[str], int]:
        """Bring the trade rows back in line with the broker before exits are judged.

        First, every closing order from an earlier pass that was not yet known
        to have filled is looked up:

        * filled: its trade row is settled at the real fill;
        * still working: the symbol is left alone this pass, so the position
          is not closed twice (an alert is raised once it has been working for
          over an hour);
        * ended without filling (cancelled, expired, refused): any part that
          did fill is kept for the final settlement, and the position is
          judged again as normal.

        Then the open rows themselves:

        * a row that is not the newest open row on its symbol is left over
          from a position that is gone (only one can be open per symbol);
        * the newest row whose position the broker has not held for longer
          than the grace period, and whose entry order is no longer working,
          is also left over (closed by hand, never filled, expired). A crypto
          entry is not waited for past the grace period: that market never
          closes, so an order still unfilled by then is not going to fill in
          any useful way.

        Leftover rows are marked unreconciled. They keep no result, because
        their real one is unknown. A leftover row's entry order is cancelled
        first if the broker still has it open, so it cannot fill later into a
        position no row tracks; a row whose order could not be cancelled is
        kept and tried again on the next pass.

        Returns the symbols still waiting on a closing order, the symbols
        settled in this pass, and how many rows were marked unreconciled.
        Settled and retired rows are removed from ``open_rows``.
        """
        waiting: set[str] = set()
        settled: set[str] = set()
        retired = 0
        broker = None
        with connect(self.db_path) as conn:
            pending = AlphaLabRepository(conn).list_working_exit_orders()
        rows_by_id = {int(row["id"]): (key, row) for key, rows in open_rows.items() for row in rows}

        for exit_order in pending:
            key = self._symbol_key(exit_order.get("symbol"))
            age_minutes = (self._days_since(exit_order.get("created_at")) or 0.0) * 1440.0
            overdue = age_minutes >= _EXIT_ORDER_PATIENCE_MINUTES
            try:
                broker = broker or self._broker(dry_run=False)
                order = broker.get_order(exit_order["alpaca_order_id"]) or {}
                status = str(order.get("status") or "").lower()
            except Exception as exc:
                if not overdue:
                    waiting.add(key)       # cannot tell yet whether it filled
                    continue
                # Unreadable for over an hour: stop waiting on it, say so, and
                # let the position be judged again.
                with connect(self.db_path) as conn:
                    AlphaLabRepository(conn).resolve_exit_order(int(exit_order["id"]), "ended")
                self._alert_exit_failure(
                    str(exit_order.get("symbol")), {"verdict": exit_order.get("verdict")},
                    f"its closing order could not be read from the broker for over an hour ({str(exc)[:100]})")
                continue
            filled_qty, filled_price = self._order_fill(order)
            if status == "filled":
                with connect(self.db_path) as conn:
                    AlphaLabRepository(conn).resolve_exit_order(
                        int(exit_order["id"]), "filled", filled_qty, filled_price)
                settled.add(key)
                tracked = rows_by_id.get(int(exit_order["trade_id"])) if exit_order.get("trade_id") else None
                if tracked:
                    row_key, row = tracked
                    closed.append(self._settle_from_exit_order(row, order))
                    open_rows[row_key] = [r for r in open_rows.get(row_key, []) if int(r["id"]) != int(row["id"])]
                continue
            if status in _ORDER_WORKING_STATES:
                waiting.add(key)
                if overdue:
                    try:
                        self.notifications.notify_event(
                            "WATCH",
                            f"Closing order still not filled: {exit_order.get('symbol')}",
                            f"The order to close {exit_order.get('symbol')} was sent over an hour ago and has "
                            f"not filled (status {status}). The position is still open and is not being re-closed.",
                            source="exit-manager",
                            dedup_key=f"exit-working:{exit_order.get('alpaca_order_id')}",
                        )
                    except Exception:
                        pass
                continue
            # Ended without filling in full. Keep whatever part did fill.
            with connect(self.db_path) as conn:
                AlphaLabRepository(conn).resolve_exit_order(int(exit_order["id"]), "ended", filled_qty, filled_price)

        grace_days = _UNRECONCILED_GRACE_MINUTES / 1440.0
        for key in list(open_rows):
            keep: list[dict[str, Any]] = []
            for index, row in enumerate(open_rows[key]):
                age = self._days_since(row.get("opened_at"))
                gone = key not in held and key not in waiting and (age is None or age >= grace_days)
                if index == 0 and gone and self._entry_order_still_working(row, age):
                    gone = False
                if (index > 0 or gone) and not self._entry_order_cleared(row, age):
                    keep.append(row)        # its entry order is still open at the broker
                    continue
                if index > 0 or gone:
                    with connect(self.db_path) as conn:
                        AlphaLabRepository(conn).mark_trade_unreconciled(int(row["id"]))
                    retired += 1
                    continue
                keep.append(row)
            if keep:
                open_rows[key] = keep
            else:
                open_rows.pop(key, None)
        return waiting, settled, retired

    def _entry_order_still_working(self, trade: dict[str, Any], age_days: float | None) -> bool:
        """True while a row's entry order may still fill, so the row is not retired early.

        Stock and option entries are day orders, so after a day the answer is
        no without asking. Crypto entries are open-ended orders in a market
        that never closes: one still unfilled after the grace period is not
        waited for (it is cancelled when its row is retired). If the broker
        cannot be asked, the row is kept for now.
        """
        if age_days is None or age_days >= 1.0:
            return False
        if "/" in str(trade.get("ticker") or ""):
            return False
        with connect(self.db_path) as conn:
            order_id = AlphaLabRepository(conn).entry_order_id_for_trade(int(trade["id"]))
        if not order_id:
            return False
        try:
            order = self._broker(dry_run=False).get_order(order_id) or {}
        except Exception:
            return True
        return str(order.get("status") or "").lower() in _ORDER_WORKING_STATES

    def _entry_order_cleared(self, trade: dict[str, Any], age_days: float | None) -> bool:
        """Make sure a row about to be retired leaves no open entry order behind.

        An entry order that outlives its row can fill later into a position
        the system has no row for. So an order the broker still has open is
        cancelled before the row is retired. Returns False when the order is
        open and could not be cancelled (or, in the row's first day, when the
        broker could not say): the row is kept and tried again next pass.
        After a day an unreadable order no longer holds the row back, but an
        alert says the order was never checked.
        """
        with connect(self.db_path) as conn:
            order_id = AlphaLabRepository(conn).entry_order_id_for_trade(int(trade["id"]))
        if not order_id:
            return True
        symbol = str(trade.get("ticker") or "")
        try:
            broker = self._broker(dry_run=False)
            order = broker.get_order(order_id) or {}
        except Exception as exc:
            if age_days is not None and age_days < 1.0:
                return False
            self._alert_entry_order_left_open(
                symbol, order_id, f"the broker could not say whether it is still open ({str(exc)[:100]})")
            return True
        if str(order.get("status") or "").lower() not in _ORDER_WORKING_STATES:
            return True
        try:
            broker.cancel_order(order_id)
        except Exception as exc:
            self._alert_entry_order_left_open(
                symbol, order_id, f"it is still open and could not be cancelled ({str(exc)[:100]})")
            return False
        return True

    def _alert_entry_order_left_open(self, symbol: str, order_id: str, detail: str) -> None:
        """An entry order that may still be open with no trade behind it must not be silent."""
        try:
            self.notifications.notify_event(
                "WATCH",
                f"Entry order may be left open: {symbol}",
                f"The order that opened {symbol} never became a position, and {detail}. "
                "If it fills later the account will hold a position the system is not tracking.",
                source="exit-manager",
                dedup_key=f"entry-left-open:{order_id}",
            )
        except Exception:
            pass

    @staticmethod
    def _order_fill(order: dict[str, Any]) -> tuple[float | None, float | None]:
        """(filled quantity, average fill price) from an order, or None where absent."""
        def number(value: Any) -> float | None:
            try:
                parsed = abs(float(value))
            except (TypeError, ValueError):
                return None
            return parsed if parsed > 0 else None
        return number(order.get("filled_qty")), number(order.get("filled_avg_price"))

    def _settle_trade(
        self,
        repo: AlphaLabRepository,
        trade: dict[str, Any],
        symbol: str,
        entry_price: float,
        quantity: float,
        exit_price: float,
        direction: int,
    ) -> tuple[float, float]:
        """Close a trade row at its real result: (realized P/L, average exit price).

        Any part an earlier closing order sold before it ended is added in, so
        a position closed in two pieces is booked for all of it, at the
        size-weighted average of the prices it was sold at.
        """
        fills = repo.partial_exit_fills(int(trade["id"])) + [(quantity, exit_price)]
        total = sum(qty for qty, _ in fills)
        average_exit = sum(qty * price for qty, price in fills) / total
        multiplier = 100 if _OCC_SUFFIX_RE_SERVICE.search(symbol.upper()) else 1
        realized = round((average_exit - entry_price) * total * multiplier * direction, 4)
        repo.close_trade(int(trade["id"]), round(average_exit, 6), realized, "closed")
        return realized, average_exit

    def _settle_from_exit_order(self, trade: dict[str, Any], order: dict[str, Any]) -> dict[str, Any]:
        """Settle a trade row from a closing order that filled after its own pass."""
        symbol = str(trade.get("contract_symbol") or trade.get("ticker") or "")
        result: dict[str, Any] = {"symbol": symbol, "verdict": "earlier_exit_filled",
                                  "order_id": order.get("id"), "trades_settled": 0}
        quantity, exit_price = self._order_fill(order)
        entry_price = float(trade.get("entry_price") or 0)
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            if not exit_price or not quantity or entry_price <= 0:
                repo.mark_trade_unreconciled(int(trade["id"]))
                result["error"] = "closing order filled but its price or size is missing; row marked unreconciled"
                return result
            # A sell closes a long; a buy closes a short.
            direction = -1 if str(order.get("side") or "").lower() == "buy" else 1
            realized, average_exit = self._settle_trade(
                repo, trade, symbol, entry_price, quantity, exit_price, direction)
        result.update({"exit_fill": average_exit, "trades_settled": 1, "realized_pl": realized})
        try:
            self.notifications.notify_event(
                "WATCH",
                f"Exit executed: {symbol} (filled after its pass)",
                f"The closing order for {symbol} has filled at {exit_price}. Paper trade settled.",
                source="exit-manager",
                dedup_key=f"exit:{symbol}:late-fill:{order.get('id')}",
            )
        except Exception:
            pass
        return result

    def _execute_exit(
        self,
        symbol: str,
        exit_price: float,
        record: dict[str, Any],
        trade: dict[str, Any] | None = None,
        position_qty: float = 0.0,
    ) -> dict[str, Any]:
        """Close one breached position on Alpaca paper and settle its trade row.

        The row is settled only once the closing order is known to have
        filled, and at the fill price. Entry price, size and direction come
        from the broker's own position, which is the truth for what was held
        (the row's entry may be a pre-trade quote, or missing). A closing
        order that has not filled yet is recorded and picked up by the next
        pass, whether or not the position has a trade row. A close that fails
        raises an alert.
        """
        result = {**record, "trades_settled": 0}
        try:
            broker = self._broker(dry_run=False)
            response = broker.close_position(symbol) or {}
        except Exception as exc:
            result["error"] = str(exc)[:160]
            self._alert_exit_failure(symbol, record, result["error"])
            return result
        order_id = response.get("id")
        result["order_id"] = order_id
        # A broker with no order lookup (test doubles only; the Alpaca client
        # always has one) is taken to have filled at once.
        order, order_status = response, "filled"
        if order_id and hasattr(broker, "get_order"):
            try:
                order = self._poll_fill(broker, order_id, attempts=5, delay=1.0) or {}
            except Exception:
                order = {}
            order_status = str(order.get("status") or "unknown").lower()
        filled = order_status == "filled"
        working = order_status in _ORDER_WORKING_STATES or order_status == "unknown"
        filled_qty, filled_price = self._order_fill(order)
        entry_price = float(record.get("entry") or 0)
        try:
            with connect(self.db_path) as conn:
                repo = AlphaLabRepository(conn)
                if trade is not None and entry_price > 0:
                    repo.record_fill(int(trade["id"]), entry_price, "paper_open")
                if order_id:
                    repo.record_exit_order(
                        int(trade["id"]) if trade is not None else None, symbol, order_id,
                        side="buy" if position_qty < 0 else "sell",
                        verdict=str(record.get("verdict") or ""),
                        state="filled" if filled else "working" if working else "ended",
                        filled_qty=filled_qty, filled_avg_price=filled_price,
                    )
                if working:
                    result["pending"] = True
                    result["order_status"] = order_status
                    return result
                if not filled:
                    result["error"] = f"closing order ended {order_status}; position is still open"
                    self._alert_exit_failure(symbol, record, result["error"])
                    return result
                if filled_price:
                    exit_price = filled_price
                    result["exit_fill"] = filled_price
                if trade is not None and entry_price > 0:
                    quantity = abs(float(position_qty or 0)) or float(
                        trade.get("contracts") or trade.get("quantity") or 0)
                    if quantity > 0:
                        realized, average_exit = self._settle_trade(
                            repo, trade, symbol, entry_price, quantity, exit_price,
                            -1 if position_qty < 0 else 1)
                        result["trades_settled"] = 1
                        result["realized_pl"] = realized
                        result["exit_price"] = average_exit
        except Exception as exc:
            result["error"] = (f"closing order {order_id or ''} was sent (status {order_status}) but could not be "
                               f"recorded: {str(exc)[:100]}").replace("  ", " ")
            self._alert_exit_failure(symbol, record, result["error"])
            return result
        try:
            self.notifications.notify_event(
                "WATCH",
                f"Exit executed: {symbol} {record['verdict']}",
                f"{symbol} closed at {record['change_pct']:+.2f}% vs entry "
                f"({record['verdict'].replace('_', ' ')}). Paper order submitted.",
                source="exit-manager",
                dedup_key=f"exit:{symbol}:{record['verdict']}",
            )
        except Exception:
            pass
        return result

    def _alert_exit_failure(self, symbol: str, record: dict[str, Any], detail: str) -> None:
        """A stop, target or expiry close that did not happen must not be silent.

        One alert per symbol per day at most, so a failure on a later day is
        not hidden behind an alert nobody has dismissed.
        """
        try:
            verdict = str(record.get("verdict") or "")
            self.notifications.notify_event(
                "WATCH",
                f"Exit FAILED: {symbol} {verdict}".strip(),
                f"{symbol} should have been closed ({verdict.replace('_', ' ') or 'exit'}) "
                f"but was not: {detail}",
                source="exit-manager",
                dedup_key=f"exit-failed:{symbol}:{datetime.now(timezone.utc).date().isoformat()}",
            )
        except Exception:
            pass

    def _paper_order_eligibility_error(self, decision: dict[str, Any]) -> dict[str, Any] | None:
        alpha = decision.get("alpha") or {}
        tier = str(alpha.get("tier") or "").strip()
        composite = alpha.get("composite_score")
        try:
            composite_value = float(composite)
        except (TypeError, ValueError):
            composite_value = None
        # Tier is derived from the composite, so these two conditions normally
        # fail together; both are kept (defense in depth against a malformed
        # alpha payload) but reported as ONE reason so the audit log reads as a
        # single gate instead of two apparently independent rejections.
        reasons: list[str] = []
        if tier not in {"high_conviction", "tradeable"} or composite_value is None or composite_value < 70:
            reasons.append(
                "alpha gate: composite must be >= 70 with tier tradeable/high_conviction "
                f"before Alpaca paper execution (got composite {composite if composite is not None else 'missing'}, "
                f"tier {tier or 'missing'})"
            )
        if not reasons:
            return None
        return {
            "accepted": False,
            "action": "paper_execution_blocked",
            "reasons": reasons,
            "order_response": {"submitted": False, "message": "No Alpaca paper order was placed."},
            "paper_eligible": False,
            "paper_eligibility_reason": "; ".join(reasons),
        }

    def _log_execution_attempt(
        self,
        idea_id: int,
        result: dict[str, Any],
        dry_run: bool,
        submitted_price: float | None = None,
    ) -> None:
        order_payload = result.get("order_payload") or {}
        response = result.get("order_response") or {}
        context = self._execution_context(dry_run)
        payload_for_log = {**order_payload, "_execution": context}
        leg = _ATTEMPT_LEG.get()
        if leg:
            payload_for_log["_leg"] = leg
        # Structured gate telemetry (when the attempt reached the decision
        # engine): every gate evaluated with observed value vs threshold, the
        # first gate that rejected, and the broker/config state the gates read.
        # Stored inside the existing payload JSON column — no schema change.
        if result.get("gate_results") is not None:
            payload_for_log["_gates"] = result["gate_results"]
            payload_for_log["_first_failed_gate"] = result.get("first_failed_gate")
        if result.get("gate_context") is not None:
            payload_for_log["_gate_context"] = result["gate_context"]
        response_for_log = {**response, "_execution": context}
        reasons = result.get("reasons") or []
        ticker = result.get("ticker") or order_payload.get("symbol") or "unknown"
        status = "submitted" if result.get("accepted") and not dry_run else result.get("action") or ("dry_run" if dry_run else "blocked")
        with connect(self.db_path) as conn:
            AlphaLabRepository(conn).log_execution_attempt(
                {
                    "idea_id": idea_id,
                    "ticker": ticker,
                    "side": order_payload.get("side") or result.get("side", ""),
                    "quantity": result.get("qty"),
                    "order_type": order_payload.get("type", ""),
                    "requested_entry": str(order_payload.get("notional") or result.get("notional") or ""),
                    "submitted_price": submitted_price or self._submitted_price(response),
                    "status": status,
                    "rejection_reason": "; ".join(str(reason) for reason in reasons),
                    "alpaca_order_id": response.get("id", ""),
                    "payload": payload_for_log,
                    "response": response_for_log,
                    "dry_run": dry_run,
                }
            )

    def _execution_context(self, dry_run: bool) -> dict[str, Any]:
        base_url = os.getenv("ALPACA_PAPER_BASE_URL", "").strip()
        mode = "paper" if base_url == "https://paper-api.alpaca.markets" else "unknown"
        context = {
            "dry_run": bool(dry_run),
            "alpaca_mode": mode,
            "alpaca_base_url": base_url or "unset",
            "paper_endpoint": base_url == "https://paper-api.alpaca.markets",
        }
        if learning.applies(dry_run):
            context["learning_mode"] = True
        return context

    def _submitted_price(self, response: dict[str, Any]) -> float | None:
        for key in ("filled_avg_price", "submitted_price", "limit_price"):
            value = response.get(key)
            if value not in {None, ""}:
                try:
                    return float(value)
                except (TypeError, ValueError):
                    pass
        return None

    def _validation_price(self, ticker: str) -> float | None:
        # Delegate kept monkeypatchable for tests; the quote chain lives in
        # market_context.validation_price (Phase 2 PR6).
        return validation_price(ticker)
    def _initial_signal_evaluation(self, idea: dict[str, Any], alert_price: float | None = None) -> dict[str, Any]:
        confidence = float(idea.get("confidence") or 0)
        return {
            "ticker": idea.get("ticker"),
            "source": idea.get("source") or "manual",
            "source_tags": idea.get("source_tags") or [],
            "generated_at": idea.get("timestamp") or idea.get("created_at"),
            "horizon": idea.get("timeframe") or "intraday",
            "direction": idea.get("bias") or "",
            "confidence": confidence,
            "market_regime": idea.get("market_regime") or "unknown",
            "catalyst": idea.get("catalyst") or "",
            "alert_price": alert_price,
            "provisional_grade": self._provisional_signal_grade(confidence, idea.get("catalyst")),
            "status": "provisional",
            "payload": {"benchmark_status": "unavailable"},
        }

    def _provisional_signal_grade(self, confidence: float, catalyst: Any) -> str:
        if confidence >= 0.85 and str(catalyst or "").strip():
            return "B"
        if confidence >= 0.7:
            return "C"
        if confidence >= 0.55:
            return "D"
        return "F"

    def _early_detection_score(self, idea: dict[str, Any], move_after_pct: float) -> float:
        bias = str(idea.get("bias") or "").lower()
        if bias == "bearish":
            directional_move = -move_after_pct
        elif bias == "bullish":
            directional_move = move_after_pct
        else:
            directional_move = abs(move_after_pct)
        confidence = max(0.0, min(1.0, float(idea.get("confidence") or 0)))
        direction_points = 40.0 if directional_move > 0 else 0.0
        magnitude_points = max(0.0, min(40.0, directional_move * 8.0))
        confidence_points = confidence * 20.0
        return round(direction_points + magnitude_points + confidence_points, 1)

    def _grade_for_detection_score(self, score: float | None) -> str | None:
        if score is None:
            return None
        if score >= 85:
            return "A"
        if score >= 70:
            return "B"
        if score >= 55:
            return "C"
        if score >= 40:
            return "D"
        return "F"

    def _latest_price(self, ticker: str) -> float | None:
        try:
            return self._broker(dry_run=True).get_latest_trade_price(ticker)
        except Exception:
            return None

    def _equity_market_open(self) -> bool:
        try:
            broker = self._broker(dry_run=True)
            if isinstance(broker, SimulatedPaperBroker) and not broker.market_open_explicit:
                return regular_equity_session_open()
            return bool(broker.get_clock().get("is_open"))
        except Exception:
            return False

    def _btc_signal_from_market(self, btc: dict[str, Any]) -> dict[str, Any]:
        # Delegate kept monkeypatchable for the crypto-scanner tests; the pure
        # construction lives in crypto_signals (Phase 2 PR5, value-pinned by
        # tests/test_crypto_signals_golden.py).
        return btc_signal_from_market(btc)

    def _crypto_approval_summary(self, ideas: list[dict[str, Any]]) -> dict[str, int]:
        return {
            "pending": len([idea for idea in ideas if idea.get("status") == "needs_review"]),
            "approved": len([idea for idea in ideas if idea.get("status") == "approved"]),
            "new": len([idea for idea in ideas if idea.get("status") == "new"]),
        }

    def _crypto_risk_status(self) -> dict[str, Any]:
        config = load_config(self.risk_config_path, profile="crypto")
        return {
            "max_trades_per_day": config.max_trades_per_day,
            "max_position_size_usd": config.max_position_size_usd,
            "max_daily_drawdown_pct": config.max_daily_drawdown_pct,
            "approved_tickers": sorted(config.approved_tickers),
        }

    def _with_performance_marks(self, row: dict[str, Any]) -> dict[str, Any]:
        entry = row.get("entry_price")
        current = self._latest_price(row["ticker"]) if row.get("trade_id") else None
        if current is None:
            current = row.get("exit_price") or entry
        quantity = float(row.get("quantity") or 0)
        notional = float(row.get("notional") or 0)
        side = row.get("side") or ""
        unrealized = float(row.get("unrealized_pl") or 0)
        if entry and current and quantity:
            move = (float(current) - float(entry)) * quantity
            unrealized = -move if side == "sell" else move
        percent_return = 0.0
        basis = notional or (float(entry or 0) * quantity)
        total_pl = float(row.get("realized_pl") or 0) + unrealized
        if basis:
            percent_return = round(total_pl / basis * 100, 4)
        explanation = row.get("trade_explanation") or {}
        return {
            **row,
            "current_price": current,
            "unrealized_pl": round(unrealized, 4),
            "percent_return": percent_return,
            "stop_target_status": self._stop_target_status(percent_return, row, explanation),
            "thesis_summary": explanation.get("thesis_summary", row.get("thesis", "")),
        }

    def _stop_target_status(self, percent_return: float, row: dict[str, Any], explanation: dict[str, Any]) -> str:
        if row.get("closed_at"):
            return "closed"
        if not row.get("trade_id"):
            return "not executed"
        if percent_return <= -3:
            return "stop watch"
        if percent_return >= 5:
            return "target watch"
        return "open"

    def _paper_execution_approval_error(self, idea_id: int, as_option: bool = False) -> dict[str, Any] | None:
        """The approval gate's refusal for a paper order, or None when it may proceed."""
        return self._paper_execution_approval_check(idea_id, as_option=as_option)[0]

    def _paper_execution_approval_check(
        self, idea_id: int, as_option: bool = False,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Approval gate for paper execution: (refusal or None, gate record).

        Scope (human-decided 2026-07-08): equity/crypto paper-learning stays
        unattended when ALPHALAB_REQUIRE_PAPER_APPROVAL=false, but OPTION
        orders always require human sign-off (push + Approvals UI) unless the
        operator explicitly sets ALPHALAB_REQUIRE_OPTION_APPROVAL=false.
        Option orders therefore skip the analyst-assisted/crypto scoping below.

        An idea a reviewer rejected, or let expire, is refused first, whatever
        kind of idea it is and whatever else is switched on.
        """
        cleared = self._approval_gate_record(True, "approved_or_not_required", "")
        with connect(self.db_path) as conn:
            repo = AlphaLabRepository(conn)
            explanation = repo.get_trade_explanation(idea_id)
            idea = repo.get_idea(idea_id)
            asset_type = str(idea.get("asset_type", "equity"))
            is_option_order = as_option or asset_type == "option"
            status = repo.approval_status_for_idea(idea_id)
            if status in {"rejected", "expired"}:
                reason = f"LLM-assisted signal was {status}; no Alpaca paper order was placed."
                return {
                    "accepted": False,
                    "action": f"approval_{status}",
                    "reasons": [reason],
                    "ticker": idea.get("ticker"),
                    "notional": None,
                    "qty": None,
                    "order_payload": None,
                    "order_response": {"submitted": False, "message": "No Alpaca paper order was placed."},
                    "gate_results": [self._approval_gate_record(False, status, reason)],
                    "first_failed_gate": "human_approval",
                }, cleared
            if status == "approved":
                return None, cleared
            # An idea a reviewer has ever turned down waits for a human to
            # approve it, whatever else is switched on. Regenerating its
            # explanation puts it back to needs_review; that is a request for
            # a second look, not permission to trade.
            refused_before = repo.idea_was_refused_by_reviewer(idea_id)
            if not refused_before:
                if not is_option_order and (
                    not explanation or (not explanation.get("analyst_assisted") and asset_type != "crypto")
                ):
                    return None, cleared
                approval_required = self._paper_approval_required() or (
                    is_option_order and self._option_approval_required()
                )
                if not approval_required:
                    return None, cleared
                # Learning mode, armed, is the operator's standing instruction
                # to trade the paper account unattended, options included, so
                # the sign-off is recorded as not given and not enforced.
                if learning.applies(dry_run=False):
                    record = self._approval_gate_record(
                        False, status or "pending", "learning mode: placed without sign-off")
                    record["enforced"] = False
                    return None, record
            # Make the blocked idea actually approvable: ideas that never
            # entered review at creation (plain equity ideas hitting the
            # option-approval rule) get queued now, so the push notification
            # leads to a working Approve button. Idempotent; never resets a
            # decided status.
            repo.queue_idea_for_review(idea_id)
            if refused_before:
                reason = ("This idea was turned down by a reviewer before; it needs a fresh human approval "
                          "before Alpaca paper execution.")
            elif is_option_order:
                reason = "Option order requires human approval before Alpaca paper execution."
            else:
                reason = f"{asset_type.title()} signal requires human approval before Alpaca paper execution."
            return {
                "accepted": False,
                "action": "needs_human_approval",
                "reasons": [reason],
                "ticker": idea.get("ticker"),
                "notional": None,
                "qty": None,
                "order_payload": None,
                "order_response": {"submitted": False, "message": "No Alpaca paper order was placed."},
                "gate_results": [self._approval_gate_record(False, status or "pending", reason)],
                "first_failed_gate": "human_approval",
            }, cleared

    @staticmethod
    def _approval_gate_record(passed: bool, status: str, detail: str) -> dict[str, Any]:
        """Telemetry record for the human-approval gate (paper execution only)."""
        return {
            "stage": "approval",
            "gate": "human_approval",
            "passed": bool(passed),
            "observed": status,
            "threshold": "approved (or approval not required)",
            "comparator": "==",
            "detail": "" if passed else detail,
            "enforced": True,
        }

    def _notify_approval_required(self, idea_id: int, approval_error: dict[str, Any]) -> None:
        """Fire an informational APPROVAL_REQUIRED alert routing to the sign-off UI.

        Deduped by idea so repeated paper-trade attempts on the same idea never
        spam push/SMS. This is purely a notification side-channel: it does NOT
        approve, reject, or place anything, and it must never break the (already
        blocked) trade flow, so any failure is contained.
        """
        ticker = str(approval_error.get("ticker") or "idea")
        try:
            self.notifications.notify_event(
                "APPROVAL_REQUIRED",
                f"Approval needed: {ticker}",
                "An LLM-assisted signal is awaiting human sign-off before any Alpaca paper order. "
                "Open Approvals to review or reject it.",
                source="paper-execution",
                dedup_key=f"approval:{idea_id}",
                related_trade_id=None,
            )
        except Exception:
            # Notification delivery is best-effort and must not affect trade safety.
            pass

    def _paper_approval_required(self) -> bool:
        return os.getenv("ALPHALAB_REQUIRE_PAPER_APPROVAL", "true").strip().lower() not in FALSE_ENV_VALUES

    def _option_approval_required(self) -> bool:
        # Default TRUE: option paper orders need human sign-off even in
        # unattended paper-learning mode (see _paper_execution_approval_error).
        return os.getenv("ALPHALAB_REQUIRE_OPTION_APPROVAL", "true").strip().lower() not in FALSE_ENV_VALUES

    def _signal_from_idea(self, idea: dict[str, Any], as_option: bool = False) -> Signal:
        # For an option trade the underlying ticker still drives the risk checks
        # (approved watchlist, market-open), but the asset_type flips to "option"
        # so the engine builds a contract order instead of an equity order.
        asset_type = "option" if as_option else idea.get("asset_type", "equity")
        return Signal.from_dict(
            {
                "ticker": idea["ticker"],
                "bias": idea["bias"],
                "confidence": idea["confidence"],
                "timeframe": idea["timeframe"],
                "asset_type": asset_type,
                "reason": idea["thesis"],
                "source": idea["source"],
                "timestamp": idea["timestamp"],
            }
        )

    def _select_option_contract(self, idea: dict[str, Any], learning_rules: bool = False) -> dict[str, Any]:
        # Phase-1: nearest-expiry ATM call (bullish) / put (bearish) on the
        # underlying. Raises OptionSelectionError if nothing passes the liquidity
        # guards; place_trade turns that into a clean "no_option_contract" result.
        if learning_rules and learning.feature_enabled("options") and idea.get("id") is not None:
            # Learning mode rotates through the configured option styles
            # (expiry window and distance out of the money) by idea number.
            style = learning.option_style_for(int(idea["id"]), self.risk_config_path)
            selection = select_atm_contract(
                idea["ticker"], idea["bias"],
                min_dte=int(style.get("min_dte", 7)),
                max_dte=int(style.get("max_dte", 14)),
                otm_pct=float(style.get("otm_pct", 0.0)),
            )
            selection["style"] = style["name"]
            return selection
        return select_atm_contract(idea["ticker"], idea["bias"])


def reset_local_data(db_path: str | None = None) -> None:
    # Resolve through the shared precedence chain so a no-arg call targets the
    # SAME database the service/scheduler use — never the bare relative default.
    path = Path(resolve_db_path(db_path))
    if path.exists():
        path.unlink()
    init_db(str(path))
