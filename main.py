"""Flow-following scalp bot for the pump.fun 6-hour paper replay.

Idea: most new bonding-curve coins die quietly; the ones that move show a
burst of many distinct buyers pushing net SOL in over a short slot window
while the curve is still young and small enough that the 1%-of-reserve order
cap still allows a meaningful ticket.  This bot watches that order flow,
buys only into confirmed bursts (not single-wallet pumps), and exits fast:
a hard take-profit, a trailing give-back once meaningfully green, a tight
stop, a momentum-collapse exit, and a time stop.  Late in the window it
relaxes its filters just enough to clear the 20-coin round-trip guardrail.

Deterministic: no clock, no randomness, candidates sorted by (score, mint).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
WINDOW = 90                 # slots of order flow examined (~36 s)
MIN_REAL_SOL = 4.0          # curve must have attracted real SOL already
MAX_REAL_SOL = 70.0         # ...but still be early on the curve
MAX_AGE_SLOTS = 1800        # only young coins (~12 min)
MIN_BUY_VOL_SOL = 1.2       # net burst size inside the window
MIN_BUY_SELL_RATIO = 2.2
MIN_BUYERS = 6              # distinct wallets, kills one-wallet pumps
MIN_TRADES = 10
MIN_RISE = 0.04             # price already moving up in the window
MAX_RISE = 0.45             # ...but not already vertical (chasing tops)
MAX_STAKE_SOL = 0.35
MIN_STAKE_SOL = 0.04
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 4000

# --- exits -------------------------------------------------------------------
TAKE_PROFIT = 0.22
TRAIL_ARM = 0.10            # trailing stop arms once this green
TRAIL_GIVEBACK = 0.09
STOP_LOSS = -0.11
MAX_HOLD_SLOTS = 750        # ~5 min, then take whatever is there
COOLDOWN_SLOTS = 300
MAX_ENTRIES_PER_MINT = 2

# --- guardrail filler ---------------------------------------------------------
# 6 h is ~54_000 slots; if entries are scarce late, loosen up for round trips.
FILLER_START_ELAPSED = 34_000
FILLER_HARD_ELAPSED = 45_000
FILLER_TARGET_ENTRIES = 26


class Coin:
    __slots__ = ("created", "flow", "prices", "last_was_buy")

    def __init__(self, created):
        self.created = created
        self.flow = deque()     # (slot, signed_lamports, user, is_buy)
        self.prices = deque()   # (slot, price)
        self.last_was_buy = False


coins = {}
held_since = {}       # mint -> slot we first saw the position
peak_pnl = {}         # mint -> best estimated pnl ratio seen
entries_made = {}     # mint -> count
last_exit_slot = {}
first_slot = None
total_entries = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value_ratio(state, mint):
    """Estimated net proceeds / cost if we sold the whole position now."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.cost_lamports <= 0:
        return None
    tokens = holding.token_amount
    # Constant-product proceeds against the virtual reserves, less ~1.25% fees.
    gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
    return gross * 0.9875 / holding.cost_lamports - 1.0


def window_stats(coin, slot):
    """Aggregate the flow window ending at `slot`."""
    while coin.flow and coin.flow[0][0] < slot - WINDOW:
        coin.flow.popleft()
    while coin.prices and coin.prices[0][0] < slot - WINDOW:
        coin.prices.popleft()
    buy_vol = sell_vol = 0
    buyers = set()
    trades = 0
    for _, signed, user, is_buy in coin.flow:
        trades += 1
        if is_buy:
            buy_vol += signed
            buyers.add(user)
        else:
            sell_vol -= signed
    rise = 0.0
    if len(coin.prices) >= 2 and coin.prices[0][1] > 0:
        rise = coin.prices[-1][1] / coin.prices[0][1] - 1.0
    return buy_vol, sell_vol, len(buyers), trades, rise


def on_batch(state, batch):
    global first_slot, total_entries
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    caps = state.hello["caps"]
    orders = []
    touched = []

    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            coins[mint] = Coin(slot)
            continue
        if kind != "TradeEvent":
            continue
        coin = coins.get(mint)
        if coin is None:
            curve = state.curves.get(mint)
            coin = Coin(curve.created_slot if curve and curve.created_slot is not None else slot)
            coins[mint] = coin
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
        is_buy = bool(e.get("is_buy"))
        coin.flow.append((slot, amount if is_buy else -amount, e.get("user", ""), is_buy))
        coin.last_was_buy = is_buy
        curve = state.curves.get(mint)
        if curve is not None:
            coin.prices.append((slot, price_of(curve)))
        if mint not in touched:
            touched.append(mint)

    # --- exits first: free the slots before looking for entries -------------
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        held_since.setdefault(mint, slot)
        pnl = sell_value_ratio(state, mint)
        if pnl is None:
            continue
        peak_pnl[mint] = max(peak_pnl.get(mint, pnl), pnl)
        coin = coins.get(mint)
        collapse = False
        if coin is not None:
            buy_vol, sell_vol, _, _, _ = window_stats(coin, slot)
            collapse = sell_vol > buy_vol * 1.5 and sell_vol > SOL // 2 and pnl < 0.03
        reason = (
            pnl >= TAKE_PROFIT
            or pnl <= STOP_LOSS
            or (peak_pnl[mint] >= TRAIL_ARM and pnl <= peak_pnl[mint] - TRAIL_GIVEBACK)
            or slot - held_since[mint] >= MAX_HOLD_SLOTS
            or collapse
        )
        if reason and len(orders) < caps["max_orders_per_batch"]:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            last_exit_slot[mint] = slot
            held_since.pop(mint, None)
            peak_pnl.pop(mint, None)

    # --- entries --------------------------------------------------------------
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Sells sent this batch free their slot only once filled; be conservative.
    free_cash = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    filler = elapsed >= FILLER_START_ELAPSED and total_entries < FILLER_TARGET_ENTRIES
    hard_filler = elapsed >= FILLER_HARD_ELAPSED and total_entries < FILLER_TARGET_ENTRIES

    candidates = []
    for mint in touched:
        if mint in state.positions or mint in pending_mints:
            continue
        if entries_made.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
            continue
        if slot - last_exit_slot.get(mint, -10**9) < COOLDOWN_SLOTS:
            continue
        curve = state.curves.get(mint)
        coin = coins.get(mint)
        if curve is None or coin is None or curve.complete:
            continue
        real_sol = curve.real_quote_reserves / SOL
        age = slot - coin.created
        buy_vol, sell_vol, buyers, trades, rise = window_stats(coin, slot)
        ratio = buy_vol / sell_vol if sell_vol > 0 else 99.0

        if hard_filler:
            ok = (
                1.0 <= real_sol <= 120.0
                and buy_vol >= SOL // 5
                and ratio >= 1.1
                and coin.last_was_buy
            )
        elif filler:
            ok = (
                2.0 <= real_sol <= MAX_REAL_SOL
                and age <= MAX_AGE_SLOTS * 2
                and buy_vol >= SOL // 2
                and ratio >= 1.4
                and buyers >= 3
                and coin.last_was_buy
            )
        else:
            ok = (
                MIN_REAL_SOL <= real_sol <= MAX_REAL_SOL
                and age <= MAX_AGE_SLOTS
                and buy_vol >= int(MIN_BUY_VOL_SOL * SOL)
                and ratio >= MIN_BUY_SELL_RATIO
                and buyers >= MIN_BUYERS
                and trades >= MIN_TRADES
                and MIN_RISE <= rise <= MAX_RISE
                and coin.last_was_buy
            )
        if not ok:
            continue
        cap = state.max_buy_lamports(mint)
        stake = min(cap, int(MAX_STAKE_SOL * SOL))
        if stake < int(MIN_STAKE_SOL * SOL):
            continue
        score = (buy_vol / SOL) * min(ratio, 6.0) * (1.0 + min(rise, 0.4))
        candidates.append((-score, mint, stake))

    candidates.sort()
    for _, mint, stake in candidates:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if free_cash < stake + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free_cash -= stake + tx
        slots_free -= 1
        entries_made[mint] = entries_made.get(mint, 0) + 1
        total_entries += 1
        held_since[mint] = slot

    # Prune dead coins so memory stays flat over 6 hours of creates.
    if len(coins) > 4000:
        for mint in [m for m, c in coins.items()
                     if slot - c.created > 6000 and m not in state.positions][:2000]:
            coins.pop(mint, None)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
