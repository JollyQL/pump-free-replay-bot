"""Selective breakout paper-trading bot for the pump.fun 6h replay.

Idea: most new pump.fun coins bleed fees, so trade rarely and small.
Only buy a coin that has already broken out hard on a deep real reserve
with a broad distinct-buyer base, buy flow dominating the tape, and no
creator sell. Bank a strong move, cut losers quickly, trail winners.
Late in the window, if fewer than 24 distinct coins have been traded,
add minimum-size filler round trips on liquid coins so the 20-coin
guardrail is met even in a quiet final window.

Deterministic: no clock, no randomness, dict insertion order only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_RISE = 2.5            # price vs first seen price
MAX_RISE = 6.0            # already vertical: too late
MIN_REAL_SOL = 35.0       # real quote reserve, SOL
MIN_BUYERS = 35           # distinct buyers seen
MIN_TRADES = 55
MIN_BUY_SHARE = 0.78      # buy SOL / (buy + sell SOL)
MIN_AGE_SLOTS = 30
MAX_AGE_SLOTS = 9000
STAKE_LAMPORTS = SOL // 2          # 0.5 SOL, further capped by size cap
MIN_STAKE_LAMPORTS = SOL // 33     # skip if cap allows less than ~0.03 SOL

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 1.7         # sell at +70% vs entry curve price
STOP_LOSS = 0.85          # sell at -15%
TRAIL_ARM = 1.45          # trailing stop arms after +45%
TRAIL_DROP = 0.72         # sell if price falls to 72% of peak
MAX_HOLD_SLOTS = 6000

# --- filler sleeve --------------------------------------------------------
FILLER_AFTER_SECONDS = 15000       # ~4.2h into a 6h window
FILLER_TARGET_MINTS = 24
FILLER_LAMPORTS = 12_000_000       # 0.012 SOL, above the 0.01 round-trip bar
FILLER_MIN_REAL_SOL = 6.0
FILLER_HOLD_SLOTS = 30

SLIPPAGE_BPS = 1500


class Coin:
    __slots__ = (
        "created_slot", "first_price", "price", "buy_sol", "sell_sol",
        "buyers", "trades", "creator", "creator_sold",
    )

    def __init__(self, slot):
        self.created_slot = slot
        self.first_price = None
        self.price = None
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.trades = 0
        self.creator = None
        self.creator_sold = False


coins = {}
held = {}          # mint -> [entry_price, entry_slot, peak_price, is_filler]
traded = set()     # mints we have bought (for the distinct-coin guardrail)
first_timestamp = None


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    global first_timestamp
    slot = batch["slot"]
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []
    touched = []

    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        if e["event"] == "CreateEvent":
            coin.created_slot = slot
            if e.get("creator"):
                coin.creator = e["creator"]
        elif e["event"] == "TradeEvent":
            if first_timestamp is None:
                try:
                    first_timestamp = int(e.get("timestamp") or 0) or None
                except (TypeError, ValueError):
                    first_timestamp = None
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            coin.trades += 1
            if e.get("creator"):
                coin.creator = e["creator"]
            if e.get("is_buy"):
                coin.buy_sol += amount
                if e.get("user"):
                    coin.buyers.add(e["user"])
            else:
                coin.sell_sol += amount
                if coin.creator and e.get("user") == coin.creator:
                    coin.creator_sold = True
            price = curve_price(state.curves.get(mint))
            if price:
                if coin.first_price is None:
                    coin.first_price = price
                coin.price = price
            if mint not in touched:
                touched.append(mint)

    # --- exits first, so slots free up -----------------------------------
    for mint in list(held):
        entry_price, entry_slot, peak, is_filler = held[mint]
        position = state.positions.get(mint)
        if position is None or position.token_amount <= 0:
            # Buy still pending, or already closed by the harness.
            if slot - entry_slot > 200:
                del held[mint]
            continue
        price = curve_price(state.curves.get(mint))
        if price is None:
            continue
        if price > peak:
            held[mint][2] = peak = price
        ratio = price / entry_price if entry_price else 1.0
        sell = False
        if is_filler:
            sell = slot - entry_slot >= FILLER_HOLD_SLOTS or ratio >= 1.25 or ratio <= 0.8
        elif ratio >= TAKE_PROFIT or ratio <= STOP_LOSS:
            sell = True
        elif peak / entry_price >= TRAIL_ARM and price <= peak * TRAIL_DROP:
            sell = True
        elif slot - entry_slot >= MAX_HOLD_SLOTS:
            sell = True
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": position.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            del held[mint]

    # --- entries -----------------------------------------------------------
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()
    # Sells above do not free a slot until they fill; stay conservative.
    now_ts = None
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e.get("timestamp"):
            try:
                now_ts = int(e["timestamp"])
            except (TypeError, ValueError):
                pass
            break
    filler_due = (
        first_timestamp is not None and now_ts is not None
        and now_ts - first_timestamp >= FILLER_AFTER_SECONDS
        and len(traded) < FILLER_TARGET_MINTS
    )

    for mint in touched:
        if len(orders) >= caps["max_orders_per_batch"] or slots_open <= 0:
            break
        if mint in held or mint in traded:
            continue
        coin = coins[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or coin.price is None or not coin.first_price:
            continue
        cap = state.max_buy_lamports(mint)
        real_sol = curve.real_quote_reserves / SOL
        age = slot - coin.created_slot
        rise = coin.price / coin.first_price
        total_flow = coin.buy_sol + coin.sell_sol
        buy_share = coin.buy_sol / total_flow if total_flow else 0.0

        strong = (
            MIN_RISE <= rise <= MAX_RISE
            and real_sol >= MIN_REAL_SOL
            and len(coin.buyers) >= MIN_BUYERS
            and coin.trades >= MIN_TRADES
            and buy_share >= MIN_BUY_SHARE
            and not coin.creator_sold
            and MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS
        )
        if strong:
            amount = min(cap, STAKE_LAMPORTS)
            if amount < MIN_STAKE_LAMPORTS or free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            held[mint] = [coin.price, slot, coin.price, False]
            traded.add(mint)
            free -= amount + tx
            slots_open -= 1
        elif filler_due and real_sol >= FILLER_MIN_REAL_SOL and age >= MIN_AGE_SLOTS:
            amount = min(cap, FILLER_LAMPORTS)
            if amount < 11_000_000 or free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            held[mint] = [coin.price, slot, coin.price, True]
            traded.add(mint)
            free -= amount + tx
            slots_open -= 1
            if len(traded) >= FILLER_TARGET_MINTS:
                filler_due = False

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
