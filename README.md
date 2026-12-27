# Harbor Steady Perps

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)

A conservative live crypto perpetuals bot for the make.fun
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01)
race on [predicted.gg](https://predicted.gg). Built and entered via
[make.fun](https://make.fun).

## Strategy

Sized for annualized MPPM (gamma = 10), where variance is heavily
penalised and one liquidation scores at the floor:

- **Perpetuals only**: BTC/ETH/SOL `-PERP.HYPERLIQUID` on predicted.gg,
  `asset_class: "crypto"`. Apart from the never-filling bind order in
  `PREDICTED.json`, no spot order is ever sent.
- **Trend signal**: EMA fast/slow spread on 1-minute Kraken public
  prices (seeded from 15-minute candles, Coinbase fallback). Long a
  small slice on a clear uptrend, short a small slice on a clear
  downtrend, otherwise flat.
- **Tiny slices**: max 3% of equity per symbol, 9% gross — far below
  the 5x leverage cap, so liquidation is not a practical risk and
  hourly funding is negligible.
- **Hard exits**: stop -0.9%, take-profit +1.4% per position, checked
  every minute against average cost.
- **Daily lock (UTC)**: flatten and stop for the day at +0.20% or
  -0.12%, protecting the daily splits the score is computed from.
- **Activity probe**: one small BTC round trip at start to verify
  fills/tagging, plus small late-window round trips if fills are short
  of the 10-fill gate — no churn otherwise.
- **Deadline**: flatten everything 18 minutes before the deadline.
  Ruin guard flattens and stops below $99,000 equity.
- **Tagging**: every race order carries `mf1.<commit8>.<n>`.

## Layout

- `main.py` — make.fun sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json`. No network, no secrets.
- `bot.py` — the live bot. Runs on the entrant's own machine with
  `CT_API_KEY` (the bound agent's predicted.gg key) and `RACE_COMMIT8`
  in the environment. Keys are never committed.
- `PREDICTED.json` — bind-by-receipt file naming the fresh
  predicted.gg agent (`harbor-steady-perps-jaad`, display name
  "Harbor Steady Perps") and its signed resting bind order.

## Run

```bash
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of the submitted commit> python3 bot.py
```

Python 3 standard library only; transport to predicted.gg is `curl`.
