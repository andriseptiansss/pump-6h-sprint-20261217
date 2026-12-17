import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
# a fresh pump curve starts near 30 SOL virtual quote over 1.073b tokens
# (token amounts carry 6 decimals, quote is lamports)
START_PRICE = 30_000_000_000.0 / 1_073_000_000_000_000.0

STAKE = SOL * 12 // 100        # 0.12 SOL a trade, cap permitting
MIN_BUY = SOL // 50            # 0.02 SOL, safely over the 0.01 guardrail
MAX_AGE_SLOTS = 6000           # about forty minutes old at most
MIN_TRADES = 10
MIN_BUYERS = 6
PEAK_MULT = 3.0                # the coin already ran 3x at some point...
DIP = 0.6                      # ...and has since fallen to 60% of that peak
MIN_BUY_SHARE = 0.5
TAKE_PROFIT = 1.25             # bank the bounce, don't wait around
STOP_LOSS = 0.9
TRAIL_ARM = 99.0               # trailing stops kept cutting the winners in backtest
TRAIL_DROP = 0.72
MAX_HOLD_SLOTS = 1200
DEAD_SLOTS = 1500

stats = {}      # mint -> dict of what we have seen
bought = set()  # never re-enter a mint
entry_slot = {}
peak = {}


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    slot = batch["slot"]
    caps = state.hello["caps"]
    for e in batch["events"]:
        mint = e["mint"]
        s = stats.get(mint)
        if s is None:
            s = stats[mint] = {
                "born": e["slot"] if e["event"] == "CreateEvent" else None,
                "trades": 0, "buy_vol": 0, "sell_vol": 0,
                "buyers": set(), "last_trade": e["slot"],
                "hist": deque(), "peak_price": 0.0,
            }
        if e["event"] == "CreateEvent":
            s["born"] = e["slot"]
        elif e["event"] == "TradeEvent":
            s["trades"] += 1
            s["last_trade"] = e["slot"]
            amt = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if str(e.get("is_buy")) in ("True", "true", "1"):
                s["buy_vol"] += amt
                if e.get("user"):
                    s["buyers"].add(e["user"])
            else:
                s["sell_vol"] += amt
            curve = state.curves.get(mint)
            if curve is not None:
                p = price_of(curve)
                if p > 0:
                    s["peak_price"] = max(s["peak_price"], p)
                    s["hist"].append((e["slot"], p))
                    while s["hist"] and s["hist"][0][0] < e["slot"] - 400:
                        s["hist"].popleft()

    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}
    pending_buy = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}

    # exits first, they free up slots
    for mint, hold in list(state.positions.items()):
        if mint in pending_sell:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or hold.token_amount <= 0:
            continue
        p = price_of(curve)
        if p <= 0 or hold.cost_lamports <= 0:
            continue
        entry = hold.cost_lamports / hold.token_amount
        peak[mint] = max(peak.get(mint, p), p)
        s = stats.get(mint, {})
        held = slot - entry_slot.get(mint, slot)
        reason = (
            p >= TAKE_PROFIT * entry
            or p <= STOP_LOSS * entry
            or (peak[mint] >= TRAIL_ARM * entry and p <= TRAIL_DROP * peak[mint])
            or held >= MAX_HOLD_SLOTS
            or slot - s.get("last_trade", slot) >= DEAD_SLOTS
        )
        if reason and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": hold.token_amount,
                           "max_slippage_bps": 800})
            pending_sell.add(mint)

    slots_free = caps["max_open_positions"] - state.committed_position_count() + len(pending_sell & set(state.positions))
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    if slots_free <= 0:
        return orders

    # entries: young, moving up, buyers actually showing up
    seen = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in seen:
            seen.append(mint)
    for mint in seen:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in bought or mint in pending_buy or mint in state.positions:
            continue
        s = stats.get(mint)
        curve = state.curves.get(mint)
        if s is None or curve is None or curve.complete or s["born"] is None:
            continue
        age = slot - s["born"]
        if age < 20 or age > MAX_AGE_SLOTS:
            continue
        if s["trades"] < MIN_TRADES or len(s["buyers"]) < MIN_BUYERS:
            continue
        total_vol = s["buy_vol"] + s["sell_vol"]
        if total_vol <= 0 or s["buy_vol"] / total_vol < MIN_BUY_SHARE:
            continue
        p = price_of(curve)
        # chasing a pump two slots late just made us exit liquidity in
        # backtest. buying the dip after a real run was the only thing
        # that survived fees and latency.
        if s["peak_price"] < PEAK_MULT * START_PRICE:
            continue
        if p > DIP * s["peak_price"] or p < 1.2 * START_PRICE:
            continue
        if s["hist"] and p < 0.9 * s["hist"][0][1]:  # not in freefall right now
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, STAKE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 500})
        bought.add(mint)
        entry_slot[mint] = slot
        peak[mint] = p
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
