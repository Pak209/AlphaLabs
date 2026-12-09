# Learning mode

One switch that lets the **paper** account trade widely at small size, so the
system produces enough closed trades to show which strategies work.

- Switch: `ALPHALAB_LEARNING_MODE` in `.env`. Values: `off` (default), `on`,
  `wind_down`. Anything else counts as `off`.
- Requested by the operator on 2026-12-09. This is a human-directed loosening
  (Engineering Handbook: "Only a human can loosen, arm, or spend"). The system
  never turns it on by itself.
- With the switch off, the entry gates are the standing ones. Several fixes in
  this change apply either way; they are listed under "Changes that apply with
  the switch off".

## Why it exists

Before this change the scheduler had placed no paper trades. An idea had to
clear every gate at once:

| Gate | Standing rule |
|---|---|
| Scheduler arming | `ALPHALAB_SCHEDULER_MODE=paper` and `ALPHALAB_ALLOW_AUTOMATION_PAPER_TRADES=true` |
| Radar floor | catalyst score 68+, confidence 0.75+, actionability 3.5+ |
| Decision engine | confidence 0.75+, one of 31 tickers, market open, no position already held |
| Alpha gate | composite 70+ |
| Options | a human approval tap for every option order |
| Crypto 24/7 scanner | simulated only |
| Exits | off, so a held name blocked every later idea on it |

That bar suits a strategy that has earned trust. It cannot show which
strategies deserve trust, because almost nothing trades.

## What `on` changes

The rules in the right-hand column apply to a real order only while both
arming switches are set. See "The arming rule" below.

| Area | Off (standing) | On (learning) |
|---|---|---|
| Radar floor | 68 / 0.75 / 3.5 | 50 / 0.60 / 2.0; added ideas are tagged `learning funnel` |
| Equity limits | confidence 0.75, up to $1,900 or 2% of equity, 31 tickers | confidence 0.60, up to $500 or 1% of equity, 116 tickers |
| Crypto limits | confidence 0.75, up to $250 | confidence 0.60, up to $250 |
| Option limits | one contract up to $1,900 or 2% | one contract up to $1,000 or 2% |
| Orders per day | 10 (crypto 3) | 60 |
| Open positions | 50 (crypto 25) | 80 |
| Alpha gate (composite 70+) | enforced for paper orders | recorded, not enforced; each trade is labelled `core` (passed) or `learning` (did not) |
| Human approval | required for every option order; for shares and crypto only when `ALPHALAB_REQUIRE_PAPER_APPROVAL` is on | not required; recorded as not given |
| Crypto scanner | simulated | places paper orders |
| Options | none automated | each accepted bullish or bearish equity trade also buys one option contract |
| Exits | off unless `ALPHALAB_EXIT_MANAGEMENT=on` | on: stop, target, time limit, options included |

Option styles rotate by idea number so each gets the same stream of ideas:

| Style | Expiry | Strike |
|---|---|---|
| `atm_1_to_2_weeks` | 7 to 14 days out | at the money |
| `otm5_about_5_weeks` | 28 to 45 days out | 5% out of the money |

Exit rules in learning mode:

| Position | Stop | Target | Time limit | Other |
|---|---|---|---|---|
| Shares | 4% against | 8% in favour | 7 days | shorts are judged on their own result |
| Crypto | 3% against | 6% in favour | 3 days | |
| Options | premium down 50% | premium up 100% | 7 days | closed when 2 or fewer trading days remain to expiry |

All numbers live in the `learning` block of `alpha_lab/config.example.json`
(the live risk config, despite the file name). A number that is missing or not
a number falls back to the default shown here.

## The arming rule

- The scheduler places no order of any kind unless both arming switches are
  set. Learning mode does not change that.
- The learning rules reach a real order only while both arming switches are
  set. With learning mode on and the scheduler not armed, an order placed by
  hand from the dashboard meets the standing gates, exactly as with the mode
  off: the alpha gate blocks, an option order waits for approval, the standing
  size and watchlist apply, and no option leg is added.
- A preview (dry run) follows the mode whether or not the scheduler is armed,
  so the learning rules can be inspected before arming.

## What the switch never changes

- Orders go only to the Alpaca paper endpoint. The client refuses any other
  host. There is no live-trading code path.
- An idea a reviewer rejected, or let expire, never executes. An idea with a
  refusal on its record needs a fresh human approval even if it is later put
  back up for review.
- The daily drawdown stop (3%; 2% for crypto), the per-trade size cap, the
  open-position cap and the daily order cap all bind.
- Ideas with no direction (neutral) are not traded.
- A `learning` block that is missing, misspelled or empty fails closed: the
  decision engine raises a config error instead of trading under the standing
  limits. Each learning block must state its own `max_position_size_usd`.

## Turning it on (operator steps on the Mac mini)

1. Merge the branch into `main` on GitHub.
2. Add `ALPHALAB_LEARNING_MODE=on` to `.env`. Check that the two arming
   switches are set as listed in the first table.
3. Run `./scripts/deploy_mini.sh`. It pulls `main` and restarts the scheduler
   and dashboard, so the new `.env` value is picked up. (`./ops restart`
   refuses to run while the scheduler is armed; the deploy script does not.)
4. Check: `./ops safety-status`, or `.venv/bin/python -m alpha_lab.learning`.
   The summary should read "on and armed: paper account trades widely at small
   size".

Parts can be held back by name while the rest runs:

- `ALPHALAB_LEARNING_OPTIONS=off`: no new option trades. Contracts already
  open are still managed by the exits.
- `ALPHALAB_LEARNING_CRYPTO=off`: the crypto scanner stays simulated.

Any value other than `on` holds the part back, so a typo switches it off.

### First run

- The time limit applies to every open paper position the system has an open
  trade row for, not only to new ones. Positions older than the limit are
  closed on the first exit pass.
- Open trade rows with no matching position at the broker (a position closed
  by hand, an entry that never filled, an expired contract) are marked
  `unreconciled` on the first armed exit pass. They keep no result and are
  left out of every profit figure.
- The database gains one table, `exit_orders`, created automatically when the
  services start. Nothing existing is altered. The `training_rows` view is
  rebuilt at startup as always; it now shows no result for `unreconciled`
  rows.

## Turning it off

1. Set `ALPHALAB_LEARNING_MODE=wind_down` and run `./scripts/deploy_mini.sh`.
   New orders meet the standing gates again. The learning exits keep running,
   so every open position, option contracts included, is closed by its stop,
   target, time limit or expiry rule. That takes about a week.
2. When nothing is left open, set `ALPHALAB_LEARNING_MODE=off` and deploy
   again.

Going straight to `off` leaves open positions unmanaged (and option contracts
unmanaged even with `ALPHALAB_EXIT_MANAGEMENT=on`), so close them by hand
first if `wind_down` is skipped.

## How a trade is closed and recorded

- The exit pass runs every 10 minutes. Share and option exits wait for the
  market to be open; crypto exits run at any time.
- A trade row is settled only when the closing order is known to have filled,
  at the fill price. Entry price, size and direction come from the broker's
  position.
- Closing orders are recorded in the `exit_orders` table, apart from the
  `orders` table that the daily activity, paper validation and production
  audit reports read as entry orders.
- A closing order that has not filled yet is left to work. The position is
  not closed a second time, and the row is settled on the pass after the
  order fills. An order still unfilled after an hour raises an alert.
- A close that fails (refused, cancelled, or an error from the broker) is
  recorded in the run, counted as a failure, and raises an "Exit FAILED"
  alert. It is tried again on the next pass. If part of a closing order
  filled before it ended, that part is included when the rest is closed.
- A row is marked `unreconciled` only when the broker has held no such
  position for 30 minutes and the row's entry order is no longer working.

## Reading the results

```bash
.venv/bin/python -m research.learning_report
```

The report reads closed paper trades and groups them by asset class, by lane
(passed the alpha gate or not), by composite band, by direction, by option
style, by idea source and by strategy tag. For each group it gives the number
of trades, the win rate with its range, the mean return with its range, the
total profit or loss, and a reading:

| Reading | Meaning |
|---|---|
| too few trades to judge | fewer than 30 closed trades in the group |
| ahead so far | the mean return's range is above zero |
| behind so far | the mean return's range is below zero |
| no clear edge | the range includes zero |

A group needs 30 closed trades before the report offers a view. Paper results
overstate real ones: paper fills ignore market impact and are generous on
wide option spreads. Treat "ahead so far" as a reason to keep measuring a
group, not as proof.

The report also says how many paper trades ended without a usable result
(`unreconciled` rows) and how many of those are option contracts. Such a
contract has most likely expired worthless, so the option figures are too
favourable by about that many total losses. Keeping the exits running until
the book is flat (`wind_down`) is what keeps this number at zero.

## Changes that apply with the switch off

These were defects that would have blocked or mis-recorded trades once the
gates opened. Each one either tightens a rule or corrects a record.

1. Equity market orders are sent as `day` orders. Dollar-sized (fractional)
   orders sent as `gtc` are rejected by Alpaca.
2. Short sales are sized in whole shares, rounded down. A budget below one
   share is rejected with the `short_whole_share` gate. Alpaca does not accept
   fractional short sales.
3. The latest stock price is read from Alpaca's market-data host first, with
   the earlier request kept as the fallback. Short sizing needs this price.
4. Each real paper order writes an `order_submitted` audit event, so the daily
   order cap counts. The cap is counted across the whole account (shares,
   options and crypto together), so with the switch off it now binds at 10
   orders a day, and crypto's own cap of 3 is reached after 3 orders of any
   kind. A failed audit write raises an alert.
5. A rejected or expired idea is refused whatever kind of idea it is. Before,
   a plain equity idea with a rejection on file could still be placed by hand.
   An idea with a past refusal that is put back up for review (regenerating
   its explanation does this) now needs a fresh approval before it can trade.
   Before, with `ALPHALAB_REQUIRE_PAPER_APPROVAL=false`, its equity order went
   through.
6. With `ALPHALAB_EXIT_MANAGEMENT=on`, the exit pass now also judges short
   positions, settles rows only on a real fill as described above, marks
   unmatched rows `unreconciled`, and needs the real paper account for an
   armed pass. Closing a position records its real profit or loss:
   dollar-sized longs, shorts, option contracts (x100) and crypto symbols
   (`BTCUSD` and `BTC/USD` are matched) are all settled.
7. An option fill no longer overwrites the share price the idea's outcome is
   measured from.

## Not yet verified

- Every test uses a simulated broker. Order shapes follow Alpaca's published
  rules, but nothing here has been run against the real paper API. Watch the
  first session's rejected orders and "Exit FAILED" alerts.
- The market-data price request (item 3) follows Alpaca's documented address
  and the address the option selector already uses, and has not been called
  from here.
- Option exits use the position's quoted price from Alpaca. Thinly traded
  contracts can show stale quotes, which can fire a stop or target late.
- The expiry rule counts weekdays and does not know market holidays, so it
  can close a day earlier than needed around a holiday.
- The 116-name list and the lowered floors are starting points chosen by
  judgment, not by measurement. The report is what should change them.
