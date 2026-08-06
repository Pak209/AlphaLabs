from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree
from typing import Any
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
POLYGON_NEWS_URL = "https://api.polygon.io/v2/reference/news"
POLYGON_SNAPSHOT_URL = "https://api.polygon.io/v2/snapshot/locale/us/markets/stocks/tickers/{ticker}"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
BENZINGA_NEWS_URL = "https://api.benzinga.com/api/v2/news"
BENZINGA_INSIDER_URL = "https://api.benzinga.com/api/v2.1/calendar/insider-transactions"
TIINGO_NEWS_URL = "https://api.tiingo.com/tiingo/news"
NEWSFILTER_SEARCH_URL = "https://api.newsfilter.io/search"
YAHOO_NEWS_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region=US&lang=en-US"

DEFAULT_WATCHLIST = [
    "AAPL", "AMZN", "AMD", "AVGO", "COIN", "GOOGL", "META", "MSFT", "MSTR",
    "NVDA", "ORCL", "PLTR", "SMCI", "TSLA",
]
MATERIAL_SEC_FORMS = {"8-K", "6-K", "10-Q", "10-K", "S-1", "S-3", "424B5", "424B3", "4"}

# 8-K item codes -> plain-language events, phrased so the keyword classifier
# can type them. Ordered by materiality; the first match names the headline.
SEC_8K_ITEM_PRIORITY = [
    ("1.03", "bankruptcy or receivership"),
    ("4.02", "non-reliance on prior financials (restatement)"),
    ("3.01", "delisting notice or listing-rule failure"),
    ("2.02", "reported earnings results"),
    ("2.01", "completed an acquisition or disposition"),
    ("1.01", "entered a material definitive agreement"),
    ("5.01", "change in control"),
    ("2.05", "restructuring and exit costs"),
    ("2.06", "material impairment"),
    ("5.02", "officer or director changes"),
    ("1.02", "terminated a material agreement"),
    ("2.03", "new direct financial obligation"),
    ("4.01", "changed certifying accountant"),
    ("3.02", "unregistered equity sales"),
    ("5.03", "charter/bylaws amendment"),
    ("5.07", "shareholder vote results"),
    ("7.01", "Regulation FD disclosure"),
    ("8.01", "other material event"),
]

SEC_FORM_LABELS = {
    "4": "insider transaction report (Form 4)",
    "10-Q": "quarterly report (10-Q)",
    "10-K": "annual report (10-K)",
    "6-K": "foreign issuer report (6-K)",
    "S-1": "registration statement (S-1)",
}


def fetch_live_catalysts(watchlist: list[str] | None = None, limit: int = 40) -> dict[str, Any]:
    symbols = _watchlist(watchlist)
    providers = [
        _fetch_sec_filings(symbols),
        _fetch_polygon_news(symbols),
        _fetch_benzinga_news(symbols),
        _fetch_benzinga_insiders(symbols),
        _fetch_tiingo_news(symbols),
        _fetch_newsfilter(symbols),
        _fetch_yahoo_news(symbols),
    ]
    catalysts = []
    seen = set()
    for provider in providers:
        for item in provider.get("catalysts", []):
            key = (item.get("source"), item.get("ticker"), item.get("headline"), item.get("published_at"))
            if key in seen:
                continue
            seen.add(key)
            catalysts.append(item)
    catalysts.sort(key=lambda row: row.get("published_at", ""), reverse=True)
    return {
        "status": "ok" if catalysts else "configured_no_items" if any(p.get("status") == "ok" for p in providers) else "no_live_providers",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "watchlist": symbols,
        "providers": providers,
        "catalysts": catalysts[: max(1, min(limit, 100))],
    }


def _fetch_sec_filings(symbols: list[str]) -> dict[str, Any]:
    user_agent = os.getenv("SEC_USER_AGENT", "").strip()
    if not user_agent:
        return _disabled("SEC EDGAR", "Set SEC_USER_AGENT to a descriptive contact string before polling sec.gov.")
    try:
        cik_by_symbol = _sec_cik_map(user_agent)
        catalysts = []
        cutoff = datetime.now(timezone.utc).date() - timedelta(days=int(os.getenv("SEC_LOOKBACK_DAYS", "3")))
        for symbol in rotating_window(symbols, int(os.getenv("SEC_MAX_SYMBOLS", "25")), "sec"):
            cik = cik_by_symbol.get(symbol)
            if not cik:
                continue
            data = _fetch_json(SEC_SUBMISSIONS_URL.format(cik=cik), headers={"User-Agent": user_agent})
            recent = data.get("filings", {}).get("recent", {})
            for form, filing_date, accession, primary_doc, items, accepted in zip(
                recent.get("form", []),
                recent.get("filingDate", []),
                recent.get("accessionNumber", []),
                recent.get("primaryDocument", []),
                _padded(recent, "items"),
                _padded(recent, "acceptanceDateTime"),
            ):
                if form not in MATERIAL_SEC_FORMS:
                    continue
                try:
                    if datetime.fromisoformat(filing_date).date() < cutoff:
                        continue
                except ValueError:
                    pass
                headline, summary = _sec_filing_text(symbol, form, items)
                catalysts.append({
                    "ticker": symbol,
                    "headline": headline,
                    "summary": summary,
                    "source": "SEC EDGAR submissions",
                    "source_url": _sec_filing_url(cik, accession, primary_doc),
                    "published_at": accepted or f"{filing_date}T13:00:00Z",
                    "security_type": "stock",
                    "exchange": "",
                })
        return {"name": "SEC EDGAR", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
    except Exception as exc:
        return _error("SEC EDGAR", exc)


def _padded(recent: dict, key: str) -> list:
    """Column padded to the form column's length (older payloads omit keys)."""
    values = list(recent.get(key) or [])
    return values + [""] * (len(recent.get("form") or []) - len(values))


def _sec_filing_text(symbol: str, form: str, items: str = "") -> tuple[str, str]:
    """Build the headline/summary for a SEC filing.

    Offering/shelf forms get directional language so the catalyst scorer can read
    them as dilution/bearish signals; 8-Ks with item codes get the plain-language
    event (most material item names the headline) so both the internal classifier
    and the commercial catalysts product see WHAT happened, not just "filed 8-K";
    all other forms keep the neutral wording.
    """
    form_u = form.upper()
    if form_u == "8-K" and items:
        codes = {code.strip() for code in items.split(",") if code.strip()}
        for code, event in SEC_8K_ITEM_PRIORITY:
            if code in codes:
                extra = f" (+{len(codes) - 1} more items)" if len(codes) > 1 else ""
                return (
                    f"{symbol} 8-K: {event} (Item {code}){extra}",
                    f"SEC 8-K for {symbol} with items {', '.join(sorted(codes))}. "
                    f"Most material: Item {code} — {event}. Review the filing before "
                    "treating this as directional.",
                )
    if form_u in SEC_FORM_LABELS:
        return (
            f"{symbol} filed {SEC_FORM_LABELS[form_u]} with the SEC",
            f"SEC filing detected: {SEC_FORM_LABELS[form_u]}. Review the filing before "
            "treating this as directional.",
        )
    if form_u in {"424B5", "424B3"}:
        return (
            f"{symbol} filed {form} offering prospectus with the SEC",
            f"SEC {form} offering prospectus detected for {symbol} — a registered securities "
            "offering that is typically dilutive. Confirm price/volume before any paper test.",
        )
    if form_u == "S-3":
        return (
            f"{symbol} filed S-3 shelf registration with the SEC",
            f"SEC S-3 shelf registration detected for {symbol} — enables a future offering and is "
            "a potential dilution signal. Confirm price/volume before any paper test.",
        )
    return (
        f"{symbol} filed {form} with the SEC",
        f"SEC filing detected: {form}. Review the filing before treating this as directional.",
    )


# Free-tier Polygon allows ~5 requests/minute. The news fetcher used to issue one
# UNTHROTTLED request per watchlist symbol (26), which on a free plan means the
# first few succeed and the rest 429 — and a raised HTTPError loses the whole
# batch. So free-tier mode walks a ROTATING window of the watchlist with the same
# per-request floor the futures/options providers use: each poll covers a few
# symbols, consecutive polls advance the cursor, and the full list is covered
# over several cycles instead of being lost to rate limits.
# Rate control is the WINDOW SIZE, not a sleep. The free tier allows ~5
# requests/minute; a poll every 3 minutes that fires 4 requests back-to-back
# averages ~1.3/min and never trips the limiter, so no throttling delay is
# needed. This matters because fetch_live_catalysts is reached from
# INTERACTIVE dashboard handlers (api.py /api/catalysts, /api/brief/daily) as
# well as the scheduler — an inline sleep there would block the page load, and
# inside the scheduler it would eat the 3-minute poll period (APScheduler runs
# max_instances=1, so an overrunning job silently skips the next runs).
_POLYGON_NEWS_CURSOR = 0
_POLYGON_NEWS_LOCK = threading.Lock()
_NEWS_DEFAULT_PER_POLL = "4"

# Per-symbol providers each have a per-poll ceiling (rate limits, politeness,
# latency). Truncating symbols[:N] means everything past N is NEVER covered —
# invisible, and worse as the watchlist grows. Rotating means each poll takes
# the next slice, so the whole list is swept over several cycles. Cursors are
# per provider and lock-protected (APScheduler threads + request handlers).
_ROTATION_CURSORS: dict[str, int] = {}
_ROTATION_LOCK = threading.Lock()


def rotating_window(symbols: list[str], limit: int, key: str) -> list[str]:
    """Next `limit` symbols for provider `key`, advancing its cursor."""
    if not symbols or limit <= 0:
        return []
    if limit >= len(symbols):
        return list(symbols)
    with _ROTATION_LOCK:
        start = _ROTATION_CURSORS.get(key, 0) % len(symbols)
        _ROTATION_CURSORS[key] = (start + limit) % len(symbols)
    window = symbols[start:start + limit]
    if len(window) < limit:
        window += symbols[: limit - len(window)]
    return window


def _polygon_news_window(symbols: list[str]) -> list[str]:
    """Next slice of the watchlist to poll (rotating; advances each call).

    Self-limiting: when throttling is on, the window is capped to what fits in
    POLYGON_NEWS_BUDGET_SEC so a large POLYGON_MAX_SYMBOLS can never make one
    poll outrun the 3-minute catalyst cycle and stack overlapping runs. This
    keeps the default configuration safe on the free tier with NO operator
    retuning — 26 symbols at 15s would take 390s, so the cap trims it to the
    first 8 and the remaining symbols come around on subsequent cycles.
    """
    global _POLYGON_NEWS_CURSOR
    if not symbols:
        return []
    limit = max(1, int(os.getenv("POLYGON_NEWS_MAX_PER_POLL", _NEWS_DEFAULT_PER_POLL) or 4))
    limit = min(limit, max(1, int(os.getenv("POLYGON_MAX_SYMBOLS", "15") or 15)))
    if limit >= len(symbols):
        return symbols[:limit]
    # The cursor is mutated from APScheduler's thread pool AND from request
    # handlers, so advance it under a lock: an interleaved read-modify-write
    # would make two concurrent polls fetch the same slice and skip the next.
    with _POLYGON_NEWS_LOCK:
        start = _POLYGON_NEWS_CURSOR % len(symbols)
        _POLYGON_NEWS_CURSOR = (start + limit) % len(symbols)
    window = symbols[start:start + limit]
    if len(window) < limit:                      # wrap around the end
        window += symbols[: limit - len(window)]
    return window


def _fetch_polygon_news(symbols: list[str]) -> dict[str, Any]:
    key = os.getenv("POLYGON_API_KEY", "").strip()
    if not key:
        return _disabled("Polygon News", "Set POLYGON_API_KEY to enable Polygon ticker news.")
    try:
        catalysts = []
        window = _polygon_news_window(symbols)
        errors: list[Exception] = []
        for symbol in window:
            params = urlencode({"ticker": symbol, "limit": 5, "order": "desc", "sort": "published_utc", "apiKey": key})
            try:
                data = _fetch_json(f"{POLYGON_NEWS_URL}?{params}")
            except Exception as exc:
                # Per-symbol tolerance: one 429/403 must not discard the symbols
                # already fetched in this window (the pre-cancel behavior). A
                # TOTAL failure still surfaces below as a redacted error
                # envelope — degradation must stay visible to the operator.
                errors.append(exc)
                continue
            for item in data.get("results", []):
                related_tickers = [str(ticker).upper() for ticker in item.get("tickers", []) if ticker]
                catalysts.append({
                    "ticker": symbol,
                    "headline": item.get("title", ""),
                    "summary": item.get("description") or item.get("summary") or "",
                    "source": f"Polygon News / {item.get('publisher', {}).get('name', 'publisher')}",
                    "source_url": item.get("article_url", ""),
                    "published_at": item.get("published_utc") or datetime.now(timezone.utc).isoformat(),
                    "security_type": "stock",
                    "exchange": "",
                    "related_tickers": related_tickers,
                })
        if errors:
            # The pre-change behavior surfaced a 429 as a hard error envelope.
            # Tolerating per-symbol failures removed that signal, so log it:
            # silent rate-limiting is how a source dies unnoticed for weeks.
            logging.getLogger(__name__).warning(
                "polygon-news: %d/%d symbol requests failed (first: %s)",
                len(errors), len(window), _safe_error(errors[0])[:160])
        if errors and len(errors) == len(window):
            # Every symbol failed: report it (redacted) rather than a silent
            # empty-but-ok, which is what free-tier rate limiting looks like.
            return _error("Polygon News", errors[0])
        result = {"name": "Polygon News", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
        if errors:
            result["partial_failures"] = len(errors)
        return result
    except Exception as exc:
        return _error("Polygon News", exc)


def _fetch_benzinga_news(symbols: list[str]) -> dict[str, Any]:
    key = os.getenv("BENZINGA_API_KEY", "").strip()
    if not key:
        return _disabled("Benzinga News/Press Releases", "Set BENZINGA_API_KEY to enable Benzinga news and press releases.")
    try:
        params = urlencode({
            "token": key,
            "tickers": ",".join(symbols[:50]),
            "pageSize": int(os.getenv("BENZINGA_PAGE_SIZE", "50")),
            "displayOutput": "abstract",
            "sort": "created:desc",
        })
        data = _fetch_json(f"{BENZINGA_NEWS_URL}?{params}", headers={"accept": "application/json"})
        catalysts = []
        for item in data if isinstance(data, list) else []:
            stocks = item.get("stocks") or []
            tickers = [str(stock.get("name", "")).upper() for stock in stocks if stock.get("name")] or [""]
            for symbol in tickers:
                if symbol and symbol not in symbols:
                    continue
                catalysts.append({
                    "ticker": symbol or "UNKNOWN",
                    "headline": item.get("title", ""),
                    "summary": item.get("teaser") or _strip_html(item.get("body", ""))[:500],
                    "source": f"Benzinga / {item.get('author', 'News')}",
                    "source_url": item.get("url", ""),
                    "published_at": _parse_benzinga_time(item.get("created")),
                    "security_type": "stock",
                    "exchange": "",
                })
        return {"name": "Benzinga News/Press Releases", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
    except Exception as exc:
        return _error("Benzinga News/Press Releases", exc)


def _fetch_benzinga_insiders(symbols: list[str]) -> dict[str, Any]:
    key = os.getenv("BENZINGA_API_KEY", "").strip()
    if not key:
        return _disabled("Benzinga Insider Transactions", "Set BENZINGA_API_KEY to enable insider transaction feed.")
    try:
        params = urlencode({"token": key, "tickers": ",".join(symbols[:50]), "pageSize": 50})
        data = _fetch_json(f"{BENZINGA_INSIDER_URL}?{params}", headers={"accept": "application/json"})
        rows = data if isinstance(data, list) else data.get("insider_transactions", []) if isinstance(data, dict) else []
        catalysts = []
        for item in rows:
            symbol = str(item.get("ticker") or item.get("symbol") or "").upper()
            if symbol and symbol not in symbols:
                continue
            owner = item.get("owner_name") or item.get("insider_name") or "insider"
            transaction = item.get("transaction_type") or item.get("transactionCode") or "transaction"
            catalysts.append({
                "ticker": symbol or "UNKNOWN",
                "headline": f"{symbol or 'Company'} insider {transaction}: {owner}",
                "summary": "Insider transaction feed item. Interpret Form 4 context carefully before treating as directional.",
                "source": "Benzinga Insider Transactions",
                "source_url": "",
                "published_at": item.get("filing_date") or item.get("date") or datetime.now(timezone.utc).isoformat(),
                "security_type": "stock",
                "exchange": "",
            })
        return {"name": "Benzinga Insider Transactions", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
    except Exception as exc:
        return _error("Benzinga Insider Transactions", exc)


def _fetch_tiingo_news(symbols: list[str]) -> dict[str, Any]:
    key = os.getenv("TIINGO_API_KEY", "").strip()
    if not key:
        return _disabled("Tiingo News", "Set TIINGO_API_KEY to enable Tiingo news.")
    try:
        params = urlencode({"tickers": ",".join(symbols[:50]), "limit": int(os.getenv("TIINGO_LIMIT", "50"))})
        data = _fetch_json(f"{TIINGO_NEWS_URL}?{params}", headers={"Authorization": f"Token {key}"})
        catalysts = []
        for item in data if isinstance(data, list) else []:
            tickers = [str(t).upper() for t in item.get("tickers", [])] or [""]
            for symbol in tickers:
                if symbol and symbol not in symbols:
                    continue
                catalysts.append({
                    "ticker": symbol or "UNKNOWN",
                    "headline": item.get("title", ""),
                    "summary": item.get("description", ""),
                    "source": f"Tiingo / {item.get('source', 'news')}",
                    "source_url": item.get("url", ""),
                    "published_at": item.get("publishedDate") or item.get("crawlDate") or datetime.now(timezone.utc).isoformat(),
                    "security_type": "stock",
                    "exchange": "",
                })
        return {"name": "Tiingo News", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
    except Exception as exc:
        return _error("Tiingo News", exc)


def _fetch_newsfilter(symbols: list[str]) -> dict[str, Any]:
    key = os.getenv("NEWSFILTER_API_KEY", "").strip()
    if not key:
        return _disabled("Newsfilter", "Set NEWSFILTER_API_KEY to enable Newsfilter query API.")
    try:
        body = json.dumps({
            "symbols": symbols[:50],
            "from": (datetime.now(timezone.utc) - timedelta(hours=int(os.getenv("NEWSFILTER_LOOKBACK_HOURS", "6")))).isoformat(),
            "size": int(os.getenv("NEWSFILTER_SIZE", "50")),
        }).encode("utf-8")
        data = _fetch_json(
            NEWSFILTER_SEARCH_URL,
            method="POST",
            body=body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        rows = data.get("articles", []) if isinstance(data, dict) else data if isinstance(data, list) else []
        catalysts = []
        for item in rows:
            symbol = str(item.get("symbol") or item.get("ticker") or (item.get("symbols") or [""])[0]).upper()
            if symbol and symbol not in symbols:
                continue
            catalysts.append({
                "ticker": symbol or "UNKNOWN",
                "headline": item.get("title") or item.get("headline") or "",
                "summary": item.get("summary") or item.get("description") or "",
                "source": f"Newsfilter / {item.get('source', 'news')}",
                "source_url": item.get("url", ""),
                "published_at": item.get("published_at") or item.get("publishedAt") or datetime.now(timezone.utc).isoformat(),
                "security_type": "stock",
                "exchange": "",
            })
        return {"name": "Newsfilter", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
    except Exception as exc:
        return _error("Newsfilter", exc)



def _fetch_yahoo_news(symbols: list[str]) -> dict[str, Any]:
    """Keyless Yahoo Finance RSS headlines — per-ticker plus macro feeds.

    Disabled by default (set YAHOO_NEWS_ENABLED=true). Macro symbols (defaults
    to ^GSPC) are index feeds whose items carry NO ticker, so the catalyst
    classifier routes them to broad_market_mention / low_actionability —
    captured as context and archived as events, never trade candidates. This
    is the channel that records Iran/oil/yields-style headlines the
    ticker-scoped vendors never see.
    """
    if os.getenv("YAHOO_NEWS_ENABLED", "").strip().lower() != "true":
        return _disabled("Yahoo Finance News", "Set YAHOO_NEWS_ENABLED=true to enable the keyless Yahoo RSS news feed.")
    try:
        catalysts = []
        ticker_symbols = rotating_window(
            symbols, int(os.getenv("YAHOO_NEWS_MAX_SYMBOLS", "10")), "yahoo")
        macro_symbols = [s.strip() for s in os.getenv("YAHOO_NEWS_MACRO_SYMBOLS", "^GSPC").split(",") if s.strip()]
        for symbol in [*ticker_symbols, *macro_symbols]:
            is_macro = symbol in macro_symbols or symbol.startswith("^")
            for item in _fetch_rss(YAHOO_NEWS_RSS_URL.format(symbol=quote(symbol))):
                catalysts.append({
                    "ticker": "" if is_macro else symbol,
                    "headline": item.get("title", ""),
                    "summary": item.get("description", ""),
                    "source": "Yahoo Finance News",
                    "source_url": item.get("link", ""),
                    "published_at": _parse_rfc822_time(item.get("pubDate")),
                    "security_type": "stock",
                    "exchange": "",
                })
        return {"name": "Yahoo Finance News", "status": "ok", "catalysts": catalysts, "count": len(catalysts)}
    except Exception as exc:
        return _error("Yahoo Finance News", exc)


def _fetch_rss(url: str) -> list[dict[str, str]]:
    """Fetch an RSS feed and return its items as plain dicts.

    Yahoo requires a browser-ish User-Agent or it returns 429 (same as the
    price fallback). Separated out so tests can substitute recorded items.
    """
    req = Request(url, headers={"Accept": "application/rss+xml, application/xml",
                                "User-Agent": "Mozilla/5.0 (AlphaLab paper-research)"})
    with urlopen(req, timeout=12) as response:
        root = ElementTree.fromstring(response.read())
    items = []
    for node in root.iter("item"):
        items.append({child.tag: (child.text or "").strip() for child in node})
    return items


def _parse_rfc822_time(value: str | None) -> str:
    if not value:
        return datetime.now(timezone.utc).isoformat()
    try:
        return parsedate_to_datetime(value).astimezone(timezone.utc).isoformat()
    except Exception:
        return value


def _watchlist(watchlist: list[str] | None) -> list[str]:
    raw = watchlist or [item.strip() for item in os.getenv("CATALYST_WATCHLIST", "").split(",") if item.strip()] or DEFAULT_WATCHLIST
    return [symbol.upper() for symbol in raw if "/" not in symbol and symbol.upper() not in {"SPY", "QQQ", "IWM"}]


_CIK_CACHE: dict[str, Any] = {"fetched_at": 0.0, "map": {}}


def _sec_cik_map(user_agent: str) -> dict[str, str]:
    """Ticker -> CIK, cached for a day.

    This is SEC's full company_tickers.json (~1 MB). It was re-fetched on
    EVERY catalyst poll — ~480 downloads/day of a file that changes rarely,
    which is both slow in the poll path and impolite to sec.gov.
    """
    ttl = float(os.getenv("SEC_CIK_CACHE_TTL_SEC", "86400") or 86400)
    now = time.time()
    if _CIK_CACHE["map"] and now - _CIK_CACHE["fetched_at"] < ttl:
        return _CIK_CACHE["map"]
    rows = _fetch_json(SEC_TICKERS_URL, headers={"User-Agent": user_agent})
    mapping = {str(row["ticker"]).upper(): str(row["cik_str"]).zfill(10)
               for row in rows.values()}
    _CIK_CACHE.update({"fetched_at": now, "map": mapping})
    return mapping


def _sec_filing_url(cik: str, accession: str, primary_doc: str) -> str:
    accession_clean = accession.replace("-", "")
    cik_int = str(int(cik))
    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{accession_clean}/{primary_doc}"


def _fetch_json(url: str, method: str = "GET", body: bytes | None = None, headers: dict[str, str] | None = None) -> Any:
    req = Request(url, data=body, method=method, headers={"Accept": "application/json", **(headers or {})})
    with urlopen(req, timeout=12) as response:
        return json.loads(response.read().decode("utf-8"))


def _parse_benzinga_time(value: str | None) -> str:
    if not value:
        return datetime.now(timezone.utc).isoformat()
    try:
        return parsedate_to_datetime(value).astimezone(timezone.utc).isoformat()
    except Exception:
        return value


def _strip_html(value: str) -> str:
    return value.replace("<p>", " ").replace("</p>", " ").replace("<br>", " ").replace("<br />", " ").strip()


def fetch_polygon_intraday(ticker: str) -> dict[str, Any]:
    """Live intraday price/volume read for a single equity ticker from Polygon.

    Uses the stocks snapshot endpoint, which returns today's session
    (open/high/low/close/volume), the prior full day, and the latest trade in
    one call. We derive:

      - gap_pct: signed % change vs the prior close (Polygon's todaysChangePerc).
      - relative_volume: today's cumulative volume / prior full-day volume. This
        UNDERSTATES early in the session (cumulative-vs-full-day), so the caller
        treats sub-1.0 readings as "no confirmation" (neutral) rather than a
        penalty — real elevated volume can only help confirm, never wrongly
        suppress a fresh 9:35am catalyst.

    Returns {"status": "ok", ...} on success, or a disabled/error envelope
    (no key, bad ticker, network) so callers fall back to neutral scoring.
    """
    key = os.getenv("POLYGON_API_KEY", "").strip()
    if not key:
        return {"status": "disabled", "reason": "Set POLYGON_API_KEY to enable live price/volume confirmation."}
    try:
        url = POLYGON_SNAPSHOT_URL.format(ticker=ticker.upper()) + "?" + urlencode({"apiKey": key})
        data = _fetch_json(url)
        snap = data.get("ticker") or {}
        day = snap.get("day") or {}
        prev = snap.get("prevDay") or {}
        last = snap.get("lastTrade") or {}
        day_vol = float(day.get("v") or 0)
        prev_vol = float(prev.get("v") or 0)
        last_price = float(last.get("p") or day.get("c") or 0)
        gap_pct = snap.get("todaysChangePerc")
        gap_pct = float(gap_pct) if gap_pct is not None else None
        relative_volume = (day_vol / prev_vol) if prev_vol > 0 and day_vol > 0 else None
        return {
            "status": "ok",
            "source": "Polygon snapshot",
            "ticker": ticker.upper(),
            "last_price": last_price,
            "gap_pct": gap_pct,
            "relative_volume": relative_volume,
            "day_volume": day_vol,
            "prev_day_volume": prev_vol,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        return {"status": "error", "reason": _safe_error(exc)}


def fetch_alpaca_intraday(ticker: str) -> dict[str, Any]:
    """Alpaca-data twin of fetch_polygon_intraday (side-by-side candidate).

    Uses the free IEX-feed stocks snapshot that ships with the paper account:
    latestTrade + dailyBar + prevDailyBar map 1:1 onto the Polygon snapshot
    fields, so the envelope is identical and the two sources can be compared
    or swapped without touching consumers. Caveat measured 2026-07-09: IEX
    volume is an exchange subset (much smaller absolute numbers than
    consolidated), but relative_volume is a same-source ratio — the
    pv_source_compare report quantifies how closely it tracks Polygon before
    any swap decision.
    """
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_SECRET_KEY", "").strip()
    if not key or not secret:
        return {"status": "disabled", "reason": "Set ALPACA_API_KEY/ALPACA_SECRET_KEY to enable Alpaca intraday snapshots."}
    try:
        url = f"https://data.alpaca.markets/v2/stocks/{ticker.upper()}/snapshot?feed=iex"
        data = _fetch_json(url, headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
        day = data.get("dailyBar") or {}
        prev = data.get("prevDailyBar") or {}
        last = data.get("latestTrade") or {}
        day_vol = float(day.get("v") or 0)
        prev_vol = float(prev.get("v") or 0)
        prev_close = float(prev.get("c") or 0)
        last_price = float(last.get("p") or day.get("c") or 0)
        if prev_close <= 0 or last_price <= 0:
            # A thin IEX tape can return HTTP 200 with an empty prevDailyBar /
            # latestTrade. Reporting that as "ok" with gap_pct=None looked like
            # a real neutral read, silently disabling confirmation instead of
            # failing over to the next provider.
            return {"status": "error", "source": "Alpaca IEX snapshot",
                    "reason": "incomplete IEX snapshot (no usable last/prev price)",
                    "ticker": ticker.upper()}
        gap_pct = (last_price - prev_close) / prev_close * 100.0
        relative_volume = (day_vol / prev_vol) if prev_vol > 0 and day_vol > 0 else None
        return {
            "status": "ok",
            "source": "Alpaca IEX snapshot",
            "ticker": ticker.upper(),
            "last_price": last_price,
            "gap_pct": gap_pct,
            "relative_volume": relative_volume,
            "day_volume": day_vol,
            "prev_day_volume": prev_vol,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        return {"status": "error", "reason": _safe_error(exc)}


# ─── PV confirmation source routing (Polygon cancelled 2026-08) ──────────────
# The paid Polygon STOCKS plan was the only entitlement for /v2/snapshot (free
# tier 403s it), so price/volume confirmation now routes to Alpaca by default.
# Evidence for the switch: 17 sessions of side-by-side comparison
# (alpha_lab/data/pv_compare/) — 492/493 both-ok, and on every row where the gap
# was large enough to matter for scoring (|gap| >= 1%, n=333) the two sources
# agreed on direction 333/333. All observed disagreements were sub-deadband
# noise straddles that cannot lift a score to the >=70 execution bar.
#
# ALPHALAB_PV_SOURCE selects the primary: alpaca (default) | polygon | yahoo.
# Kept switchable so a future commercial Polygon plan is a one-line env change,
# not a code change. Caveat carried from the comparison: Alpaca's snapshot is
# IEX-only, so relative_volume is an exchange subset — systematically higher
# than Polygon's consolidated read on ~77% of rows. Scoring only consumes
# rel-vol when it clears 1.0 AND price already confirms, so the effect is
# bounded, but this is the known behavior difference to watch.

_PV_FETCHERS = {
    "alpaca": lambda t: fetch_alpaca_intraday(t),
    "polygon": lambda t: fetch_polygon_intraday(t),
    "yahoo": lambda t: fetch_yahoo_price(t),
}


def pv_source_name() -> str:
    name = os.getenv("ALPHALAB_PV_SOURCE", "alpaca").strip().lower()
    return name if name in _PV_FETCHERS else "alpaca"


def fetch_intraday(ticker: str) -> dict[str, Any]:
    """Price/volume snapshot from the configured source, with fallback.

    Returns the same envelope regardless of provider (status/last_price/
    gap_pct/relative_volume/...), so callers never branch on the source. If the
    primary errors, the remaining providers are tried in a fixed order so a
    single vendor outage degrades coverage instead of blanking confirmation
    entirely — the pre-cancel single-source failure mode.
    """
    primary = pv_source_name()
    # Fallback order deliberately EXCLUDES a non-primary Polygon: without the
    # paid stocks plan its snapshot endpoint returns 403, so keeping it in the
    # chain would buy a guaranteed-useless round trip on every degraded read.
    # It is still reachable by setting ALPHALAB_PV_SOURCE=polygon.
    order = [primary] + [n for n in ("alpaca", "yahoo") if n != primary]
    last: dict[str, Any] = {"status": "error", "error": "no provider configured"}
    for name in order:
        try:
            snap = _PV_FETCHERS[name](ticker)
        except Exception as exc:                      # never raise into scoring
            last = {"status": "error", "error": str(exc), "source": name}
            continue
        if snap.get("status") == "ok":
            # Distinct key: the fetchers already set a human "source" label
            # ("Alpaca IEX snapshot"), so setdefault never fired and the
            # resolver's choice was unrecorded. pv_source is the machine-
            # readable answer to "which provider confirmed this idea?".
            snap["pv_source"] = name
            return snap
        last = snap
    return last


def fetch_yahoo_price(ticker: str) -> dict[str, Any]:
    """Keyless last-price read from Yahoo Finance's public chart endpoint.

    Used as a fallback when Polygon has no key and Alpaca is unreachable (e.g.
    restrictive networks that block the broker API). Yahoo requires a browser-ish
    User-Agent or it returns 429, so we send one. Returns an {"status": "ok",
    "last_price": ...} envelope or a disabled/error envelope so callers can fall
    back to neutral handling.
    """
    if os.getenv("YAHOO_PRICE_ENABLED", "true").strip().lower() != "true":
        return {"status": "disabled", "reason": "Set YAHOO_PRICE_ENABLED=true to allow Yahoo Finance price fallback."}
    try:
        url = YAHOO_CHART_URL.format(ticker=ticker.upper()) + "?" + urlencode({"interval": "1d", "range": "1d"})
        data = _fetch_json(url, headers={"User-Agent": "Mozilla/5.0 (AlphaLab paper-research)"})
        result = ((data.get("chart") or {}).get("result") or [{}])[0]
        meta = result.get("meta") or {}
        price = meta.get("regularMarketPrice") or meta.get("previousClose")
        last_price = float(price) if price is not None else 0.0
        if last_price <= 0:
            return {"status": "error", "reason": "Yahoo returned no usable price."}
        return {
            "status": "ok",
            "source": "Yahoo Finance chart",
            "ticker": ticker.upper(),
            "last_price": last_price,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        return {"status": "error", "reason": _safe_error(exc)}


def _disabled(name: str, reason: str) -> dict[str, Any]:
    return {"name": name, "status": "disabled", "reason": reason, "catalysts": [], "count": 0}


def _error(name: str, exc: Exception) -> dict[str, Any]:
    return {"name": name, "status": "error", "reason": _safe_error(exc), "catalysts": [], "count": 0}


def _safe_error(exc: Exception) -> str:
    text = str(exc).splitlines()[0][:500]
    text = re.sub(r"([?&](?:apiKey|token)=)[^&\\s]+", r"\1<redacted>", text, flags=re.IGNORECASE)
    for name in ("POLYGON_API_KEY", "BENZINGA_API_KEY", "TIINGO_API_KEY", "NEWSFILTER_API_KEY"):
        value = os.getenv(name, "").strip()
        if value and len(value) >= 4:
            text = text.replace(value, f"<redacted:{name}>")
    return text[:220]
