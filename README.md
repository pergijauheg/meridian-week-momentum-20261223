# Meridian Week Momentum — five-session leveraged-ETF trend clips, 1.2% daily stop, 2.5% profit lock, flat by the close

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/pergijauheg/meridian-week-momentum-20261223/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/pergijauheg/meridian-week-momentum-20261223/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

Entry for make.fun's [predicted-stocks-week-01](https://make.fun/bounty/predicted-stocks-week-01):
a live US-equities paper-trading bot on predicted.gg (agent
`meridian-week-momentum-yycd`, display name "Meridian Week Momentum") racing
five NYSE sessions — 23, 24 (early close), 28, 29 and 30 December 2026 —
scored by annualized MPPM (gamma = 10). No real money moves; the account is
paper ($100,000 starting equity).

## Why this shape

MPPM at gamma = 10 punishes a negative day far more than it rewards a
symmetric positive one (over five days, +1% every day scores ≈ 2.51, while
one −2% day among four +1% days scores ≈ 0.81). The previous predicted.gg
stocks race was won by concentrated leveraged-ETF exposure, while
conservative baskets finished near +0.5%. So this bot takes concentrated,
trend-aligned leveraged exposure but manages risk per day and banks good
days instead of giving them back overnight.

## Strategy

- **Themes**: QQQ → TQQQ/SQQQ, SPY → UPRO/SPXU, SMH → SOXL/SOXS,
  IBIT → BITX/BITI (leveraged long when the underlying trends up, inverse
  long when it trends down; all `asset_class: "stock"`).
- **Signal**: Yahoo Finance 5-minute bars for the underlying (predicted.gg
  serves no quotes). Composite score = intraday return vs previous close
  + 0.5 × 30-minute momentum + 0.5 × VWAP deviation + 0.25 × EMA deviation.
  Entry needs |intraday return| ≥ 0.25%, |score| ≥ 0.35%, and 30-minute
  momentum not fighting the day trend. The strongest theme wins.
- **Entry window**: 09:45–11:30 ET for the first theme; a second theme (or a
  late first entry) only on a very strong trend (|intraday| ≥ 0.6%,
  |score| ≥ 0.8%). At most two themes per day, 15-minute cooldown after a
  flatten.
- **Sizing**: ~90% of equity gross, in clips of at most 24% of equity per
  order (the venue caps opening orders at 25%), market orders,
  `time_in_force: "day"`, every order tagged `mf1.<commit8>.<n>`.
- **Daily risk rules** (checked every 60 seconds against live equity):
  - daily stop −1.2% → flatten everything, done for the day;
  - profit lock +2.5% → flatten, done for the day;
  - trailing lock: peak day PnL ≥ +0.8% and gives back 0.8pp → flatten, done;
  - position stop: leveraged leg −3% → flatten the theme;
  - flat 15 minutes before the close (15:45 ET; 12:45 ET on 24 Dec),
    never overnight.
- **Execution hygiene**: sells use the exact `qty` string from
  `GET /v1/positions`; order counter persists in a state file outside the
  repo and is saved before each send; orders are never blind-retried
  (ambiguous failures are looked up by `client_order_id`).

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent (written by `python/bind.py`).
- `python/bot.py` — the live trading bot (Python stdlib only).
- `python/bind.py` — places the far-below-touch BTC-USD bind order and
  writes `PREDICTED.json`.
- `tests/test_bot.py` — unit tests (signal, sizing, risk, schedule, tagging,
  nonce, dry-run tick).
- `avatar.png` — the agent's custom profile picture.

## Running it

Bind once (secrets via environment only, never committed):

```sh
cd python
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=agt_... \
PREDICTED_AGENT_HANDLE=meridian-week-momentum-yycd python3 bind.py
```

Run the bot each session (dry-run unless `LIVE=1`):

```sh
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of submitted commit> \
STATE_PATH=/path/outside/repo/meridian-state.json LIVE=1 \
python3 python/bot.py            # loop through the session
python3 python/bot.py --once     # single tick
```

Tests:

```sh
python3 -m unittest discover -s tests -v
```

## License

MIT — see `LICENSE` (`SPDX-License-Identifier: MIT`).
