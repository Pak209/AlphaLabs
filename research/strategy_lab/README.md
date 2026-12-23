# research/strategy_lab — offline backtests for new strategies (Class D)

The telemetry framework in `research/` asks "is the pipeline's scoring any
good?" from decisions production already made. The strategy lab asks the
earlier question: **"would this strategy have made money at all?"**, from
public price history, before anything is wired into the pipeline.

It is offline and read-only by construction: stdlib only, no runtime imports
(the import-boundary suite covers it), no production database, no broker, no
orders. A result here is evidence for a human decision, never a change.

One script is not offline: `fetch_intraday_bars.py` downloads price bars with
the account's market-data keys. It sends GET requests to the market-data host
only and has no way to place an order. Because it uses a credential, running
it needs a human's go-ahead each time (see Escalation below).

## What is here

```
strategy_lab/
  pricing.py            # European call price, delta, strike solvers (Black-76)
  series.py             # CSV loaders (FRED / Stooq / Cboe layouts), alignment, fingerprint
  long_call.py          # scheduled long-call backtest → one Trade per entry
  report.py             # metric battery (Wilson / mean intervals from research.metrics)
  run_strategy.py       # spec → validation report (md + json)
  fetch_public_data.py  # public S&P 500 + VIX daily closes → market_cache/ (gitignored)
  intraday.py           # 5-minute bar loader, regular New York session, fingerprint
  opening_range.py      # opening-range breakout → at most one trade a day
  overfit.py            # three "is the best result just luck?" checks
  run_orb.py            # opening-range spec → report; keeps a locked window closed
  fetch_intraday_bars.py  # 5-minute bars → market_cache/intraday/ (needs data keys)
  findings/             # committed evidence packs (public data only)
```

## Run an experiment

```bash
# 1. Public daily closes (no keys; re-fetchable; not committed)
.venv/bin/python3 -m research.strategy_lab.fetch_public_data

# 2. Run the pre-registered spec
.venv/bin/python3 -m research.strategy_lab.run_strategy \
    research/experiments/EXP-0002-spy-short-dated-otm-calls.json \
    --underlying research/strategy_lab/market_cache/spx.csv \
    --vol research/strategy_lab/market_cache/vix.csv

# 3. Tests (synthetic series; no network)
.venv/bin/python3 -m pytest research/tests/test_strategy_lab.py -q
```

Reports land in `research/validation/EXP-NNNN-<utc-stamp>.{md,json}`. Verdicts
are the telemetry runner's: `INSUFFICIENT_DATA` or `READY_FOR_REVIEW`. The
spec's decision rule is applied by a human and recorded in the handoff log.

## Opening-range breakout (EXP-0003)

The rule: mark the high and low of the first 15, 30 or 60 minutes, then trade
the first move one cent beyond that range. The stop is on the other side of
the range. The trade is closed at a target, at the stop, or at 15:55 New York
time. One trade a day at most, no leverage.

The method is the point. The settings are chosen on 2023-24 only. 2025-26
stays locked until that choice is fixed, and is then read once.

```bash
# 1. Five-minute bars for QQQ, SPY and GLD (needs the market-data keys in the
#    environment; ask a human first)
.venv/bin/python3 -m research.strategy_lab.fetch_intraday_bars --symbols QQQ SPY GLD

# 2. Tuning window only. Check the data lines and the sample gates.
.venv/bin/python3 -m research.strategy_lab.run_orb \
    research/experiments/EXP-0003-opening-range-breakout.json \
    --bars-dir research/strategy_lab/market_cache/intraday

# 3. Open the locked window. Do this once.
.venv/bin/python3 -m research.strategy_lab.run_orb \
    research/experiments/EXP-0003-opening-range-breakout.json \
    --bars-dir research/strategy_lab/market_cache/intraday --unlock-test

# Tests (synthetic bars; no network)
.venv/bin/python3 -m pytest research/tests/test_opening_range.py -q
```

Without `--unlock-test` the bars after the tuning window are dropped as they
are loaded, so no part of the run can see them. Verdicts are `TRAIN_ONLY`,
`READY_FOR_REVIEW` or `INSUFFICIENT_DATA`.

What the report shows for each symbol:

- every variant on the tuning window, and which one has the best Sharpe ratio;
- three checks of whether that best result is more than luck:
  probability of backtest overfitting (passes at 5% or less), a reality check
  against holding cash (passes under p = 0.05) and the deflated Sharpe ratio
  (passes at 0.95 or more);
- with the locked window open: the chosen variant on unseen data, how many of
  the other variants beat it there, the same variant at three times the cost,
  and the three inputs to the decision rule.

What is recorded and what is assumed:

- **Prices: recorded.** Five-minute bars from the market-data feed named in
  `SOURCES.json`. The single-exchange feed (`iex`) sees a small share of
  trades, so its highs and lows can differ from the full market by a few
  cents; prefer `sip`.
- **Fills: assumed.** Entries and stops fill at the level, or at the bar's
  open when price gaps past it, plus slippage. A real stop order can fill
  worse in a fast market.
- **Order of prices inside a bar: unknown.** Every case that depends on it is
  counted against the strategy (see `opening_range.py`).
- **No leverage.** Futures, margin and leveraged funds multiply the losses
  shown here as much as the gains, and add ways to lose more than the stake.

A new idea for settings is a new experiment with its own spec. Once the locked
window has been read, it is no longer unseen data for anything tried after.

The fetcher also takes `--symbols-file` (one symbol per line), `--min-sessions`,
`--skip-failures` (record a symbol that cannot be fetched and carry on) and
`--adjustment`. Use `raw` (the default) for work inside one day and `all` for
returns across days, and keep the two in separate directories: the file name
does not say which it is. `research/README.md` shows the EXP-0004 commands.

## What is modeled and what is not (long calls, EXP-0002)

- **Entry price: modeled.** Implied vol = volatility index x `iv_multiplier`.
  This decides which strike a given premium buys, and it is the main source
  of error. Every spec must run a band of multipliers, and the decision rule
  must hold across the band.
- **Payoff at expiry: not modeled.** It is the underlying close minus the
  strike. Win and loss counts are as real as the strike placement.
- **Marks before expiry: modeled, rougher.** Profit-target exits and
  "touched 5x" figures are indicative.
- **Costs:** half-spread on the way in and out, plus a per-contract fee.
- **Underlying:** S&P 500 index x 0.1 as a stand-in for SPY (no dividends).

Average returns from modeled prices are never quoted as performance. The
next rung is always the same result on recorded option quotes.

## Writing a spec

Copy `EXP-0002`. A strategy spec is a normal registry spec (same required
fields, same pre-registration rules) plus:

- `runner`: `research.strategy_lab.run_strategy`
- `strategy.kind`: `long_call`
- `strategy.base`: shared settings; `strategy.variants`: named overrides
- one selector per variant: `target_premium_ref_dollars` (a premium in today's
  ETF dollars, scaled through history as a fraction of spot),
  `target_premium_pct`, `target_delta`, or `otm_pct`
- `strategy.primary`: the variant the sample gates read
- `strategy.decision_band`: the variants the decision rule must hold across

Register the spec and its decision rule **before** running it. Every variant
you add is another chance to be fooled: list them all up front, and treat
anything outside the decision band as exploratory.

## How a strategy gets from here to paper

Same ladder as `docs/RESEARCH_WORKFLOW.md` §6, with one extra rung for
modeled prices:

| Stage | What it takes | Gate |
|---|---|---|
| P0 registered | Spec merged before any run | none |
| P1 offline | Decision rule holds across the band on public history | none |
| P1b recorded quotes | Same result on recorded option quotes | none |
| P2 shadow | Advisory records only, >= 5 sessions, effect keeps >= 50% | **human** |
| P3 approved | One change, tests, rollback trigger | **human** |
| P4 monitored | Five sessions of deltas, auto-revert rules | **human** |

Option orders require human approval at every stage
(`ALPHALAB_REQUIRE_OPTION_APPROVAL`). Nothing in this package arms paper
mode, touches `.env`, launchd, or the scheduler. Live trading is out of scope
and stays behind the `MODE=live` + `ALLOW_LIVE=true` interlock.

## Execution package: what an implementer does next

**Goal.** Turn the strategy lab into the front of the Class D lane: every
strategy idea is tested here first, confirmed on recorded quotes second, and
only then proposed for shadow. **Non-goals:** changing gates, thresholds, the
options selector, approval flow, or anything in `alpha_lab/` or
`paper_trader/`.

| # | Task | Acceptance check | Gate |
|---|---|---|---|
| 1 | On the runner, report runtime state with `./ops status`, `./ops scheduler-status`, `./ops paper-validation-status` | Handoff entry states whether the scheduler is running and how many paper trades exist | none (read-only) |
| 2 | Re-run `EXP-0002` on the runner | Fingerprint and headline table match `findings/EXP-0002-2026-12-09.md` for the shared window | none |
| 3 | Recorded-quote loader: daily option bars for the chosen contract from the data provider the runner already uses, cached under `market_cache/`; register `EXP-0003` (same structure, recorded prices) before running | >= 100 recorded entries; report shows recorded premium / modeled premium, which calibrates `iv_multiplier` | none |
| 4 | Signal-conditioned variants: each is a new pre-registered spec with `EXP-0002` as baseline, a train window ending 2022-12-31 and a test window after it, run once | Each report states how many variants were tried against the train window | none |
| 5 | Shadow proposal for any variant that clears P1 and P1b | Evidence pack in the handoff log; explicit approval recorded | **human** |
| 6 | Paper stage through the existing approval-gated option path | Arming PR approved; five sessions watched | **human** |

**Validation.** `pytest research/tests alpha_lab/tests/test_import_boundaries.py -q`
passes; reports carry the dataset fingerprint and code version.

**Escalation.** If a task seems to need a runtime change, a gate change, or a
credential, stop and write a handoff entry. Never route around a gate.

**What breaks first on a weaker model, and the defence.** (1) Quietly adding
variants after seeing results: the registry is append-only and the spec lists
every variant up front. (2) Quoting modeled averages as performance: the
report header says not to, and the decision rule requires the full band.
(3) Reading future bars: `test_contract_selection_never_reads_later_bars`.
