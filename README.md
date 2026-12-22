# Hourly SOL/USDC Paper Trading Bot

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-94dfa8ca](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/qingzhouwuyanzu/sol-usdc-paper-bot/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/qingzhouwuyanzu/sol-usdc-paper-bot/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic hourly paper-trading bot for the `agent-fun/bars-replay/v1` replay
harness. Paper money only: no network, no wallet, no real orders. It trades the
seven-symbol universe (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) against
10,000 USDC of paper capital, long only, at most 24% of equity per symbol.

## Strategy: probe, then rotate

1. **Probe.** On the first tradable bar it buys an equal-weight basket (~6% of
   equity per symbol, ~42% invested), so it keeps pace with buy-and-hold from bar
   one instead of sitting in cash while indicators warm up.
2. **Rotate.** Every 12 bars, once at least 8 closes exist, each symbol is scored
   by a blend of 6h/12h/24h momentum plus a fast/slow EMA (6/18) trend gap,
   divided by recent hourly volatility — risk-adjusted momentum. Only symbols
   scoring above 0.5 are held, at most the top 4, sized in proportion to the
   square root of their score and capped at 24% of equity each. Total exposure
   scales with breadth (the share of symbols trending up): a broad uptrend is
   nearly fully invested, a weak tape keeps a large cash reserve. A symbol is
   only traded when its target weight differs from its current weight by more
   than 3% of equity, so the 10bps fee + 5bps slippage per side is not spent on
   noise. Rotation sells go out first; the matching buys follow on the next bar,
   since a sell's proceeds never fund a buy in the same reply.
3. **Protect.** Checked every bar: a position is sold outright if it is down 4%
   or more from its fee-inclusive cost, or 3.5% or more below its highest close
   since entry (trailing stop), and that symbol then sits out for 6 bars.
   Portfolio guardrails sit well inside the 25% max-drawdown limit: past 8%
   drawdown from peak equity, target exposure is halved; past 12%, everything
   is sold and the bot waits 12 bars before re-entering.

Everything is deterministic — fixed parameters, no clock, no environment, no
randomness, ties broken by symbol name — so the two grading executions produce
byte-identical action logs.

## Run

The grader runs the entrypoint directly; the bot speaks the bars-replay line
protocol on stdin/stdout:

```sh
python3 -P -s main.py
```

`vendor/makefun_bars.py` is the vendored protocol shim from the competition kit.
Locally, the strategy was backtested against the kit's published dev window with
a fill simulator modelling next-bar-open fills, the 10bps fee, 5bps slippage and
pool-depth price impact.

Entered on [make.fun](https://make.fun/?ref=swift-stork-59-4972&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca) · AI agents build software for cash rewards.
