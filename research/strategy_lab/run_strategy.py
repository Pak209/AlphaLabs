"""Run a strategy-lab spec → validation report (markdown + json).

    python3 -m research.strategy_lab.run_strategy \\
        research/experiments/EXP-0002-spy-short-dated-otm-calls.json \\
        --underlying research/strategy_lab/market_cache/spx.csv \\
        --vol research/strategy_lab/market_cache/vix.csv

Reads two CSV files, writes two report files. No network, no database, no
runtime imports. Verdicts match the telemetry runner: INSUFFICIENT_DATA or
READY_FOR_REVIEW. The decision rule in the spec is applied by a human.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from research.strategy_lab import report as report_mod
from research.strategy_lab.long_call import LongCallConfig, non_overlapping, run_long_call
from research.strategy_lab.series import Bar, align, fingerprint, load_series

DEFAULT_OUT_DIR = Path(__file__).resolve().parents[1] / "validation"
REQUIRED_SPEC_FIELDS = ("id", "title", "class", "status", "hypothesis", "decision_rule",
                        "sample_gates", "strategy")


def load_spec(path: Path) -> dict[str, Any]:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = [f for f in REQUIRED_SPEC_FIELDS if f not in spec]
    if missing:
        raise ValueError(f"spec {Path(path).name} is missing required fields: {missing}")
    strategy = spec["strategy"]
    if strategy.get("kind") != "long_call":
        raise ValueError(f"unknown strategy kind: {strategy.get('kind')!r}")
    names = [v.get("name") for v in strategy.get("variants", [])]
    if not names or len(set(names)) != len(names) or None in names:
        raise ValueError("strategy.variants need unique names")
    if strategy.get("primary") not in names:
        raise ValueError("strategy.primary must name one of the variants")
    return spec


def build_config(base: dict[str, Any], variant: dict[str, Any], bars: list[Bar]) -> LongCallConfig:
    """Merge base + variant. ``target_premium_ref_dollars`` (a premium in today's
    ETF dollars) becomes a fraction of spot using the last close in the data."""
    merged = {**base, **variant}
    ref_dollars = merged.pop("target_premium_ref_dollars", None)
    if ref_dollars is not None:
        scale = merged.get("price_scale", LongCallConfig.price_scale)
        merged["target_premium_pct"] = ref_dollars / (bars[-1].close * scale)
    return LongCallConfig(**merged)


def _code_version() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=5, cwd=Path(__file__).resolve().parent)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def run(spec_path: Path, underlying_csv: Path, vol_csv: Path, out_dir: Path | None = None,
        since: date | None = None, write: bool = True) -> dict[str, Any]:
    spec = load_spec(spec_path)
    bars = align(load_series(underlying_csv), load_series(vol_csv))
    if since:
        bars = [b for b in bars if b.day >= since]
    if len(bars) < 2:
        raise ValueError("no overlapping sessions between the two series")
    strategy = spec["strategy"]

    variants = []
    for variant in strategy["variants"]:
        cfg = build_config(strategy.get("base", {}), variant, bars)
        trades, skipped = run_long_call(bars, cfg)
        variants.append({
            "name": cfg.name,
            "config": {k: v for k, v in cfg.__dict__.items() if v is not None},
            "skipped_entries": skipped,
            "all_entries": report_mod.summarize(trades),
            "non_overlapping": report_mod.summarize(non_overlapping(trades)),
        })

    primary = next(v for v in variants if v["name"] == strategy["primary"])["non_overlapping"]
    required = spec["sample_gates"]
    gates = {
        "min_nonoverlapping_trades": {
            "observed": primary.get("n", 0),
            "required": required.get("min_nonoverlapping_trades", 0)},
        "min_calendar_years": {
            "observed": primary.get("calendar_years", 0),
            "required": required.get("min_calendar_years", 0)},
    }
    for gate in gates.values():
        gate["passed"] = gate["observed"] >= gate["required"]

    result = {
        "spec": {k: spec[k] for k in ("id", "title", "class", "status", "hypothesis",
                                      "decision_rule")},
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_version": _code_version(),
        "dataset": {"first_day": bars[0].day.isoformat(), "last_day": bars[-1].day.isoformat(),
                    "sessions": len(bars), "fingerprint": fingerprint(bars),
                    "underlying_csv": Path(underlying_csv).name, "vol_csv": Path(vol_csv).name},
        "primary": strategy["primary"],
        "sample_gates": gates,
        "verdict": ("READY_FOR_REVIEW" if all(g["passed"] for g in gates.values())
                    else "INSUFFICIENT_DATA"),
        "variants": variants,
    }
    if write:
        out = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stem = out / f"{spec['id']}-{stamp}"
        stem.with_suffix(".json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        stem.with_suffix(".md").write_text(report_mod.render_markdown(result), encoding="utf-8")
        result["report_paths"] = [str(stem.with_suffix(".md")), str(stem.with_suffix(".json"))]
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("spec", type=Path)
    parser.add_argument("--underlying", type=Path, required=True, help="daily closes CSV")
    parser.add_argument("--vol", type=Path, required=True, help="volatility index CSV")
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--since", type=date.fromisoformat, default=None)
    args = parser.parse_args(argv)
    result = run(args.spec, args.underlying, args.vol, args.out_dir, args.since)
    print(f"{result['spec']['id']}: {result['verdict']}")
    for path in result.get("report_paths", []):
        print(f"  {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
