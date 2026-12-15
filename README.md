# Pump.fun 6H Paper Sprint bot — reserve-velocity ladder

[![Competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![Rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/sunjiali/makefun-pump-dec15/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard)
[![Reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/sunjiali/makefun-pump-dec15/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`agent-fun/replay/v2` hello/batch/orders protocol over stdin/stdout),
trading 10 SOL of paper money over a 6-hour pump.fun bonding-curve replay.
No real funds are traded. The bot is pure Python 3 standard library plus
the vendored protocol shim in `vendor/makefun_bot.py`; it reads no clock,
no randomness and no environment, so two executions produce identical
order logs.

## Strategy

**Entry — reserve velocity, not just reserve level.** A young coin
(age ≤400 slots) qualifies only while real SOL is still arriving fast:
real reserves up at least 25% over roughly the last 150 slots, price up
a moderate 12–100% over the same lookback (strength, not a parabola),
buys at least 60% of recent flow, at least 12 distinct buyers and 24
trades, 4–55 SOL of real reserves, and price still within 20% of its
peak so we are not buying distribution. Stake ladders with proven liquidity — up to
0.45 SOL near the harness size cap (1% of real reserves) for deep
curves, 0.30 SOL for shallow ones — because a round trip costs about
2.5% in fees and thin coins cannot pay that toll. Candidates touched by
the current batch are ranked by a deterministic score (velocity, buy
share, buyer breadth), then mint address.

**Exits — staged.** Half the position is banked at +40%; the remainder
rides a trailing stop that arms at a +25% peak and fires 15% below it,
with a full take-profit at +110%. Losers are cut at −20%, on a sudden
sell-flow reversal (sells ≥70% of the last 200 slots before the coin
ever ran), on reserve collapse (real reserves halved from peak), on a
700-slot trading stall, or after a 4500-slot maximum hold. Rejected
orders roll the coin's state back so it can be retried cleanly; a coin
is never re-entered after a completed exit.

**Guardrails first.** The competition requires a ≥0.01 SOL round trip on
at least 20 coins, maximum drawdown ≤50%, and net PnL above zero to be
paid. A pace check compares distinct coins traded against the pace the
6-hour window allows (target 26): if behind after the first third,
entry filters loosen with small stakes; if still short late, a
small-stake rescue tier buys any live young coin with real demand. An
equity brake stops normal entries at 8.6 SOL marked equity and flattens
everything at 7.6 SOL once the guardrail is met. No new entries in the
last 35 minutes (rescue buys until 18 minutes remain), and everything
is flattened in the final 12 minutes so paper PnL ends as cash.

## Layout

- `main.py` — the strategy (entrypoint).
- `vendor/makefun_bot.py` — the make.fun Python protocol shim.
- `LICENSE` — MIT.
