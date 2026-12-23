# research/ — offline quantitative research framework

Read-only analysis of the decision telemetry production already collects.
The workflow, promotion ladder, and governance live in
[docs/RESEARCH_WORKFLOW.md](../docs/RESEARCH_WORKFLOW.md); threshold-tuning
rules live in [docs/CALIBRATION_PLAN.md](../docs/CALIBRATION_PLAN.md). This
package never creates ideas, decisions, orders, or trades — every database
connection is opened in SQLite read-only mode and a write through it raises.

## Layout

```
research/
  telemetry.py        # read-only loaders → analysis frames
  metrics.py          # standard metric battery (stdlib only)
  run_experiment.py   # spec runner → validation report (md + json)
  experiments/        # pre-registered specs + registry index (README.md)
  validation/         # generated reports (gitignored except SAMPLE-*)
  tests/              # synthetic-fixture test suite
```

## Frames

- **`idea_outcomes`** — one row per `alpha_ideas` row joined to its
  `signal_evaluations` labels. Includes rejected ideas (they keep their
  evaluations), with direction-signed labels:
  `signed_move_pct`, `excess_move_pct` (signed move minus signed benchmark),
  `hit` (excess > 0), plus `session`, `grade`, `evaluated`.
- **`decision_outcomes`** — one row per *structured* `execution_audit`
  attempt (rows carrying `_gates`), with per-gate observed/threshold/near-miss
  detail, `first_failed_gate`, `accepted`, and the same outcome labels joined
  via `idea_id`. Legacy free-text rows are excluded by design.

## Running an experiment

```bash
# 1. Register a spec (copy the template, take the next EXP id, fill EVERY
#    field before looking at outcomes, add it to experiments/README.md)
cp research/experiments/TEMPLATE.json research/experiments/EXP-0002-my-question.json

# 2. Run it (read-only; production DB path resolves like the app does,
#    or pass --db explicitly)
.venv/bin/python3 -m research.run_experiment \
    research/experiments/EXP-0002-my-question.json

# 3. Read the verdict
#    INSUFFICIENT_DATA  → a sample gate failed; collect more sessions, done.
#    READY_FOR_REVIEW   → apply the spec's pre-registered decision rule and
#                         the promotion criteria (RESEARCH_WORKFLOW §6).
```

Reports land in `research/validation/EXP-NNNN-<utc-stamp>.{md,json}`.
Reports generated from the production database are operational data and stay
out of git; `SAMPLE-EXP-0000.*` (fabricated fixture data) shows the format.

## Analyses available in specs

`summary` · `threshold_step` (with `proposed_thresholds` simulated pass
rates) · `buckets` (lift + Spearman) · `calibration` ·
`session_stability` · `regret` (requires a `gate` name; uses first-failed
attribution against the decision frame).

## The alpha-score test (EXP-0004)

Does the alpha score say anything about what a stock does next? The outcome
labels in the database cannot answer that (no fixed horizon, no market
adjustment), so `research.run_score_test` measures each scored idea itself:

- **Who:** every stock idea with a direction whose first decision recorded an
  alpha score, traded or not (`telemetry.load_scored_decisions`). One
  observation per stock, entry day and direction.
- **Result:** in at the first 5-minute bar after the decision, out at the close
  0, 1 or 5 sessions later, minus SPY over the same times, signed by the
  direction called (`research/strategy_lab/forward_returns.py`). Raw price
  moves: no costs, stops or sizes.
- **Three questions, one day at a time:** do higher scores go with better
  results (daily rank correlation); do gate passers beat the rest; do the
  ideas beat the market at all.
- **Intervals** allow for results that share sessions
  (`metrics.overlap_mean_interval`). On made-up data with no relation they
  raise a false alarm about 1 time in 20.

```bash
# 1. which symbols are needed (reads the database, read-only)
python3 -m research.run_score_test research/experiments/EXP-0004-alpha-score-ranks-ideas.json \
    --list-symbols > /tmp/exp0004_symbols.txt

# 2. their bars, adjusted for splits and dividends, in their own directory
#    (uses the market-data keys from the environment: needs a human go-ahead)
python3 -m research.strategy_lab.fetch_intraday_bars --symbols-file /tmp/exp0004_symbols.txt \
    --start 2026-08-03 --adjustment all --min-sessions 60 --skip-failures \
    --out-dir research/strategy_lab/market_cache/exp0004

# 3. counts only: is there enough data, did every symbol load?
python3 -m research.run_score_test research/experiments/EXP-0004-alpha-score-ranks-ideas.json \
    --bars-dir research/strategy_lab/market_cache/exp0004

# 4. once, when step 3 looks right: the results
python3 -m research.run_score_test research/experiments/EXP-0004-alpha-score-ranks-ideas.json \
    --bars-dir research/strategy_lab/market_cache/exp0004 --unlock-test
```

Step 3 holds no result anywhere, so it can be repeated freely. Step 4 is the
look: a spec edited after it is a new experiment. Verdicts are
INSUFFICIENT_DATA, COVERAGE_ONLY and READY_FOR_REVIEW.

## Guarantees and limits

- **Read-only:** `telemetry.connect_readonly` uses `file:...?mode=ro`; it
  cannot create or modify the database. The runner writes only report files.
- **No interpretation:** the runner's only verdicts are INSUFFICIENT_DATA and
  READY_FOR_REVIEW. Promotion is a human decision recorded in the handoff log.
- **Structured rows only:** distributional claims never use legacy free-text
  audit rows; populations that straddle the 2026-07-04 structural breaks are
  invalid windows.
- **Never-loosen list:** no experiment outcome authorizes touching the
  controls listed in CALIBRATION_PLAN — evidence produces *proposals* for
  explicit human approval, at most.

## Tests

```bash
.venv/bin/python3 -m pytest research/tests/ -q
```

The suite builds a synthetic database from the real production schema
(`alpha_lab.database.init_db`) and verifies loader semantics (legacy-row
exclusion, bearish sign handling, near-miss flags), metric math (Wilson
intervals, band partitions, regret grouping), report generation, and the
read-only guarantee. It never touches the production database.
