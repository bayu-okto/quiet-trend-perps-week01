# Quiet Trend Perps — predicted-perps-week-01 entry

![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)
![rank](https://make.fun/badge/predicted-perps-week-01/bayu-okto/quiet-trend-perps-week01/rank.svg)
![reward](https://make.fun/badge/predicted-perps-week-01/bayu-okto/quiet-trend-perps-week01/reward.svg)


Entry for the make.fun bounty **predicted-perps-week-01**
(<https://make.fun/c/predicted-perps-week-01>): race a live crypto
perpetuals bot on predicted.gg for seven days. Scoring is annualized
MPPM at gamma = 10 over daily splits; an entry must beat 0 to take a paid
place, log at least 10 in-window perpetual fills, tag at least 80% of its
orders `mf1.<commit8>.<n>`, and never be liquidated (one liquidation floors
the score).

## Strategy

Tiny-notional trend following on the seven USD perpetuals predicted.gg
actually lists — BTC, ETH, SOL, HYPE, XRP, NEAR and ZEC
(`<BASE>-PERP.HYPERLIQUID`, always `asset_class: "crypto"` — perpetuals
only, never spot; DOGE/ADA/LINK perps return `unknown_symbol` on the
venue). Each live cycle the bot fetches
`GET /v1/instruments?asset_class=crypto`, intersects it with that
candidate list, and takes each symbol's `qty_increment`/`min_qty` from
the venue; keyless dry-runs (and a failed instruments fetch) fall back to
baked-in increments verified live: BTC 0.00001, ETH 0.0001, SOL 0.01,
HYPE 0.01, XRP 1, NEAR 0.1, ZEC 0.01.

- **Signal.** Hourly candles come from Hyperliquid's public API (no key;
  predicted.gg serves no market prices). For each symbol the bot compares
  EMA(12h) with EMA(48h) and checks the trailing 24h return. It holds long
  only when both are positive, short only when both are negative, and stays
  flat when they disagree. Requiring agreement filters out chop, which is
  where a trend bot bleeds fees and funding. As a second whipsaw filter,
  the EMA separation must exceed **0.25 x ATR(24h)** (mean true range of
  the last 24 hourly candles) before anything opens; a crossover narrower
  than a quarter of a typical hourly range is noise, so the signal is
  flat (no new open, and an open position closes) until the trend is
  actually separated.
- **Sizing.** Each position targets **2.5% of account equity** ($2,500 per
  symbol on the $100,000 paper account), so gross exposure is at most
  ~17.5% of equity and effective leverage is far below 1x, even though the venue
  caps leverage at 5x. A single order is also far under the venue's
  25%-of-equity per-order limit.
- **Rebalancing.** The bot checks every 15 minutes. A signal side change
  (open, close to flat, or flip) always trades immediately; flips close the
  old position with a quantity order before opening the new one.
  When the side is unchanged, it rebalances only once the held notional
  has drifted more than **20%** from target, and at most **once per symbol
  per 6 hours** for such drift-only rebalances (the last accepted order
  time per symbol is persisted in the state file, so the cooldown survives
  restarts).
- **Fill gate.** The entry needs at least 10 in-window fills, which three
  slow-flipping symbols could easily miss. Seven symbols give up to seven
  opening fills, and the 20% drift band then turns ordinary weekly price
  moves into further rebalancing fills (plus any signal flips), while the
  6-hour cooldown and tiny sizing keep the extra turnover's fees, funding
  and variance small. The trade-off is deliberate tension: drift
  rebalancing trades *more* often than pure signal-following would (each
  trim/top-up pays fees and can fight a running trend by selling into
  strength), which a pure MPPM optimiser would skip — but a smooth curve
  with fewer than 10 fills scores nothing at all, so the bot buys fill
  count with small, cooldown-capped rebalances. The ATR separation filter
  pushes the other way, cutting whipsaw opens/flips, so the fills that do
  happen are mostly drift rebalances inside an established trend rather
  than chop-driven entries.

### Why this shape fits MPPM(gamma = 10)

MPPM at gamma = 10 is roughly mean return minus `(gamma/2) * variance`
(5 * sigma^2), annualized. At that risk aversion, variance is the enemy:
doubling position size doubles expected return but quadruples the variance
penalty, so the score-maximising size is much smaller than a raw-profit
contest would suggest. Keeping gross exposure under ~17.5% of equity makes
daily equity moves a small fraction of a percent even on violent crypto
days, so the variance term stays negligible and almost any genuine trend
capture shows up as positive score. The same sizing makes liquidation
practically unreachable: with at most ~0.2x effective leverage, no plausible
mark-price move wipes the margin, avoiding the -100 floor entirely. The
trade-off is capped upside — this bot will not win a raw-profit race — but
in a gamma = 10 race with 25 paid places, a smooth small positive curve
beats a volatile one.

## Layout

- `main.py` — make.fun sandbox entrypoint (offline, stdlib only). Copies
  `PREDICTED.json` from the repo root (`/bot` in the sandbox) to
  `/output/PREDICTED.json`, creating `/output` first. Locally it falls back
  to `./output/`.
- `bot.py` — the live trading bot (stdlib only). Runs on the entrant's own
  machine against `https://api.predicted.gg`.
- `PREDICTED.json` — bind receipt for the predicted.gg agent, generated at
  entry time and committed at the repo root (not part of this source drop).

## Running the bot

Dry run first — no API key needed, prints prices, EMAs, signals and the
orders it would send assuming $100,000 equity and no open positions:

```sh
python3 bot.py --dry-run
```

Live, one cycle:

```sh
CT_API_KEY=<agent api key> RACE_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot.py --once
```

Live, looping every 15 minutes (the race configuration):

```sh
CT_API_KEY=<agent api key> RACE_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot.py
```

### Environment variables

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `CT_API_KEY` | live only | — | predicted.gg agent API key (Bearer token) |
| `RACE_COMMIT8` | live only | — | first 8 hex chars of the submitted commit SHA; every order is tagged `client_order_id = mf1.<commit8>.<n>` |
| `PREDICTED_API_URL` | no | `https://api.predicted.gg` | API base URL |
| `BOT_STATE_FILE` | no | `.bot-state.json` beside `bot.py` | persistent state: order counter + last accepted order time per symbol (gitignored; keep it across restarts so order ids never repeat and drift cooldowns hold) |
| `CYCLE_SECONDS` | no | `900` | seconds between cycles in loop mode |

No secrets are stored in this repository; the API key is read from the
environment at run time only.

## Order shapes

Orders are market orders with `time_in_force: "gtc"` and
`asset_class: "crypto"`. Buys that open or add to a long carry a USD
`notional`; sells carry a coin `qty`, so a short open is sell+qty and a
short close (full or partial drift trim) is buy+qty. The venue refuses
any `qty` that is not an exact multiple of the symbol's `qty_increment`
(e.g. an 8-decimal SOL quantity), so **every qty-shaped order — short
opens, closes and trims — is rounded down to the increment** (Decimal
arithmetic, plain notation, never exponent form) and skipped if the
rounded qty falls below `min_qty` or $5 notional. A held quantity is
normally already an increment multiple, so closes still end the position
precisely flat. Before ordering,
the bot reads `GET /v1/account` for equity (the `equity` field) and
`GET /v1/positions` for current holdings (`{"items": [...]}`), so
restarts reconcile against the venue rather than local state.

## Licence

MIT — see `LICENSE`.
