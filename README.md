# Pump Tidy Panda 6H

[![make.fun · u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/sensuals/pump-tidy-panda-6h-01/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/sensuals/pump-tidy-panda-6h-01/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

A deterministic pump.fun bonding-curve paper-trading bot for the make.fun
6-hour replay sprint. It waits for broad buyer crowds, sizes entries against
the curve's real SOL reserve, banks profits in stages, pyramids only into
confirmed strength, and cuts positions on a per-position time stop so a
hostile window cannot bleed the whole bankroll.

## Run

The grader runs `main.py` (Python 3.13, standard library only) against the
replay harness. The vendored shim in `vendor/makefun_bot.py` speaks the
agent-fun/replay/v2 protocol.
