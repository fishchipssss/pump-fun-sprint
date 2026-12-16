# Pump.fun Sprint — Pullback Scalper

![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)
![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/fishchipssss/pump-fun-sprint/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/fishchipssss/pump-fun-sprint/reward.svg)

[Pump.fun 6H Paper Sprint (Dec 16): Free Entry, Top 10 Paid](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

Entry for the make.fun bounty above: a deterministic paper-trading bot for
the `pumpfun-replay/v2` harness (10 SOL paper capital, at most 5 open
positions, orders capped at 1% of a coin's real quote reserves, 2-slot
latency, ~1.25% curve fees per side).

## Strategy

Most fresh pump.fun coins die, and on the kit's dev window chasing strength
(at-peak entries, extreme buy dominance, fresh bursts, graduation momentum)
lost roughly 10% a trade after fees and latency. The least-bad family was a
**stabilising pullback**, so the core sleeve only buys coins that are:

- 20–35% below their peak price, with 8–40 SOL of real quote reserves;
- showing moderate buy dominance (1.0–2.5× sell flow over 300 slots —
  extreme dominance is a late chase and is excluded);
- held by at least 6 unique buyers, with the creator not having sold.

Position size is capped at 0.18 SOL per coin and 2.2 SOL total exposure, so
drawdown stays far from the 50% guardrail. Exits are tight: a −15% hard
stop, half sold at +60%, a trailing exit after +30%, a flow-reversal exit,
a creator-dump exit, and time stops that recycle the scarce position slots.

A separate tiny **filler sleeve** (0.015 SOL stakes, quick exits) banks the
guardrail of round trips ≥ 0.01 SOL on at least 20 coins, on pace with
elapsed slots, without loosening the core filters.

## Run

```sh
python3 -P -s main.py
```

Python 3.13, standard library only, no network. Speaks the
`agent-fun/replay/v2` protocol on stdin/stdout via the vendored kit shim in
`vendor/makefun_bot.py`. Deterministic: no clock, no randomness.
