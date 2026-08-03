"""PV source routing after the Polygon stocks-plan cancellation (2026-08).

Contracts that matter operationally:
  * the gate resolves its snapshot through ONE seam (fetch_intraday) whose
    primary is env-selectable — flipping vendors is config, not code;
  * a vendor outage degrades to the next provider instead of blanking
    confirmation (the pre-cancel single-source failure mode);
  * Polygon News survives the free tier's 5-req/min limit by walking a
    rotating window, tolerating per-symbol failures — but a TOTAL failure
    still surfaces (redacted), because silent degradation is how a dead
    source goes unnoticed for weeks.
"""
from __future__ import annotations

from alpha_lab import live_sources


# ─── resolver ────────────────────────────────────────────────────────────────

def test_defaults_to_alpaca_and_is_env_switchable(monkeypatch):
    monkeypatch.delenv("ALPHALAB_PV_SOURCE", raising=False)
    assert live_sources.pv_source_name() == "alpaca"
    monkeypatch.setenv("ALPHALAB_PV_SOURCE", "polygon")
    assert live_sources.pv_source_name() == "polygon"
    monkeypatch.setenv("ALPHALAB_PV_SOURCE", "nonsense")   # unknown -> safe default
    assert live_sources.pv_source_name() == "alpaca"


def test_primary_is_used_when_healthy(monkeypatch):
    monkeypatch.delenv("ALPHALAB_PV_SOURCE", raising=False)
    monkeypatch.setattr(live_sources, "fetch_alpaca_intraday",
                        lambda t: {"status": "ok", "gap_pct": 1.5, "relative_volume": 2.0})
    monkeypatch.setattr(live_sources, "fetch_polygon_intraday",
                        lambda t: {"status": "ok", "gap_pct": 9.9})
    monkeypatch.setitem(live_sources._PV_FETCHERS, "alpaca", live_sources.fetch_alpaca_intraday)
    monkeypatch.setitem(live_sources._PV_FETCHERS, "polygon", live_sources.fetch_polygon_intraday)
    snap = live_sources.fetch_intraday("NVDA")
    # pv_source records WHICH provider answered (distinct from the fetcher's
    # own human-readable "source" label, which it must not overwrite).
    assert snap["gap_pct"] == 1.5 and snap["pv_source"] == "alpaca"


def test_failed_primary_falls_through_instead_of_blanking(monkeypatch):
    """A vendor outage must not silently disable confirmation."""
    monkeypatch.delenv("ALPHALAB_PV_SOURCE", raising=False)
    monkeypatch.setitem(live_sources._PV_FETCHERS, "alpaca",
                        lambda t: {"status": "error", "error": "503"})
    monkeypatch.setitem(live_sources._PV_FETCHERS, "yahoo",
                        lambda t: {"status": "ok", "last_price": 100.0})
    snap = live_sources.fetch_intraday("NVDA")
    assert snap["status"] == "ok" and snap["last_price"] == 100.0


def test_cancelled_polygon_is_not_called_as_a_fallback(monkeypatch):
    """Post-cancellation Polygon 403s, so it must not sit in the hot path."""
    monkeypatch.delenv("ALPHALAB_PV_SOURCE", raising=False)
    called = {"polygon": False}

    def _polygon(_t):
        called["polygon"] = True
        return {"status": "error", "error": "403 NOT_AUTHORIZED"}

    monkeypatch.setitem(live_sources._PV_FETCHERS, "alpaca",
                        lambda t: {"status": "error", "error": "503"})
    monkeypatch.setitem(live_sources._PV_FETCHERS, "polygon", _polygon)
    monkeypatch.setitem(live_sources._PV_FETCHERS, "yahoo",
                        lambda t: {"status": "ok", "last_price": 42.0})
    live_sources.fetch_intraday("NVDA")
    assert called["polygon"] is False

    # ...but it is still reachable when explicitly selected
    monkeypatch.setenv("ALPHALAB_PV_SOURCE", "polygon")
    live_sources.fetch_intraday("NVDA")
    assert called["polygon"] is True


def test_raising_provider_never_escapes_into_scoring(monkeypatch):
    def _boom(_t):
        raise RuntimeError("network down")

    monkeypatch.setitem(live_sources._PV_FETCHERS, "alpaca", _boom)
    monkeypatch.setitem(live_sources._PV_FETCHERS, "polygon", _boom)
    monkeypatch.setitem(live_sources._PV_FETCHERS, "yahoo", _boom)
    snap = live_sources.fetch_intraday("NVDA")
    assert snap["status"] == "error"          # a dict, not an exception


# ─── free-tier news rotation ─────────────────────────────────────────────────

def test_news_window_rotates_to_cover_the_watchlist(monkeypatch):
    monkeypatch.setenv("POLYGON_NEWS_MAX_PER_POLL", "5")
    monkeypatch.setenv("POLYGON_MAX_SYMBOLS", "26")
    live_sources._POLYGON_NEWS_CURSOR = 0
    symbols = [f"S{i}" for i in range(12)]
    first = live_sources._polygon_news_window(symbols)
    second = live_sources._polygon_news_window(symbols)
    third = live_sources._polygon_news_window(symbols)
    assert first == ["S0", "S1", "S2", "S3", "S4"]
    assert second == ["S5", "S6", "S7", "S8", "S9"]
    assert third[:2] == ["S10", "S11"]                 # wraps around
    assert len(set(first + second + third)) == 12      # full coverage over cycles


def test_rate_is_controlled_by_window_size_not_by_sleeping(monkeypatch):
    """Rate control must be the WINDOW, never an inline sleep: fetch_live_catalysts
    is reached from dashboard request handlers, so sleeping would block a page
    load, and inside the 3-minute poll it would starve the next runs
    (APScheduler max_instances=1 skips rather than stacks)."""
    monkeypatch.delenv("POLYGON_NEWS_MAX_PER_POLL", raising=False)
    monkeypatch.setenv("POLYGON_MAX_SYMBOLS", "26")          # the operator's .env value
    live_sources._POLYGON_NEWS_CURSOR = 0
    symbols = [f"S{i}" for i in range(26)]
    window = live_sources._polygon_news_window(symbols)
    assert len(window) == 4                                   # safe default, no retuning
    assert len(window) / 3.0 < 5                              # requests/min under the free cap

    # the fetch loop contains no sleep at any configuration
    import inspect
    assert "sleep" not in inspect.getsource(live_sources._fetch_polygon_news)


def test_news_window_returns_everything_when_limit_exceeds_watchlist(monkeypatch):
    monkeypatch.setenv("POLYGON_MAX_SYMBOLS", "50")
    assert live_sources._polygon_news_window(["A", "B"]) == ["A", "B"]


def test_partial_symbol_failure_keeps_the_rest(monkeypatch):
    """Free-tier 429 on one symbol must not discard the whole batch."""
    monkeypatch.setenv("POLYGON_API_KEY", "k")
    monkeypatch.setenv("POLYGON_MAX_SYMBOLS", "3")
    monkeypatch.setenv("POLYGON_NEWS_MIN_INTERVAL_SEC", "0")
    live_sources._POLYGON_NEWS_CURSOR = 0
    calls = {"n": 0}

    def _fetch(url, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        return {"results": [{"title": f"news {calls['n']}", "tickers": [],
                             "publisher": {"name": "Pub"}, "article_url": "u",
                             "published_utc": "2026-08-04T12:00:00Z"}]}

    monkeypatch.setattr(live_sources, "_fetch_json", _fetch)
    out = live_sources._fetch_polygon_news(["A", "B", "C"])
    assert out["status"] == "ok"
    assert out["count"] == 2                 # two survived, one was dropped
    assert out["partial_failures"] == 1      # and the loss is REPORTED


def test_total_failure_surfaces_redacted(monkeypatch):
    """All symbols failing = a dead source; that must be visible, not silent."""
    monkeypatch.setenv("POLYGON_API_KEY", "supersecret123")
    monkeypatch.setenv("POLYGON_MAX_SYMBOLS", "2")
    monkeypatch.setenv("POLYGON_NEWS_MIN_INTERVAL_SEC", "0")
    live_sources._POLYGON_NEWS_CURSOR = 0

    def _boom(url, **kw):
        raise RuntimeError("HTTP 429 at https://api.polygon.io/v2/reference/news?apiKey=supersecret123")

    monkeypatch.setattr(live_sources, "_fetch_json", _boom)
    out = live_sources._fetch_polygon_news(["A", "B"])
    assert out["status"] == "error"
    assert "supersecret123" not in out["reason"]     # redaction contract holds
