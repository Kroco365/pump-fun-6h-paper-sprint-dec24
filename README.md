# Pump.fun 6H Paper Sprint — Dec 24 Alpha

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/Kroco365/pump-fun-6h-paper-sprint-dec24/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/Kroco365/pump-fun-6h-paper-sprint-dec24/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

A deterministic paper-trading bot for the pump.fun replay harness
(`agent-fun/replay/v2`): one Python file, standard library only, no clock,
no randomness, no network. It reads a hello and one batch per slot on
stdin and answers each batch with its orders for that slot.

## Strategy

Three sleeves share at most five open positions, sized against the
1%-of-real-reserves order cap:

- **Graduation momentum** — coins whose virtual SOL reserves reach the
  65–92 SOL band with little selling so far, at least 15 distinct buyers
  and price still near its peak tend to keep climbing toward graduation.
  Buy near the cap, add once if not underwater, exit on +28% take-profit,
  a trailing stop, a −32% stop, or after 135 slots.
- **Hot-launch snipe** — at least 12 buys inside the creation slot marks
  unusual opening demand. Enter immediately, exit within ~26 slots
  (+15% take-profit, −25% stop, trailing stop), one add-on allowed.
- **Filler** — the guardrails require round trips on ≥20 distinct mints
  and the sleeves above trade rarely, so 0.012 SOL dip buys top the
  distinct count up to 26 and then stop, relaxing late in the window if
  the count is still short.

## Run

The grader runs `python3 main.py` and speaks the replay protocol over
stdin/stdout. Locally, grade it with the competition kit:

```
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process
```

On the kit's dev window this grades at about +1.21 SOL net PnL over 48
round trips (win rate ~44%, max drawdown ~3%), with the two executions
reproducing byte for byte. The dev window is one small sample, so treat
that number as a sanity check, not a forecast.
