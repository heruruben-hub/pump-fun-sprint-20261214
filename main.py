# SPDX-License-Identifier: MIT
"""Six-Hour Momentum Sprint: selective pump.fun paper-trading bot.

Protocol (agent-fun/replay/v2): the harness sends one hello line, then a
stream of batch messages; each batch carries the events of one slot (or a
few) and we answer with exactly one reply holding our orders for that
batch.  The vendored shim owns the wire; this file owns the decisions.

Idea: pump.fun coins mostly bleed.  Fees are about 1.25% a side plus a
fixed tx fee, so a round trip starts roughly 2.7% underwater.  We only
buy a coin whose price bar sequence already proves demand: several
consecutive green bars, a clear drift over the last few bars, fresh
trades in the current batch, and enough real SOL reserve that our order
is neither capped to dust nor late to a nearly-complete curve.  Exits
are mechanical: quick take-profit, tight stop-loss, a trailing stop
once a trade is meaningfully green, and a time stop so a dead position
never squats on one of the five open slots.  One new buy per batch at
most, a cooldown between buys, and a hard cap on simultaneous positions
keep fees from grinding the account down.

The guardrail needs a round trip of at least 0.01 SOL on at least 20
coins, so if the clock (slots since the first batch) runs on and too few
coins have completed a round trip, the entry bar is lowered step by
step rather than failing the minimum bar outright.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
STAKE_LAMPORTS = SOL * 7 // 100       # 0.07 SOL target per position
STRONG_STAKE_LAMPORTS = SOL // 10     # 0.10 SOL when momentum is strong
MIN_BUY_LAMPORTS = SOL // 50          # 0.02 SOL floor (guardrail is 0.01)
MAX_POSITIONS = 4                     # harness cap is 5; keep one spare
BUY_COOLDOWN_SLOTS = 25               # pacing: no machine-gun entries
MAX_BUYS_TOTAL = 70                   # absolute brake on fee churn

# --- entry filter -------------------------------------------------------
MIN_REAL_RESERVE = 3 * SOL            # 3 SOL real: cap allows >= 0.03
MAX_REAL_RESERVE = 70 * SOL           # curve completes near ~85 SOL real
MIN_TRADES_SEEN = 8                   # coin must have a track record
MIN_GREEN_BARS = 3                    # consecutive rising bars required
MIN_DRIFT = 0.15                      # +15% over the lookback bars
MAX_DRIFT = 1.20                      # already vertical: too late, skip
LOOKBACK_BARS = 4
MAX_COIN_AGE_SLOTS = 9000             # stale coins rarely restart cleanly

# --- exit rules ---------------------------------------------------------
TAKE_PROFIT = 0.35                    # +35% bank it; let winners run
STOP_LOSS = -0.05                     # -5% cut it
TRAIL_ARM = 0.15                      # trailing stop arms at +15%
TRAIL_GIVEBACK = 0.08                 # sell if 8% below the peak
MAX_HOLD_SLOTS = 2400                 # ~16 min time stop
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 1500

# --- window / guardrail pacing ------------------------------------------
WINDOW_SLOTS = 54000                  # 6h at ~0.4s per slot
STOP_BUYING_AFTER = 47000
FLATTEN_AFTER = 52000
GUARDRAIL_COINS = 20


class Coin:
    """Per-mint bar history built from the batch event stream."""

    __slots__ = ("mint", "first_slot", "bars", "trades", "last_trade_slot",
                 "bought", "sold", "entry_price", "entry_slot", "peak_price",
                 "buy_pending", "sell_pending")

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.bars = []          # list of (slot, close_price) per batch seen
        self.trades = 0
        self.last_trade_slot = slot
        self.bought = False     # a buy order was sent for this mint
        self.sold = False       # a sell order was sent for this mint
        self.entry_price = 0.0
        self.entry_slot = 0
        self.peak_price = 0.0
        self.buy_pending = False
        self.sell_pending = False


coins = {}
first_slot = None
last_buy_slot = -10 ** 9
buys_sent = 0
round_trips = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def green_streak(bars):
    """Consecutive rising bars ending at the latest bar."""
    streak = 0
    for i in range(len(bars) - 1, 0, -1):
        if bars[i][1] > bars[i - 1][1]:
            streak += 1
        else:
            break
    return streak


def drift(bars, lookback):
    if len(bars) <= lookback or bars[-1 - lookback][1] <= 0:
        return 0.0
    return bars[-1][1] / bars[-1 - lookback][1] - 1.0


def note_fills(batch):
    global round_trips
    for f in batch["fills"]:
        coin = coins.get(f["mint"])
        if coin is None:
            continue
        if f["side"] == "buy":
            coin.buy_pending = False
            if f["status"] != "filled":
                coin.bought = True  # one shot per coin; no fee-burning retries
        else:
            coin.sell_pending = False
            if f["status"] == "filled" and not coin.sold:
                coin.sold = True
                round_trips += 1


def note_events(state, batch):
    """Fold this batch's events into per-coin bars (one bar per batch)."""
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(mint, e["slot"])
            coins[mint] = coin
        if e["event"] == "TradeEvent":
            coin.trades += 1
            coin.last_trade_slot = e["slot"]
            if mint not in touched:
                touched.append(mint)
    for mint in touched:
        coin = coins[mint]
        p = price_of(state.curves.get(mint))
        if p <= 0:
            continue
        if coin.bars and coin.bars[-1][0] == batch["slot"]:
            coin.bars[-1] = (batch["slot"], p)
        else:
            coin.bars.append((batch["slot"], p))
        if len(coin.bars) > 40:
            del coin.bars[:-40]
    return touched


def exit_orders(state, batch, elapsed):
    orders = []
    for mint, holding in state.positions.items():
        coin = coins.get(mint)
        if coin is None or coin.sell_pending:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        p = price_of(curve)
        if p <= 0 or holding.token_amount <= 0:
            continue
        cost_per_token = holding.cost_lamports / holding.token_amount
        if cost_per_token <= 0:
            continue
        pnl = p / cost_per_token - 1.0
        if p > coin.peak_price:
            coin.peak_price = p
        peak_pnl = coin.peak_price / cost_per_token - 1.0 if coin.peak_price else pnl
        held_slots = batch["slot"] - coin.entry_slot if coin.entry_slot else 0
        dead = batch["slot"] - coin.last_trade_slot > 1200 and pnl < 0.02
        reason = (
            elapsed >= FLATTEN_AFTER
            or pnl >= TAKE_PROFIT
            or pnl <= STOP_LOSS
            or (peak_pnl >= TRAIL_ARM and pnl <= peak_pnl - TRAIL_GIVEBACK)
            or held_slots >= MAX_HOLD_SLOTS
            or dead
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            coin.sell_pending = True
    return orders


def entry_order(state, batch, touched, elapsed):
    global last_buy_slot, buys_sent
    if buys_sent >= MAX_BUYS_TOTAL:
        return None
    if batch["slot"] - last_buy_slot < BUY_COOLDOWN_SLOTS:
        return None
    if state.committed_position_count() >= MAX_POSITIONS:
        return None

    # Guardrail pacing: relax the filter late if round trips are short.
    needed = GUARDRAIL_COINS - round_trips - len(state.positions)
    min_green, min_drift, min_trades = MIN_GREEN_BARS, MIN_DRIFT, MIN_TRADES_SEEN
    stop_after = STOP_BUYING_AFTER
    if needed > 0 and elapsed > 25000:
        min_green, min_drift = 2, 0.02
    if needed > 0 and elapsed > 38000:
        min_green, min_drift, min_trades = 1, 0.005, 3
        stop_after = 49500
    if elapsed >= stop_after:
        return None

    best = None
    for mint in touched:
        coin = coins[mint]
        if coin.bought or coin.buy_pending or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if not (MIN_REAL_RESERVE <= curve.real_quote_reserves <= MAX_REAL_RESERVE):
            continue
        if coin.trades < min_trades or len(coin.bars) < LOOKBACK_BARS + 1:
            continue
        if batch["slot"] - coin.first_slot > MAX_COIN_AGE_SLOTS:
            continue
        streak = green_streak(coin.bars)
        if streak < min_green:
            continue
        d = drift(coin.bars, LOOKBACK_BARS)
        if not (min_drift <= d <= MAX_DRIFT):
            continue
        # Latest bar must still be rising, not rolling over.
        if coin.bars[-1][1] <= coin.bars[-2][1]:
            continue
        score = d + 0.02 * streak
        if best is None or score > best[0]:
            best = (score, mint, d)
    if best is None:
        return None

    _, mint, d = best
    cap = state.max_buy_lamports(mint)
    stake = STRONG_STAKE_LAMPORTS if d >= 0.18 else STAKE_LAMPORTS
    amount = min(stake, cap)
    if amount < MIN_BUY_LAMPORTS:
        return None
    if state.free_cash_lamports() < amount + state.tx_fee_lamports():
        return None
    coin = coins[mint]
    coin.bought = True
    coin.buy_pending = True
    coin.entry_price = price_of(state.curves.get(mint))
    coin.peak_price = coin.entry_price
    coin.entry_slot = batch["slot"]
    last_buy_slot = batch["slot"]
    buys_sent += 1
    return {"side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS}


def on_hello(state):
    # hello fixes capital, caps and fees; nothing to precompute beyond
    # noting that orders are answered per batch from here on.
    print(f"hello: capital={state.cash} caps={state.hello['caps']}",
          file=sys.stderr)


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    elapsed = batch["slot"] - first_slot
    note_fills(batch)
    touched = note_events(state, batch)
    orders = exit_orders(state, batch, elapsed)
    buy = entry_order(state, batch, touched, elapsed)
    if buy is not None:
        orders.append(buy)
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
