from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .models import RiskConfig


class ConfigError(ValueError):
    pass


def load_config(path: str | Path, profile: str = "default") -> RiskConfig:
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"config file is required and was not found: {config_path}")

    data = json.loads(config_path.read_text(encoding="utf-8"))
    data = _apply_profile(data, profile)
    required = [
        "min_confidence",
        "max_position_size_usd",
        "max_equity_pct_per_trade",
        "max_trades_per_day",
        "max_open_positions",
        "approved_tickers",
        "stop_loss_pct",
        "take_profit_pct",
        "max_daily_drawdown_pct",
    ]
    missing = [field for field in required if field not in data]
    if missing:
        raise ConfigError(f"config missing required fields: {', '.join(missing)}")

    approved = {str(ticker).upper().strip() for ticker in data["approved_tickers"]}
    approved.discard("")
    if not approved:
        raise ConfigError("approved_tickers must contain at least one ticker")

    config = RiskConfig(
        min_confidence=_positive_float(data, "min_confidence"),
        max_position_size_usd=_positive_float(data, "max_position_size_usd"),
        max_equity_pct_per_trade=_positive_float(data, "max_equity_pct_per_trade"),
        max_trades_per_day=_positive_int(data, "max_trades_per_day"),
        max_open_positions=_positive_int(data, "max_open_positions"),
        approved_tickers=approved,
        stop_loss_pct=_positive_float(data, "stop_loss_pct"),
        take_profit_pct=_positive_float(data, "take_profit_pct"),
        max_daily_drawdown_pct=_positive_float(data, "max_daily_drawdown_pct"),
        allow_short=bool(data.get("allow_short", False)),
        use_bracket_orders=bool(data.get("use_bracket_orders", False)),
        # Optional, and only ever an extra stop: it cannot widen the
        # percentage stop above, which is still required and still checked.
        max_daily_loss_usd=(
            _positive_float(data, "max_daily_loss_usd") if "max_daily_loss_usd" in data else None
        ),
    )

    if config.min_confidence > 1:
        raise ConfigError("min_confidence must be between 0 and 1")
    if config.max_equity_pct_per_trade > 0.10:
        raise ConfigError("max_equity_pct_per_trade must be 0.10 or lower")
    if config.stop_loss_pct > 0.20:
        raise ConfigError("stop_loss_pct must be 0.20 or lower")
    if config.max_daily_drawdown_pct > 0.20:
        raise ConfigError("max_daily_drawdown_pct must be 0.20 or lower")
    # A dollar stop that is not a real number would compare false forever and
    # so never stop anything; refuse it instead of trading without the stop.
    if config.max_daily_loss_usd is not None and not math.isfinite(config.max_daily_loss_usd):
        raise ConfigError("max_daily_loss_usd must be a finite number")

    return config


# Profiles are layered overlays on the base risk limits, applied left to
# right. "default" and "crypto" are the standing profiles. The "learning*"
# profiles exist only while the operator has switched learning mode on
# (docs/LEARNING_MODE.md): they trade more names, more often, at a smaller size
# per trade. Every profile still passes through the same validators above, so
# no overlay can exceed the ceilings they enforce: at most 10% of equity per
# trade, a stop no wider than 20%, a daily drawdown stop no looser than 20%.
# The dollar size per trade has no ceiling in code; it is whatever the config
# file says. A learning profile must also carry a dollar stop for the day
# (max_daily_loss_usd), because it trades far more often than the standing
# profiles and the percentage stop alone allows a large loss in dollars.
PROFILE_LAYERS: dict[str, tuple[tuple[str, ...], ...]] = {
    "default": (),
    "crypto": (("crypto_risk",),),
    "learning": (("learning", "risk"),),
    "learning_crypto": (("crypto_risk",), ("learning", "crypto_risk")),
    "learning_option": (("learning", "risk"), ("learning", "option_risk")),
}


def _apply_profile(data: dict[str, Any], profile: str) -> dict[str, Any]:
    if profile not in PROFILE_LAYERS:
        raise ConfigError(f"profile must be one of: {', '.join(sorted(PROFILE_LAYERS))}")
    merged = dict(data)
    for path in PROFILE_LAYERS[profile]:
        layer: Any = data
        for key in path:
            layer = layer.get(key) if isinstance(layer, dict) else None
        if path[0] == "learning":
            # Fail closed: a learning profile whose limits are missing,
            # misspelled or empty must not silently trade under the standing
            # limits (a larger size) while the learning rules are in force.
            if not (isinstance(layer, dict) and layer):
                raise ConfigError(
                    f"learning profile '{profile}' requested but config has no usable '{'.'.join(path)}' block"
                )
            # Same reason, one level down: every learning block must state its
            # own dollar cap, so a misspelled key cannot inherit the standing one.
            if "max_position_size_usd" not in layer:
                raise ConfigError(f"'{'.'.join(path)}' must set max_position_size_usd")
        if isinstance(layer, dict):
            merged.update(layer)
    # Fail closed, same reason as above: a learning profile with the dollar
    # day stop missing or misspelled must not trade under the percentage stop
    # alone.
    if profile.startswith("learning") and "max_daily_loss_usd" not in merged:
        raise ConfigError(f"learning profile '{profile}' must set max_daily_loss_usd")
    return merged


def _positive_float(data: dict[str, Any], field: str) -> float:
    try:
        value = float(data[field])
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field} must be a number") from exc
    if value <= 0:
        raise ConfigError(f"{field} must be greater than 0")
    return value


def _positive_int(data: dict[str, Any], field: str) -> int:
    try:
        value = int(data[field])
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field} must be an integer") from exc
    if value <= 0:
        raise ConfigError(f"{field} must be greater than 0")
    return value
