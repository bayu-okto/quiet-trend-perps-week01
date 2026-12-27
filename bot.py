#!/usr/bin/env python3
"""Live bot for the predicted-perps-week-01 make.fun bounty.

Strategy in one paragraph: hold very small trend-following positions in
eight liquid USD perpetuals (BTC, ETH, SOL, HYPE, XRP, DOGE, ADA, LINK)
on predicted.gg. Every cycle the bot pulls hourly candles from
Hyperliquid's public API (no key needed; predicted.gg itself serves no
market prices) and computes a fast/slow EMA crossover (12h vs 48h) plus
the trailing 24h return. A symbol is held long only when both agree
upward, short only when both agree downward, and flat otherwise; the
EMA separation must also exceed 0.25 x ATR(24h), so a barely-crossed
EMA pair in chop opens nothing (whipsaw filter). Each
position targets 2.5% of account equity, so gross exposure never exceeds
about 20% of equity and effective leverage stays far below 1x even though
the venue allows 5x. That sizing is deliberate: the race is scored by
annualized MPPM at gamma=10, which punishes daily variance hard, and a
single liquidation floors the score, so the bot trades a little return
for a very smooth equity curve. The wider universe and a 20% drift band
(with a 6-hour per-symbol cooldown on drift-only rebalances; signal
changes always trade) exist for the other gate: at least 10 in-window
fills. Eight symbols give up to eight opening fills, and price moves
over the week then generate drift rebalances and signal flips on top,
instead of relying on three symbols flipping often enough.

Modes:
    python3 bot.py --dry-run   # print signals and intended orders, send none
    python3 bot.py --once      # one live cycle, then exit
    python3 bot.py             # live loop, one cycle every 15 minutes

Environment:
    CT_API_KEY          predicted.gg agent API key (required unless --dry-run)
    RACE_COMMIT8        first 8 hex chars of the submitted commit SHA
                        (required unless --dry-run); tags every order as
                        client_order_id "mf1.<commit8>.<n>"
    PREDICTED_API_URL   API base URL (default https://api.predicted.gg)
    BOT_STATE_FILE      order-counter / last-order-time state file
                        (default: .bot-state.json beside this script)
    CYCLE_SECONDS       loop period in seconds (default 900)

Standard library only. No secrets are read from, or written to, the repo.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# --- strategy constants -----------------------------------------------------

# (predicted.gg symbol, Hyperliquid coin) pairs. Perpetuals only: a spot
# fill would be out of class and fail the entry.
MARKETS = [
    ("BTC-PERP.HYPERLIQUID", "BTC"),
    ("ETH-PERP.HYPERLIQUID", "ETH"),
    ("SOL-PERP.HYPERLIQUID", "SOL"),
    ("HYPE-PERP.HYPERLIQUID", "HYPE"),
    ("XRP-PERP.HYPERLIQUID", "XRP"),
    ("DOGE-PERP.HYPERLIQUID", "DOGE"),
    ("ADA-PERP.HYPERLIQUID", "ADA"),
    ("LINK-PERP.HYPERLIQUID", "LINK"),
]
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"

TARGET_FRAC = 0.025       # target notional per symbol, as a fraction of equity
                          # (8 symbols -> gross exposure at most ~20% of equity)
DRIFT_TOLERANCE = 0.20    # rebalance when notional drifts >20% from target
DRIFT_COOLDOWN_SECONDS = 6 * 3600  # min gap between drift-only orders/symbol;
                                   # signal side changes ignore the cooldown
MIN_ORDER_USD = 5.0       # ignore dust-sized adjustments
EMA_FAST = 12             # hours
EMA_SLOW = 48             # hours
LOOKBACK_HOURS = 96       # candles fetched per cycle (covers EMA warm-up)
RETURN_HOURS = 24         # trailing return window for signal agreement
ATR_HOURS = 24            # ATR window (hourly candles) for the separation filter
EMA_SEPARATION_ATR_MULT = 0.25  # require |EMA12-EMA48| > 0.25 * ATR(24h) to open

HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_API_URL = "https://api.predicted.gg"
DRY_RUN_EQUITY = 100_000.0  # matches the live paper account's equity
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# --- small HTTP helpers ------------------------------------------------------

def http_json(url: str, payload: dict | None = None, headers: dict | None = None,
              timeout: float = 20.0):
    """GET (payload None) or POST JSON; return the decoded body.

    Raises RuntimeError with the status and a body excerpt on HTTP errors so
    callers can log exactly what the venue said.
    """
    data = None
    all_headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        all_headers["Content-Type"] = "application/json"
    if headers:
        all_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=all_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"network error calling {url}: {exc}") from exc
    return json.loads(body) if body.strip() else {}


class PredictedClient:
    """Thin wrapper over the three predicted.gg endpoints the bot needs."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def account(self) -> dict:
        return http_json(f"{self.base_url}/v1/account", headers=self._headers)

    def positions(self) -> list:
        result = http_json(f"{self.base_url}/v1/positions", headers=self._headers)
        if isinstance(result, dict):  # live shape is {"items": [...]}
            result = result.get("items", result.get("positions", []))
        return result if isinstance(result, list) else []

    def place_order(self, order: dict) -> dict:
        return http_json(f"{self.base_url}/v1/orders", payload=order,
                         headers=self._headers)


# --- market data (Hyperliquid public API, no key) ----------------------------

def fetch_hourly_candles(coin: str,
                         hours: int = LOOKBACK_HOURS) -> list[tuple[float, float, float]]:
    """Hourly (high, low, close) candles, oldest first, partial excluded."""
    now_ms = int(time.time() * 1000)
    payload = {
        "type": "candleSnapshot",
        "req": {
            "coin": coin,
            "interval": "1h",
            "startTime": now_ms - hours * 3_600_000,
            "endTime": now_ms,
        },
    }
    raw = http_json(HYPERLIQUID_INFO_URL, payload=payload)
    candles: list[tuple[float, float, float]] = []
    for candle in raw or []:
        try:
            high, low, close = (float(candle["h"]), float(candle["l"]),
                                float(candle["c"]))
        except (KeyError, TypeError, ValueError):
            continue
        if all(math.isfinite(v) and v > 0 for v in (high, low, close)):
            candles.append((high, low, close))
    # The last candle is the still-forming current hour; drop it so signals
    # only move on completed bars and do not flicker inside the hour.
    return candles[:-1] if len(candles) > 1 else candles


def fetch_hourly_closes(coin: str, hours: int = LOOKBACK_HOURS) -> list[float]:
    """Hourly close prices for a coin, oldest first, current partial excluded."""
    return [close for _, _, close in fetch_hourly_candles(coin, hours)]


def fetch_mid_prices() -> dict[str, float]:
    """Latest mid price per coin, for valuing open positions."""
    raw = http_json(HYPERLIQUID_INFO_URL, payload={"type": "allMids"})
    mids: dict[str, float] = {}
    if isinstance(raw, dict):
        for coin, value in raw.items():
            try:
                price = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0:
                mids[coin] = price
    return mids


# --- signal ------------------------------------------------------------------

def ema(values: list[float], period: int) -> float:
    """Exponential moving average seeded with the simple average."""
    seed = sum(values[:period]) / period
    weight = 2.0 / (period + 1)
    current = seed
    for value in values[period:]:
        current = value * weight + current * (1.0 - weight)
    return current


def average_true_range(candles: list[tuple[float, float, float]],
                       period: int = ATR_HOURS) -> float:
    """Mean true range of the last `period` hourly candles (0 if too few)."""
    if len(candles) < period + 1:
        return 0.0
    ranges = []
    for (high, low, _), (_, _, prev_close) in zip(candles[-period:],
                                                  candles[-period - 1:-1]):
        ranges.append(max(high - low, abs(high - prev_close),
                          abs(low - prev_close)))
    return sum(ranges) / len(ranges)


def trend_signal(closes: list[float],
                 atr_value: float | None = None) -> tuple[int, float, float, float]:
    """Return (side, ema_fast, ema_slow, return_24h); side in {-1, 0, +1}.

    Long only when the EMA spread and the 24h return are both positive,
    short only when both are negative. Disagreement means flat: under a
    gamma=10 variance penalty, sitting out ambiguous tape is worth more
    than squeezing in a marginal position. On top of that, when an ATR is
    supplied the EMA separation must exceed 0.25 x ATR(24h): a crossover
    narrower than a quarter of a typical hourly range is chop, not trend,
    and opening on it is how trend bots whipsaw themselves. Below the
    threshold the signal is flat (no new open; an open position closes).
    """
    fast = ema(closes, EMA_FAST)
    slow = ema(closes, EMA_SLOW)
    past = closes[-1 - RETURN_HOURS]
    return_24h = closes[-1] / past - 1.0
    if fast > slow and return_24h > 0:
        side = 1
    elif fast < slow and return_24h < 0:
        side = -1
    else:
        side = 0
    if side != 0 and atr_value is not None:
        if not math.isfinite(atr_value) or atr_value <= 0 \
                or abs(fast - slow) <= EMA_SEPARATION_ATR_MULT * atr_value:
            side = 0
    return side, fast, slow, return_24h


# --- persistent bot state ----------------------------------------------------

class BotState:
    """Order counter and last-order times, persisted across restarts.

    predicted.gg refuses a reused client_order_id, so the counter lives in a
    small JSON state file (gitignored, never committed). A fresh state file
    seeds from the clock so even a lost file cannot replay old ids. The same
    file records the last accepted order time per symbol, which enforces
    the 6-hour cooldown on drift-only rebalances even across restarts.
    """

    def __init__(self, path: Path):
        self.path = path
        self.value = int(time.time())
        self.last_order_at: dict[str, float] = {}
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.value = max(self.value, int(saved["counter"]))
            for symbol, stamp in (saved.get("last_order_at") or {}).items():
                self.last_order_at[str(symbol)] = float(stamp)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps({
                "counter": self.value,
                "last_order_at": self.last_order_at,
            }), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            log(f"warning: could not persist bot state: {exc}")

    def next_id(self, commit8: str) -> str:
        self.value += 1
        self._save()
        return f"mf1.{commit8}.{self.value}"

    def record_order(self, symbol: str, when: float | None = None) -> None:
        """Stamp an accepted order; starts that symbol's drift cooldown."""
        self.last_order_at[symbol] = time.time() if when is None else when
        self._save()


# Backwards-compatible alias (older name for the same state holder).
OrderCounter = BotState


# --- position maths ----------------------------------------------------------

def signed_qty(positions: list, symbol: str) -> float:
    """Current signed quantity for a symbol (positive long, negative short)."""
    for item in positions:
        if isinstance(item, dict) and item.get("symbol") == symbol:
            try:
                return float(item.get("qty") or 0.0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def format_qty(qty: float) -> str:
    """Quantity string trimmed of trailing zeros, 8 decimal places max."""
    text = f"{abs(qty):.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


def plan_orders(symbol: str, price: float, equity: float, side: int,
                current_qty: float, now: float | None = None,
                last_order_at: float | None = None) -> list[dict]:
    """Orders (without client_order_id) moving the position to target.

    Target notional is side * 2.5% of equity. A signal side change (open,
    close to flat, or flip) always trades immediately. When the side
    already matches, the bot only rebalances once the held notional has
    drifted more than 20% from target, and at most once per symbol per
    6 hours (`last_order_at` is the persisted time of the last accepted
    order for the symbol): frequent enough that price moves over the
    week accumulate the fills the entry gate requires, rare enough that
    turnover and funding churn stay small. A flip is sent as an exact-qty
    close followed by a fresh open, so no order ever crosses through zero
    with an approximate size. Opens follow the venue's documented shapes:
    buys carry a USD `notional`, sells carry a coin `qty` (so a short open
    is sell+qty and a short close is buy+qty); closes always carry the
    exact held `qty` so the position ends precisely flat.
    """
    target_notional = side * TARGET_FRAC * equity
    current_notional = current_qty * price
    current_side = (current_notional > 0) - (current_notional < 0)

    if side == current_side:
        if side == 0:
            return []
        drift = abs(current_notional - target_notional) / abs(target_notional)
        if drift <= DRIFT_TOLERANCE:
            return []
        # Drift-only rebalance: enforce the per-symbol cooldown.
        if last_order_at is not None:
            moment = time.time() if now is None else now
            if moment - last_order_at < DRIFT_COOLDOWN_SECONDS:
                return []

    orders: list[dict] = []
    remaining_notional = target_notional
    closed = False

    # Close first when flipping or going flat.
    if current_qty != 0 and (side == 0 or side != current_side):
        closed = True
        orders.append({
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": "sell" if current_qty > 0 else "buy",
            "type": "market",
            "qty": format_qty(current_qty),
            "time_in_force": TIME_IN_FORCE,
        })
        remaining_notional = target_notional
    else:
        remaining_notional = target_notional - current_notional

    # Then open or top up toward the target. A buy that only trims an open
    # short (drift rebalance, no full close above) is a partial close, so
    # it carries exact qty like every other short close; a fresh long open
    # or top-up carries USD notional.
    if abs(remaining_notional) >= MIN_ORDER_USD:
        if remaining_notional > 0 and current_qty < 0 and not closed:
            orders.append({
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "buy",
                "type": "market",
                "qty": format_qty(remaining_notional / price),
                "time_in_force": TIME_IN_FORCE,
            })
        elif remaining_notional > 0:
            orders.append({
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "buy",
                "type": "market",
                "notional": f"{remaining_notional:.2f}",
                "time_in_force": TIME_IN_FORCE,
            })
        else:
            orders.append({
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "sell",
                "type": "market",
                "qty": format_qty(remaining_notional / price),
                "time_in_force": TIME_IN_FORCE,
            })
    return orders


# --- one trading cycle -------------------------------------------------------

def run_cycle(client: PredictedClient | None, commit8: str,
              state: BotState, dry_run: bool) -> None:
    if dry_run:
        equity = DRY_RUN_EQUITY
        positions: list = []
        log(f"DRY RUN: assuming ${equity:,.0f} equity and no open positions; "
            "no orders will be sent")
    else:
        account = client.account()
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"unusable account equity: {account.get('equity')!r}")
        positions = client.positions()
        log(f"equity ${equity:,.2f}, {len(positions)} open position row(s)")

    mids = fetch_mid_prices()

    for symbol, coin in MARKETS:
        try:
            candles = fetch_hourly_candles(coin)
        except RuntimeError as exc:
            log(f"{symbol}: candle fetch failed, skipping cycle: {exc}")
            continue
        closes = [close for _, _, close in candles]
        if len(closes) < EMA_SLOW + RETURN_HOURS:
            log(f"{symbol}: only {len(closes)} hourly closes, need "
                f"{EMA_SLOW + RETURN_HOURS}; skipping")
            continue

        atr_value = average_true_range(candles)
        side, fast, slow, return_24h = trend_signal(closes, atr_value)
        if coin not in mids:
            log(f"{symbol}: {coin} missing from Hyperliquid allMids; "
                "valuing at last hourly close")
        price = mids.get(coin) or closes[-1]
        held_qty = signed_qty(positions, symbol)
        side_name = {1: "LONG", -1: "SHORT", 0: "FLAT"}[side]
        log(f"{symbol}: price ${price:,.6g} ema{EMA_FAST} ${fast:,.6g} "
            f"ema{EMA_SLOW} ${slow:,.6g} sep ${abs(fast - slow):,.6g} "
            f"vs {EMA_SEPARATION_ATR_MULT:g}xATR{ATR_HOURS} "
            f"${EMA_SEPARATION_ATR_MULT * atr_value:,.6g} "
            f"24h {return_24h:+.2%} "
            f"-> {side_name} (held qty {held_qty:g}, "
            f"target ${side * TARGET_FRAC * equity:,.2f})")

        planned = plan_orders(symbol, price, equity, side, held_qty,
                              now=time.time(),
                              last_order_at=state.last_order_at.get(symbol))
        for order in planned:
            order = {"client_order_id": state.next_id(commit8), **order}
            size = (f"${order['notional']}" if "notional" in order
                    else f"{order['qty']} {coin}")
            if dry_run:
                log(f"DRY RUN intended order: {order['side']} {size} {symbol} "
                    f"id={order['client_order_id']} payload={json.dumps(order)}")
                continue
            try:
                accepted = client.place_order(order)
            except RuntimeError as exc:
                # A refused order is not a fill; log it and let the other
                # symbols (and the next cycle) proceed.
                log(f"{symbol}: order refused ({order['side']} {size}, "
                    f"id={order['client_order_id']}): {exc}")
                continue
            state.record_order(symbol)
            accepted_order = accepted.get("order") if isinstance(accepted, dict) else None
            status = (accepted_order or {}).get("status", "accepted")
            log(f"{symbol}: {order['side']} {size} id={order['client_order_id']} "
                f"status={status}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print signals and intended orders; send nothing, "
                             "needs no API key (assumes $100,000 equity, flat)")
    parser.add_argument("--once", action="store_true",
                        help="run a single live cycle and exit")
    args = parser.parse_args(argv)

    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    client = None
    if args.dry_run:
        if not COMMIT8_RE.match(commit8):
            commit8 = "00000000"
            log("DRY RUN: RACE_COMMIT8 unset/invalid, tagging intended orders "
                "with placeholder mf1.00000000.<n>")
    else:
        api_key = os.environ.get("CT_API_KEY", "").strip()
        if not api_key:
            print("CT_API_KEY is required for live trading "
                  "(or use --dry-run)", file=sys.stderr)
            return 2
        if not COMMIT8_RE.match(commit8):
            print("RACE_COMMIT8 must be the first 8 hex characters of the "
                  "submitted commit SHA", file=sys.stderr)
            return 2
        base_url = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL
        client = PredictedClient(base_url, api_key)
        log(f"live bot starting: api={base_url} commit8={commit8} "
            f"symbols={','.join(s for s, _ in MARKETS)} "
            f"target={TARGET_FRAC:.1%} equity/symbol")

    state_path = Path(os.environ.get("BOT_STATE_FILE", "").strip()
                      or Path(__file__).resolve().parent / ".bot-state.json")
    state = BotState(state_path)
    cycle_seconds = max(60, int(os.environ.get("CYCLE_SECONDS", "900")))

    while True:
        try:
            run_cycle(client, commit8, state, dry_run=args.dry_run)
        except Exception as exc:  # keep the loop alive through API hiccups
            log(f"cycle failed, will retry next cycle: {exc}")
            if args.dry_run or args.once:
                return 1
        if args.dry_run or args.once:
            return 0
        log(f"sleeping {cycle_seconds}s until next cycle")
        time.sleep(cycle_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
