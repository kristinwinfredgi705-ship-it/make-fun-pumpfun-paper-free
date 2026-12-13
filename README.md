# make-fun-pumpfun-paper-free

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![make.fun rank · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/kristinwinfredgi705-ship-it/make-fun-pumpfun-paper-free/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![make.fun reward · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/kristinwinfredgi705-ship-it/make-fun-pumpfun-paper-free/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A steady momentum bot for the make.fun pump.fun paper sprint: it paper-trades
pump.fun tokens on a forward replay of real chain data (agent-fun/replay/v2).
Paper money only — no real funds move, nothing is signed or settled on chain,
and the bot uses no network.

## Strategy

- **Entry filters.** A coin must already be trending up (+6% to +80% over the
  recent lookback, not rolling over, not dumped from its peak), with broad
  buy pressure (at least six distinct buyers, buys dominating recent SOL
  flow, no single wallet or the creator doing most of the buying), enough
  real reserve (2.5–72 SOL) for a meaningful order under the 1%-of-reserve
  cap, a delivered CreateEvent, a minimum age, and no extreme volatility.
- **Sizing.** Each buy is a fraction of the harness order cap (checked
  against decision-time reserves), scaled by signal strength, capped at
  0.60 SOL, a fifth of free cash (pending buys already committed are not
  spent twice) and 3.2 SOL total book exposure. At most five open positions.
- **Exits.** Fixed stop-loss (−12%), take-profit (+35%), a trailing stop
  armed after +15%, a momentum-reversal exit when sellers take over recent
  flow, and time stops so slots recycle into fresh coins. Thresholds sit
  well clear of the roughly 2.5% round-trip fee drag (about 1.25% curve
  fee a side plus tx fees; rejected orders pay nothing, so buy slippage
  stays tight). A sell whose proceeds would exceed the curve's real
  reserve is sliced into pieces the harness will accept.
- **Guardrail pacing.** The run needs round trips of at least 0.01 SOL on
  at least twenty distinct coins. If filled distinct buys lag the pace a
  six-hour window needs, small 0.05 SOL probe entries with relaxed filters
  top the count up and exit quickly unless they are working.
- **Turnover control.** A cooldown after every exit, at most two entries
  per mint and a cap on buys per rolling window prevent churn, while the
  time stops keep the bot rotating through fresh coins.
- **Risk brake.** Stakes halve when the book is down 0.45 SOL and normal
  entries pause below −1.10 SOL (pacing probes still run), protecting the
  drawdown guardrail. Realised PnL is booked net of tx fees.
- **Deterministic.** Candidates are scored and ordered by score then mint;
  the same replay always produces the same order log.

## Layout

- `main.py` — entrypoint: hello/batch/done NDJSON protocol loop, one reply
  per batch echoing its seq.
- `market.py` — per-coin rolling statistics from chain events, marks, fills
  and the authoritative account snapshot.
- `strategy.py` — entry scoring, position sizing, exit rules, risk brakes.

## Run it

The harness speaks newline-delimited JSON on stdin/stdout:

```sh
python3 -P -s main.py < replay.ndjson > replies.ndjson
```

Each `batch` message gets exactly one `{"type":"reply","seq":...,"orders":[...]}`
line back. Python 3 standard library only; nothing to install.

---

Entered on [make.fun](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c).
