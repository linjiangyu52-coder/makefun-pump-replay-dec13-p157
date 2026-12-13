# Launch Sniper — pump.fun 6h paper replay bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-replay-dec13-p157/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-replay-dec13-p157/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for make.fun's `pumpfun-replay`
template (`pumpfun-forward-6h`, ranked by `net_pnl`), entered in
[Pump.fun 6h Free Paper Replay: Top 10 Bots Share $2 (Dec 13)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).

## Strategy

Snipe launches whose opening tape looks honest: in a curve's first
slots, the creator put a modest amount of SOL in at creation, a
handful of other wallets bought, selling is still a small share of
flow, real reserves sit in a middle band, and the price has not
already run away from its create price. A creator sell ends the
trade at once.

A signal becomes a persistent buy intent, re-sent each batch with
tight buy slippage so a fill that jumped during the two-slot
latency is refused instead of chased; the probe lands on a dip or
a flat tape. Positions scale in with capped tranches while the
launch is young, up to a small per-mint cost cap. Exits are
mechanical: a wide stop, an early-arming trailing stop, a hard
take-profit, a short time stop, and a dead-curve exit.

Everything is decided from the replay's own slot clock and batch
events: no wall clock, no network, no randomness, so the two
graded executions produce identical action logs.

## Layout

- `main.py` — the bot (entrypoint, Python standard library only)
- `vendor/makefun_bot.py` — make.fun's official Python replay
  shim, vendored unchanged from the competition kit

## License

MIT — see `LICENSE`.
