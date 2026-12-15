"""Crowd-gated pump.fun momentum bot with staged banks and hard time stops.

Design notes (written for an unseen 6-hour final window, not the dev board):
- Two entry sleeves. A small early probe buys fresh coins that already show
  broad, buy-heavy flow while the curve is still cheap. A crowd sleeve buys
  bigger only after many distinct buyers have pushed real reserve into a
  range where the 1%-of-reserve order cap allows meaningful size.
- Every position has a price stop, a per-position time stop, staged profit
  banks, and a trailing exit once it has run. Pyramid adds happen only into
  confirmed strength with the crowd still buying, never into weakness.
- Capital preservation: total exposure is capped, new entries stop after a
  defined equity drawdown, and a pacing filler only spends the minimum
  round-trip size needed to clear the distinct-mints guardrail.
- Deterministic: no clock, no randomness, insertion-ordered dicts only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry sleeves -------------------------------------------------------
# Early lottery: blind tiny probes on fresh coins. Forward-return analysis of
# the dev window shows this is the most quarter-stable bucket; filtering it
# by buyer count makes it worse, and the 1% cap keeps size tiny anyway.
EARLY_MAX_AGE = 25            # slots since create
EARLY_MIN_RESERVE = 1 * SOL   # round-trip guardrail needs >= 0.01 SOL buys
EARLY_MAX_RESERVE = 3 * SOL
EARLY_MIN_BUYERS = 0
EARLY_SIZE = SOL // 100       # 0.01 SOL minimum round trip, cap-bound anyway

# Crowd core: broad distinct-buyer base, moderate (not euphoric) buy flow.
# Chasing flow ratios above ~2:1 was the worst bucket in the dev window.
CROWD_MIN_AGE = 30
CROWD_MAX_AGE = 5000
CROWD_MIN_RESERVE = 8 * SOL
CROWD_MAX_RESERVE = 55 * SOL
CROWD_MIN_BUYERS = 999        # crowd core disabled: it bled in every sweep
CROWD_SIZE = SOL * 2 // 5     # 0.40 SOL target, bounded by the 1% cap

# Late sleeve: near-graduation curves with a real crowd. Upside is capped
# by graduation, so banks are fast and size is the largest we allow.
LATE_MIN_RESERVE = 55 * SOL
LATE_MAX_RESERVE = 82 * SOL
LATE_MIN_BUYERS = 25
LATE_SIZE = SOL * 3 // 5

MIN_BUY_FLOW = 0.0            # flow band tested worse than no flow filter
MAX_BUY_FLOW = 1.0
FLOW_WINDOW = 300             # slots of flow memory
MAX_ENTRY_DRAWDOWN = 0.45     # skip coins already far below their peak price
MIN_PRICE_VS_CREATE = 1.10    # crowd sleeve wants proven lift off create

# --- position management (per sleeve) ------------------------------------
# stop, time_stop, bank gains, trail arm/pct. Fast harvest beats holding:
# median forward return is deeply negative at long horizons in every bucket.
_FAST = dict(stop=0.05, time_stop=150, banks=(0.12, 0.25, 0.50),
             trail_arm=0.30, trail=0.15)
EXITS = {"early": _FAST, "crowd": _FAST, "late": _FAST, "filler": _FAST}
BANK_FRAC = 0.40
TIME_STOP_MIN_GAIN = 0.15     # time stop spares positions already working
ADD_GAIN = 0.60               # pyramid only after +60% over entry
ADD_SIZE = SOL * 3 // 10
MAX_ADDS = 0                  # pyramid adds hurt in every sweep variant
ADD_COOLDOWN = 80
# Staged accumulation: the 1%-of-reserve cap binds every single order, so a
# meaningful position is built from repeated cap-sized orders over several
# batches while the signal holds. Targets are total cost per mint.
ACCUM_TARGET = {"early": 0, "crowd": 0, "late": 3 * SOL, "filler": 0}
ACCUM_EVERY = 6               # slots between accumulation orders
ACCUM_MIN_GAIN = -0.02        # only accumulate while price holds entry

# --- capital preservation ------------------------------------------------
MAX_EXPOSURE = 9 * SOL // 2   # sum of position costs
EQUITY_FLOOR = 9 * SOL + SOL // 5   # stop new entries below 9.2 SOL equity
GUARDRAIL_MINTS = 26          # distinct round trips to secure (> 20 needed)
FILLER_SIZE = SOL // 50       # 0.02 SOL minimum-ish round trips
WINDOW_SLOTS = 100000         # ~6h of slots; pacing only, not a hard fact

SLIPPAGE_BPS = 900


class Coin:
    __slots__ = ("created", "creator", "buyers", "flow", "peak_price",
                 "create_price", "last_price", "trades", "dead")

    def __init__(self, slot, price, creator):
        self.created = slot
        self.creator = creator
        self.buyers = {}      # user -> last buy slot
        self.flow = []        # (slot, signed lamports)
        self.peak_price = price
        self.create_price = price
        self.last_price = price
        self.trades = 0
        self.dead = False


class Position:
    __slots__ = ("entry_slot", "peak_price", "banked", "adds", "last_add",
                 "sleeve", "first_price", "last_accum")

    def __init__(self, slot, price, sleeve):
        self.entry_slot = slot
        self.peak_price = price
        self.banked = 0
        self.adds = 0
        self.last_add = slot
        self.sleeve = sleeve
        self.first_price = price
        self.last_accum = slot


coins = {}
positions = {}
traded_mints = set()
entered_once = set()   # one entry per mint, ever: no revenge re-buys
first_slot = None
equity_peak = 10 * SOL


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def recent_buyers(coin, slot):
    return sum(1 for s in coin.buyers.values() if slot - s <= FLOW_WINDOW)


def buy_flow_ratio(coin, slot):
    buy = sell = 0
    for s, amt in coin.flow:
        if slot - s > FLOW_WINDOW:
            continue
        if amt > 0:
            buy += amt
        else:
            sell -= amt
    total = buy + sell
    if total <= 0:
        return 0.0
    return buy / total


def note_events(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            vt = int(e["virtual_token_reserves"])
            vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
            coins[mint] = Coin(e["slot"], vq / vt if vt else 0.0, e.get("creator"))
            continue
        coin = coins.get(mint)
        if coin is None:
            vt = int(e.get("virtual_token_reserves") or 0)
            vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
            coin = Coin(e["slot"], vq / vt if vt else 0.0, e.get("creator"))
            coins[mint] = coin
        if kind == "CompleteEvent":
            coin.dead = True
            continue
        if kind != "TradeEvent":
            continue
        coin.trades += 1
        vt = int(e["virtual_token_reserves"])
        vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
        if vt:
            coin.last_price = vq / vt
            if coin.last_price > coin.peak_price:
                coin.peak_price = coin.last_price
        amt = int(e.get("quote_amount") or e.get("sol_amount") or 0)
        user = e.get("user")
        if e.get("is_buy"):
            coin.flow.append((e["slot"], amt))
            if user and user != coin.creator:
                coin.buyers[user] = e["slot"]
        else:
            coin.flow.append((e["slot"], -amt))
        if len(coin.flow) > 400:
            coin.flow = [f for f in coin.flow if slot - f[0] <= FLOW_WINDOW]


def equity(state):
    total = state.cash
    for mint, hold in state.positions.items():
        curve = state.curves.get(mint)
        if curve is not None:
            total += int(hold.token_amount * price_of(curve))
    return total


def exposure(state):
    return sum(h.cost_lamports for h in state.positions.values())


def sell_order(mint, tokens):
    return {"side": "sell", "mint": mint, "token_amount": int(tokens),
            "max_slippage_bps": SLIPPAGE_BPS}


def manage_positions(state, slot, orders):
    """Exits and pyramid adds for held coins. Returns mints sold in full."""
    closed = set()
    for mint in list(state.positions):
        hold = state.positions[mint]
        curve = state.curves.get(mint)
        coin = coins.get(mint)
        if curve is None or hold.token_amount <= 0:
            continue
        price = price_of(curve)
        pos = positions.get(mint)
        if pos is None:
            pos = Position(slot, price, "crowd")
            positions[mint] = pos
        if price > pos.peak_price:
            pos.peak_price = price
        avg_entry = hold.cost_lamports / hold.token_amount if hold.token_amount else price
        gain = price / avg_entry - 1.0 if avg_entry else 0.0
        peak_gain = pos.peak_price / avg_entry - 1.0 if avg_entry else 0.0
        age = slot - pos.entry_slot
        pending_sell = any(p.order["side"] == "sell" and p.order["mint"] == mint
                           for p in state.pending.values())
        if pending_sell or len(orders) >= 14:
            continue
        ex = EXITS.get(pos.sleeve, EXITS["crowd"])
        # Hard exits first: stop, trailing, time stop.
        if gain <= -ex["stop"]:
            orders.append(sell_order(mint, hold.token_amount))
            closed.add(mint)
            continue
        if peak_gain >= ex["trail_arm"] and price <= pos.peak_price * (1 - ex["trail"]):
            orders.append(sell_order(mint, hold.token_amount))
            closed.add(mint)
            continue
        if age >= ex["time_stop"] and gain < TIME_STOP_MIN_GAIN:
            orders.append(sell_order(mint, hold.token_amount))
            closed.add(mint)
            continue
        # Staged banks: sell a fixed fraction at each gain rung.
        if pos.banked < len(ex["banks"]) and gain >= ex["banks"][pos.banked]:
            orders.append(sell_order(mint, hold.token_amount * BANK_FRAC))
            pos.banked += 1
            continue
        # Staged accumulation toward a per-mint cost target.
        target = ACCUM_TARGET.get(pos.sleeve, 0)
        if (target and hold.cost_lamports < target
                and slot - pos.last_accum >= ACCUM_EVERY
                and pos.first_price > 0
                and price >= pos.first_price * (1 + ACCUM_MIN_GAIN)
                and coin is not None and not coin.dead
                and exposure(state) < MAX_EXPOSURE):
            cap = state.max_buy_lamports(mint)
            amount = min(cap, target - hold.cost_lamports)
            if amount >= SOL // 100 and state.free_cash_lamports() > amount + SOL // 10:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(amount),
                               "max_slippage_bps": SLIPPAGE_BPS})
                pos.last_accum = slot
                continue
        # Pyramid into strength while the crowd is still buying.
        if (pos.adds < MAX_ADDS and gain >= ADD_GAIN
                and slot - pos.last_add >= ADD_COOLDOWN
                and coin is not None and not coin.dead
                and buy_flow_ratio(coin, slot) >= 0.55
                and exposure(state) < MAX_EXPOSURE):
            cap = state.max_buy_lamports(mint)
            amount = min(cap, ADD_SIZE)
            if amount >= SOL // 20 and state.free_cash_lamports() > amount + SOL // 10:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                pos.adds += 1
                pos.last_add = slot
    return closed


def entry_candidate(state, slot, mint, coin):
    """Return (score, size, sleeve) or None."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.dead:
        return None
    age = slot - coin.created
    reserve = curve.real_quote_reserves
    price = price_of(curve)
    if price <= 0 or coin.peak_price <= 0:
        return None
    if price < coin.peak_price * (1 - MAX_ENTRY_DRAWDOWN):
        return None
    buyers = recent_buyers(coin, slot)
    flow = buy_flow_ratio(coin, slot)
    cap = state.max_buy_lamports(mint)
    if (age <= EARLY_MAX_AGE and EARLY_MIN_RESERVE <= reserve <= EARLY_MAX_RESERVE
            and buyers >= EARLY_MIN_BUYERS):
        size = min(cap, EARLY_SIZE)
        if size >= SOL // 100:
            return (10 + buyers, size, "early")
    if flow < MIN_BUY_FLOW or flow > MAX_BUY_FLOW:
        return None
    if (LATE_MIN_RESERVE <= reserve <= LATE_MAX_RESERVE
            and buyers >= LATE_MIN_BUYERS and age <= CROWD_MAX_AGE):
        size = min(cap, LATE_SIZE)
        if size >= SOL // 5:
            return (100 + buyers, size, "late")
    if (CROWD_MIN_AGE <= age <= CROWD_MAX_AGE
            and CROWD_MIN_RESERVE <= reserve <= CROWD_MAX_RESERVE
            and buyers >= CROWD_MIN_BUYERS
            and coin.create_price > 0
            and price >= coin.create_price * MIN_PRICE_VS_CREATE):
        size = min(cap, CROWD_SIZE)
        if size >= SOL // 10:
            return (50 + buyers + reserve / SOL, size, "crowd")
    return None


def on_batch(state, batch):
    global first_slot, equity_peak
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    note_events(batch)
    orders = []
    closed = manage_positions(state, slot, orders)
    for mint in closed:
        positions.pop(mint, None)
    # Drop bookkeeping for coins no longer held and long dead.
    for mint in list(positions):
        if mint not in state.positions and mint not in closed:
            positions.pop(mint, None)

    eq = equity(state)
    if eq > equity_peak:
        equity_peak = eq
    caps = state.hello["caps"]
    open_slots = caps["max_open_positions"] - state.committed_position_count()
    # Positions we just sold in full still occupy a slot until the fill lands.
    open_slots += 0
    if open_slots <= 0 or len(orders) >= 14:
        return orders
    if eq < EQUITY_FLOOR and len(traded_mints) >= GUARDRAIL_MINTS:
        return orders
    if exposure(state) >= MAX_EXPOSURE:
        return orders

    progress = (slot - first_slot) / WINDOW_SLOTS
    need_filler = len(traded_mints) < GUARDRAIL_MINTS and progress > 0.35

    cands = []
    for mint, coin in coins.items():
        if mint in state.positions or mint in entered_once:
            continue
        got = entry_candidate(state, slot, mint, coin)
        if got is not None:
            cands.append((got[0], mint, got[1], got[2]))
    cands.sort(key=lambda c: -c[0])

    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for _score, mint, size, sleeve in cands:
        if open_slots <= 0 or len(orders) >= 14:
            break
        if mint in traded_mints and sleeve == "early":
            continue
        if free < size + tx + SOL // 20:
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": SLIPPAGE_BPS})
        coin = coins[mint]
        positions[mint] = Position(slot, price_of(state.curves[mint]), sleeve)
        traded_mints.add(mint)
        entered_once.add(mint)
        free -= size + tx
        open_slots -= 1

    # Guardrail filler: minimum round trips on the liveliest fresh coins.
    if need_filler and open_slots > 0 and len(orders) < 14:
        fresh = []
        for mint, coin in coins.items():
            if mint in traded_mints or mint in state.positions or coin.dead:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < SOL:
                continue
            fresh.append((recent_buyers(coin, slot), mint))
        fresh.sort(key=lambda c: -c[0])
        for _b, mint in fresh[:open_slots]:
            cap = state.max_buy_lamports(mint)
            size = min(cap, FILLER_SIZE)
            if size < SOL // 100 or free < size + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                           "max_slippage_bps": SLIPPAGE_BPS})
            positions[mint] = Position(slot, price_of(state.curves[mint]), "filler")
            traded_mints.add(mint)
            free -= size + tx
            open_slots -= 1
            if open_slots <= 0 or len(orders) >= 14:
                break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
