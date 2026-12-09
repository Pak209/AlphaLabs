# research/strategy_lab — offline backtests for new strategies (Class D)

The telemetry framework in `research/` asks "is the pipeline's scoring any
good?" from decisions production already made. The strategy lab asks the
earlier question: **"would this strategy have made money at all?"**, from
public price history, before anything is wired into the pipeline.

It is offline and read-only by construction: stdlib only, no runtime imports
(the import-boundary suite covers it), no production database, no broker, no
orders. A result here is evidence for a human decision, never a change.

## What is here

```
strategy_lab/
  pricing.py            # European call price, delta, strike solvers (Black-76)
  series.py             # CSV loaders (FRED / Stooq / Cboe layouts), alignment, fingerprint
  long_call.py          # scheduled long-call backtest → one Trade per entry
  report.py             # metric battery (Wilson / mean intervals from research.metrics)
  run_strategy.py       # spec → validation report (md + json)
  fetch_public_data.py  # public S&P 500 + VIX daily closes → market_cache/ (gitignored)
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

## What is modeled and what is not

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
