"""Learning mode: one operator switch that lets the paper account trade widely.

Why it exists. The standing pipeline only sends a paper order when an idea
clears every gate at once (radar floor, confidence, price/volume confirmation,
alpha composite >= 70, human approval for options). That is the right bar for
a strategy that has earned trust. It is the wrong bar for finding out which
strategies deserve trust, because almost nothing trades and so almost nothing
is measured.

``ALPHALAB_LEARNING_MODE=on`` (default ``off``) turns the paper account into a
measuring instrument instead:

* more ideas reach the decision engine (a lower radar floor),
* the decision engine uses the ``learning*`` risk profiles (more names, more
  trades a day, a smaller size per trade),
* the alpha gate and the human-approval step are recorded but not enforced,
* the 24/7 crypto scanner places paper orders instead of only simulating,
* each accepted directional equity idea also gets a one-contract option trade,
* every position is closed by a stop, a target or a time limit, so every trade
  ends with a measured result.

What it never changes: orders still go only to the Alpaca paper endpoint (the
client refuses any other host), a real order follows the learning rules only
while both scheduler arming switches are set (otherwise the standing gates
apply to it), rejected or expired ideas still never execute, and the daily
drawdown stop, the per-trade size cap, the open-position cap and the daily
trade cap all still bind. With the switch off, nothing in this module has any
effect.

Loss caps. The learning profiles also carry a dollar stop for the day
(``max_daily_loss_usd``): once the account is down that much since the last
close, no new learning trade is opened until the next session, while the exits
keep running. One option contract may cost at most the ``option_risk`` dollar
cap, which is also the most that trade can lose.

``ALPHALAB_LEARNING_MODE=wind_down`` stops new learning trades and keeps the
learning exits running, so open positions (option contracts included) are
closed by their stops, targets and time limits instead of being left alone.

This module only answers questions ("is the mode on?", "which limits apply?").
It places no orders and reads no market data.
"""
from __future__ import annotations

import json
import math
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

LEARNING_ENV = "ALPHALAB_LEARNING_MODE"
_ON_VALUES = {"on", "true", "1", "yes"}
_WIND_DOWN_VALUES = {"wind_down", "wind-down", "winddown"}

# The values the mode uses when the config file's "learning" block leaves a
# setting out. They are deliberately the same numbers the shipped config
# carries, so reading this file tells you what the mode does.
DEFAULTS: dict[str, Any] = {
    "max_holding_days": 7,
    "crypto_max_holding_days": 3,
    "radar": {"min_catalyst_score": 50, "min_confidence": 0.60, "min_actionability": 2.0},
    "options": {
        "stop_loss_pct": 0.30,
        "take_profit_pct": 1.00,
        "max_holding_days": 7,
        "close_at_dte": 2,
        "styles": [
            {"name": "atm_1_to_2_weeks", "min_dte": 7, "max_dte": 14, "otm_pct": 0.0},
        ],
    },
}


def mode() -> str:
    """``on``, ``wind_down`` or ``off``. Anything unrecognised is ``off``."""
    value = os.getenv(LEARNING_ENV, "off").strip().lower()
    if value in _ON_VALUES:
        return "on"
    if value in _WIND_DOWN_VALUES:
        return "wind_down"
    return "off"


def learning_mode() -> bool:
    """True when the operator has switched learning mode on."""
    return mode() == "on"


def exits_active() -> bool:
    """True when the learning exits run: the mode is on, or winding down."""
    return mode() in {"on", "wind_down"}


def paper_armed() -> bool:
    """True when both scheduler arming switches allow automated paper orders."""
    return (
        os.getenv("ALPHALAB_SCHEDULER_MODE", "dry_run").strip().lower() == "paper"
        and os.getenv("ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES", "").strip().lower() == "true"
    )


def applies(dry_run: bool) -> bool:
    """True when the learning rules govern this decision.

    A preview (dry run) follows the mode, so the operator can see what the
    learning rules would do before arming. A real paper order follows the
    mode only while both arming switches are set. Without them, an order
    placed by hand from the dashboard meets the standing gates exactly as it
    would with the mode off.
    """
    return learning_mode() and (bool(dry_run) or paper_armed())


def feature_enabled(name: str) -> bool:
    """A part of learning mode, on with the mode unless switched off by name.

    ``name`` is ``options`` or ``crypto``. ``ALPHALAB_LEARNING_OPTIONS`` (or
    ``ALPHALAB_LEARNING_CRYPTO``) set to anything other than an on-word keeps
    that part out while the rest of the mode runs; a typo therefore switches
    the part off, never on.
    """
    if not learning_mode():
        return False
    return os.getenv(f"ALPHALAB_LEARNING_{name.upper()}", "on").strip().lower() in _ON_VALUES


def risk_profile(asset_type: str, dry_run: bool = True) -> str:
    """The risk-config profile the decision engine should load for an asset type."""
    kind = str(asset_type or "equity").lower()
    if not applies(dry_run):
        return "crypto" if kind == "crypto" else "default"
    return {"crypto": "learning_crypto", "option": "learning_option"}.get(kind, "learning")


def _number(value: Any, fallback: float, *, above_zero: bool = False) -> float:
    """A usable number from the config, or the fallback when the value is not one.

    Usable means a finite number that is not negative, and above zero where
    zero would be harmful (a stop distance of 0 would close every position at
    or below its entry on the next pass).
    """
    if isinstance(value, bool):
        return float(fallback)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(fallback)
    if not math.isfinite(number) or number < 0 or (above_zero and number == 0):
        return float(fallback)
    return number


def settings(config_path: str | Path) -> dict[str, Any]:
    """The config file's ``learning`` block, with ``DEFAULTS`` filled in.

    Every number is checked here. A missing, non-numeric or negative value
    falls back to its default, so a typo in the config cannot make the exit
    pass raise on every run and stop all exits with it.
    """
    try:
        block = json.loads(Path(config_path).read_text(encoding="utf-8")).get("learning") or {}
    except (OSError, ValueError):
        block = {}
    if not isinstance(block, dict):
        block = {}
    merged: dict[str, Any] = {**DEFAULTS, **block}
    for key in ("max_holding_days", "crypto_max_holding_days"):
        merged[key] = _number(merged.get(key), DEFAULTS[key])
    for key in ("radar", "options"):
        merged[key] = {**DEFAULTS[key], **(block.get(key) if isinstance(block.get(key), dict) else {})}
    for key, fallback in DEFAULTS["radar"].items():
        merged["radar"][key] = _number(merged["radar"].get(key), fallback)
    for key in ("stop_loss_pct", "take_profit_pct"):
        merged["options"][key] = _number(merged["options"].get(key), DEFAULTS["options"][key], above_zero=True)
    for key in ("max_holding_days", "close_at_dte"):
        merged["options"][key] = _number(merged["options"].get(key), DEFAULTS["options"][key])
    configured = merged["options"].get("styles")
    styles = []
    for style in configured if isinstance(configured, list) else []:
        if not isinstance(style, dict) or not style.get("name"):
            continue
        min_dte = int(_number(style.get("min_dte"), 7))
        max_dte = int(_number(style.get("max_dte"), 14))
        styles.append({
            "name": str(style["name"]),
            "min_dte": min_dte,
            "max_dte": max(min_dte, max_dte),
            "otm_pct": _number(style.get("otm_pct"), 0.0),
        })
    merged["options"]["styles"] = styles or [dict(s) for s in DEFAULTS["options"]["styles"]]
    return merged


def option_style_for(idea_id: int, config_path: str | Path) -> dict[str, Any]:
    """Which option style an idea's paired contract uses.

    Styles rotate by idea number, so each style gets a like-for-like share of
    the same stream of ideas and their results can be compared directly.
    """
    styles = settings(config_path)["options"]["styles"]
    return dict(styles[int(idea_id) % len(styles)])


def is_learning_candidate(row: dict[str, Any], radar: dict[str, Any]) -> bool:
    """True when a scored catalyst is worth a small learning-mode trade.

    Same shape as the radar's standing trade-candidate rule (a directional,
    company-specific catalyst) with lower floors, so the account also measures
    the ideas the standing rule turns away.
    """
    return (
        row.get("category") == "direct_company_catalyst"
        and row.get("bias") in {"bullish", "bearish"}
        and float(row.get("catalyst_score") or 0) >= float(radar["min_catalyst_score"])
        and float(row.get("confidence") or 0) >= float(radar["min_confidence"])
        and float(row.get("actionability_score") or 0) >= float(radar["min_actionability"])
    )


def option_expiry(symbol: str) -> date | None:
    """Expiry date encoded in an OCC option symbol (root + YYMMDD + C/P + strike)."""
    text = str(symbol or "").strip().upper()
    if len(text) < 16 or text[-9] not in {"C", "P"}:
        return None
    digits = text[-15:-9]
    if not digits.isdigit():
        return None
    try:
        return date(2000 + int(digits[:2]), int(digits[2:4]), int(digits[4:6]))
    except ValueError:
        return None


def trading_days_until(expiry: date, today: date) -> int:
    """Weekdays from today up to and including the expiry (0 on expiry day).

    Weekends are not counted, so a contract expiring on Monday has one trading
    day left on the Friday before, not three. Market holidays are not known
    here and count as trading days, which errs toward closing a day early.
    """
    if expiry <= today:
        return 0
    days, cursor = 0, today
    while cursor < expiry:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            days += 1
    return days


def status(config_path: str | Path = "alpha_lab/config.example.json") -> dict[str, Any]:
    """Read-only summary for the status command and the System Controls page."""
    current = mode()
    on = current == "on"
    armed = paper_armed()
    if current == "wind_down":
        summary = ("winding down: no new learning trades; open positions are closed by their exits"
                   if armed else
                   "winding down but not armed: exits are previewed only, nothing is closed")
    elif not on:
        summary = "off: standing gates apply"
    elif armed:
        summary = "on and armed: paper account trades widely at small size"
    else:
        summary = ("on but not armed: the scheduler places no orders and previews use the "
                   "learning limits; an order placed by hand meets the standing gates")
    cfg = settings(config_path)
    return {
        "learning_mode": on,
        "mode": current,
        "paper_armed": armed,
        "places_orders": on and armed,
        "exits_active": exits_active(),
        "options": feature_enabled("options"),
        "crypto": feature_enabled("crypto"),
        "summary": summary,
        "max_holding_days": cfg["max_holding_days"],
        "crypto_max_holding_days": cfg["crypto_max_holding_days"],
        "option_styles": [style["name"] for style in cfg["options"]["styles"]],
        "loss_caps": _loss_caps(cfg),
    }


def _loss_caps(cfg: dict[str, Any]) -> dict[str, Any]:
    """The three numbers that bound a learning-mode loss, as the config states them.

    Display only. The decision engine reads the same values through
    ``paper_trader.config.load_config``, which validates them; a value that is
    absent here shows as ``None`` instead of raising.
    """
    def stated(block: str, key: str) -> Any:
        section = cfg.get(block)
        return section.get(key) if isinstance(section, dict) else None

    return {
        "max_daily_loss_usd": stated("risk", "max_daily_loss_usd"),
        "option_max_cost_usd": stated("option_risk", "max_position_size_usd"),
        "option_stop_loss_pct": cfg["options"]["stop_loss_pct"],
    }


def main() -> int:
    """Print the learning-mode status as JSON (reads .env; changes nothing)."""
    from .env import load_dotenv

    load_dotenv()
    print(json.dumps(status(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
