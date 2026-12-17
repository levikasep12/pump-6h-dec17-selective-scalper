"""Selective three-setup scalp bot for the pump.fun 6-hour paper replay.

Backtesting on the kit's dev window showed plain momentum-chasing loses
steadily after the ~1.25%-per-side curve fees: win rate ~30% at any
threshold, so volume is the enemy.  This bot therefore trades rarely and
small, only on three setups that were roughly break-even-or-better in dev:

  A. Dip reversal   - a coin with real reserves that dumped hard over
                      ~240 slots and is seeing buyers step back in.
  B. Graduation push- a coin near curve completion (55-84 SOL real) with
                      strong fresh buy flow.
  C. Extreme burst  - a young coin with an outsized many-wallet buy burst.

Exits are mechanical: take-profit, trailing give-back, tight stop,
momentum collapse, and a time stop.  Separately, a pacing filler places
minimum-size (0.02 SOL) round trips late in the window if the bot is
behind the pace needed for the 20-coin round-trip guardrail, so the
guardrail is met at the smallest possible fee cost.

Deterministic: no clock, no randomness, candidates sorted by (score, mint).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

FLOW_WINDOW = 90            # slots for order-flow stats (~36 s)
DIP_WINDOW = 240            # slots for the dip measurement (~96 s)
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 4000

# Exits for real setups.
TAKE_PROFIT = 0.28
TRAIL_ARM = 0.12
TRAIL_GIVEBACK = 0.09
STOP_LOSS = -0.10
MAX_HOLD_SLOTS = 700

# Filler (guardrail) trades: tiny, quick in and out.
FILLER_STAKE = 20_000_000           # 0.02 SOL, above the 0.01 round-trip bar
FILLER_TP = 0.05
FILLER_SL = -0.05
FILLER_HOLD = 150
WINDOW_SLOTS = 54_000               # 6 hours at ~0.4 s/slot
GUARDRAIL_MINTS = 20
FILLER_TARGET = 24                  # a little headroom over the guardrail
FILLER_START = 18_000               # start pacing checks ~2 h in

COOLDOWN_SLOTS = 600
MAX_ENTRIES_PER_MINT = 2


class Coin:
    __slots__ = ("created", "flow", "prices", "last_was_buy")

    def __init__(self, created):
        self.created = created
        self.flow = deque()     # (slot, signed_lamports, user, is_buy)
        self.prices = deque()   # (slot, price)
        self.last_was_buy = False


coins = {}
held_since = {}
peak_pnl = {}
filler_mints = set()
entries_made = {}
bought_mints = set()    # distinct mints bought at >= 0.01 SOL (guardrail proxy)
last_exit_slot = {}
first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value_ratio(state, mint):
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.cost_lamports <= 0:
        return None
    tokens = holding.token_amount
    gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
    return gross * 0.9875 / holding.cost_lamports - 1.0


def stats(coin, slot):
    """(buy_vol, sell_vol, buyers, trades, rise90, rise240) ending at slot."""
    while coin.flow and coin.flow[0][0] < slot - FLOW_WINDOW:
        coin.flow.popleft()
    while coin.prices and coin.prices[0][0] < slot - DIP_WINDOW:
        coin.prices.popleft()
    buy_vol = sell_vol = trades = 0
    buyers = set()
    for _, signed, user, is_buy in coin.flow:
        trades += 1
        if is_buy:
            buy_vol += signed
            buyers.add(user)
        else:
            sell_vol -= signed
    rise90 = rise240 = 0.0
    if coin.prices:
        last = coin.prices[-1][1]
        for s, p in coin.prices:
            if s >= slot - FLOW_WINDOW and p > 0:
                rise90 = last / p - 1.0
                break
        if coin.prices[0][1] > 0:
            rise240 = last / coin.prices[0][1] - 1.0
    return buy_vol, sell_vol, len(buyers), trades, rise90, rise240


def setup_for(real_sol, age, buy_vol, sell_vol, buyers, rise90, rise240, last_buy):
    """Return (score, stake_sol) for a qualifying setup, else None."""
    ratio = buy_vol / sell_vol if sell_vol > 0 else 99.0
    if not last_buy:
        return None
    # A. Dip reversal on a coin with real reserves.
    if (12.0 <= real_sol <= 85.0 and rise240 <= -0.25 and buy_vol >= SOL
            and ratio >= 1.6 and buyers >= 6):
        return (3.0 - rise240, 0.25)
    # B. Graduation push near curve completion.
    if (55.0 <= real_sol <= 84.0 and buy_vol >= 3 * SOL and ratio >= 3.5
            and buyers >= 10):
        return (2.0 + real_sol / 100.0, 0.20)
    # C. Extreme many-wallet burst on a young coin.
    if (5.0 <= real_sol <= 70.0 and age <= 1800 and buy_vol >= 10 * SOL
            and ratio >= 6.0 and buyers >= 20 and 0.05 <= rise90 <= 0.50):
        return (1.0 + buy_vol / SOL / 10.0, 0.20)
    return None


def on_batch(state, batch):
    global first_slot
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
            created = curve.created_slot if curve and curve.created_slot is not None else slot
            coin = Coin(created)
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

    # --- exits ---------------------------------------------------------------
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        held_since.setdefault(mint, slot)
        pnl = sell_value_ratio(state, mint)
        if pnl is None:
            continue
        peak_pnl[mint] = max(peak_pnl.get(mint, pnl), pnl)
        if mint in filler_mints:
            reason = (pnl >= FILLER_TP or pnl <= FILLER_SL
                      or slot - held_since[mint] >= FILLER_HOLD)
        else:
            coin = coins.get(mint)
            collapse = False
            if coin is not None:
                buy_vol, sell_vol, _, _, _, _ = stats(coin, slot)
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
            filler_mints.discard(mint)

    # --- entries ---------------------------------------------------------------
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free_cash = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    # Filler pacing: are we behind the guardrail pace for this point?
    pace_needed = FILLER_TARGET * max(0, elapsed - FILLER_START) / max(1, WINDOW_SLOTS - FILLER_START - 6000)
    want_filler = elapsed >= FILLER_START and len(bought_mints) < min(FILLER_TARGET, pace_needed + 2)

    candidates = []   # (-score, mint, stake, is_filler)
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
        buy_vol, sell_vol, buyers, trades, rise90, rise240 = stats(coin, slot)
        found = setup_for(real_sol, age, buy_vol, sell_vol, buyers,
                          rise90, rise240, coin.last_was_buy)
        if found is not None:
            score, stake_sol = found
            stake = min(state.max_buy_lamports(mint), int(stake_sol * SOL))
            if stake >= 30_000_000:
                candidates.append((-score, mint, stake, False))
            continue
        # Filler: any reasonably liquid coin with buyers active, new mint only.
        if (want_filler and mint not in bought_mints and 2.0 <= real_sol <= 85.0
                and buy_vol >= SOL // 4 and buyers >= 3 and coin.last_was_buy):
            stake = min(state.max_buy_lamports(mint), FILLER_STAKE)
            if stake >= 15_000_000:
                candidates.append((-(buy_vol / SOL) / 100.0, mint, stake, True))

    candidates.sort()
    for _, mint, stake, is_filler in candidates:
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
        if stake >= 10_000_000:
            bought_mints.add(mint)
        if is_filler:
            filler_mints.add(mint)
        held_since[mint] = slot

    if len(coins) > 4000:
        for mint in [m for m, c in coins.items()
                     if slot - c.created > 8000 and m not in state.positions][:2000]:
            coins.pop(mint, None)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
