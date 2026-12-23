# Experiment registry

One JSON spec per experiment, pre-registered **before** looking at outcomes.
Copy `TEMPLATE.json`, take the next `EXP-NNNN` id, fill every field, and add a
row here in the same change. Specs are append-only once `status` leaves
`registered`: record status transitions by editing `status` and appending to
this index — never rewrite a hypothesis or decision rule after data has been
seen (that invalidates the pre-registration; open a new experiment instead).

Statuses: `registered → running → reported → promoted | rejected | closed`
(plus `sample` for synthetic fixtures).

| id | class | status | title | spec |
|---|---|---|---|---|
| EXP-0000 | A | sample | Synthetic framework demonstration (fabricated data) | [spec](EXP-0000-synthetic-sample.json) |
| EXP-0001 | A | registered | Does the 0.75 execution confidence bar sit on a real outcome step? | [spec](EXP-0001-confidence-threshold-step.json) |
| EXP-0002 | D | reported | Does routinely buying cheap, roughly five-week SPY calls have positive expectancy after costs? | [spec](EXP-0002-spy-short-dated-otm-calls.json) |
| EXP-0003 | D | registered | Does an opening-range breakout tuned on 2023-24 still make money on 2025-26 (QQQ, SPY, GLD)? | [spec](EXP-0003-opening-range-breakout.json) |
| EXP-0004 | B | registered | Does the alpha score rank stock ideas by what they do next? | [spec](EXP-0004-alpha-score-ranks-ideas.json) |

Status log: EXP-0002 registered in `f36c906`, run 2026-12-09, reported with the evidence pack
at [`research/strategy_lab/findings/EXP-0002-2026-12-09.md`](../strategy_lab/findings/EXP-0002-2026-12-09.md);
decision pending human review.

Experiment classes (see `docs/RESEARCH_WORKFLOW.md` §4):

- **A** — threshold calibration of an existing gate (governed by `docs/CALIBRATION_PLAN.md`)
- **B** — scoring-model change (weights, sub-signal formulas; replayable offline)
- **C** — new signal / feature / data source (needs a shadow phase; no historical inputs)
- **D** — new idea generator or strategy (full promotion ladder including paper stage)

Class D strategy backtests carry a `strategy` block and a `runner` field, and run
through the module that field names (`research.strategy_lab.run_strategy` or
`research.strategy_lab.run_orb`) instead of `research.run_experiment`
(see `research/strategy_lab/README.md`).

EXP-0004 carries a `score_test` block and runs through `research.run_score_test`
(see "The alpha-score test" in `research/README.md`).
