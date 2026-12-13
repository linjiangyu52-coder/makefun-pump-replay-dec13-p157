"""Launch-sniper paper bot for the pump.fun 6h replay.

Protocol: agent-fun/replay/v2. The harness sends a hello, then one
batch per slot; we answer each batch with orders. Everything is
decided from the batch events and the slot clock in the replay
itself -- no wall clock, no network, no randomness -- so two
executions agree byte for byte.

Earlier versions of this bot chased confirmed momentum and
pyramided into strength; on the dev tape that churned through
hundreds of coins and fees plus stop-outs ate the capital. What
survived testing is narrow: snipe launches whose opening tape
looks honest, scale in a little while the launch is still young,
and leave quickly.

A launch qualifies in its first slots when the creator put a
modest amount of SOL in at creation (not nothing, not a whale
bundle), a handful of other wallets bought, selling is still a
small share of flow, real reserves are in a middle band, and the
price has not already run away from its create price. A creator
sell at any point ends the trade at once.

A signal becomes a persistent buy intent: the probe is re-sent
each batch with tight buy slippage, so a fill that jumped during
the two-slot latency is refused for free instead of chased, and
the probe lands on a dip or a flat tape. The intent expires if
price runs too far from the signal or falls through the floor.
Once in, the position scales in with capped tranches while the
launch is young and the mark is still near entry, up to a small
per-mint cost cap. Exits are mechanical: a wide stop (probes are
small; launches wobble), an early-arming trailing stop, a hard
take-profit, a short time stop, a dead-curve exit, and the
creator-sell exit. Sells go out wide so exits always land.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- launch sniper sleeve --------------------------------------------------
SNIPER_MAX_AGE = 6            # slots after creation
SNIPER_MIN_REAL = 0.7         # SOL of real reserves
SNIPER_MAX_REAL = 7.0
SNIPER_MIN_DEV_BUY = 0.25     # creator buy in the create slot, SOL
SNIPER_MAX_DEV_BUY = 1.5
SNIPER_MIN_BUYERS = 1         # non-creator buyers
SNIPER_MAX_BUYERS = 12        # more than this smells bundled
SNIPER_MIN_TRADES = 3
SNIPER_MAX_SELL_SHARE = 0.25
SNIPER_MAX_RUNUP = 2.0        # price vs create price

# --- sizing / pyramid --------------------------------------------------------
MIN_BUY_SOL = 0.011
PROBE_MAX_SOL = 0.05
ADD_MAX_SOL = 0.05
MAX_POSITION_SOL = 0.18
MAX_EXPOSURE_SOL = 4.5        # summed cost of open positions
ADD_COOLDOWN = 2              # slots between adds on one mint
ADD_MIN_GAIN = 0.05
ADD_MIN_PEAK = 0.18
ADD_PULLBACK = 0.08           # adds only into green positions
ADD_MIN_BUY_SHARE = 0.55      # trailing-window buy share to add
FLOW_WINDOW = 90
MAX_ADDS = 16

# --- exits -------------------------------------------------------------------
STOP_LOSS = -0.30
TRAIL_ARM = 0.12
TRAIL_GAP = 0.06
HARD_TAKE = 0.55
TIME_STOP_SLOTS = 300
DEAD_SLOTS = 600
REENTRY_COOLDOWN = 600
MAX_ENTRIES_PER_MINT = 2

BUY_SLIPPAGE_BPS = 100
# A buy refused for slippage pays nothing, so a signal becomes a
# persistent intent: re-send the probe each batch with tight
# slippage until it fills on a dip or a flat tape, the signal
# expires, or price runs too far from the signal to chase.
INTENT_SLOTS = 90
INTENT_MAX_RISE = 0.35
INTENT_MAX_DROP = 0.30
SELL_SLIPPAGE_BPS = 10000


class Mint:
    __slots__ = (
        "created_slot", "creator", "dev_buy", "dev_sold",
        "first_price", "last_price", "last_trade_slot", "trades",
        "buyers", "buy_sol", "sell_sol", "flow",
        "entry_slot", "adds", "last_add_slot", "peak_gain",
        "cooldown_until", "entries", "sniped",
        "intent_until", "intent_price", "intent_score", "intent_sniped", "intent_amount",
    )

    def __init__(self, slot, price):
        self.created_slot = slot
        self.creator = None
        self.dev_buy = 0
        self.dev_sold = False
        self.first_price = price
        self.last_price = price
        self.last_trade_slot = slot
        self.trades = 0
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.flow = deque()       # (slot, signed_sol, is_buy, price, user)
        self.entry_slot = None
        self.adds = 0
        self.last_add_slot = -10 ** 9
        self.peak_gain = 0.0
        self.cooldown_until = -1
        self.entries = 0
        self.sniped = False
        self.intent_until = -1
        self.intent_price = 0.0
        self.intent_score = 0.0
        self.intent_sniped = False
        self.intent_amount = 0.0


mints = {}
active = {}        # mint -> last trade slot, for cheap candidate scans


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def mark_gain(state, mint):
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.cost_lamports <= 0:
        return 0.0
    value = holding.token_amount * price_of(curve)
    return value / holding.cost_lamports - 1.0


def flow_stats(m, slot, window):
    """(buys, buyers, net_sol, buy_share, rise, near_high) over a window."""
    cutoff = slot - window
    while m.flow and m.flow[0][0] < slot - max(window, FLOW_WINDOW):
        m.flow.popleft()
    buys = 0
    buyers = set()
    buy_sol = 0
    sell_sol = 0
    first_price = None
    high = 0.0
    for fslot, signed, is_buy, price, user in m.flow:
        if fslot < cutoff:
            continue
        if first_price is None:
            first_price = price
        if price > high:
            high = price
        if is_buy:
            buys += 1
            buy_sol += signed
            if user:
                buyers.add(user)
        else:
            sell_sol -= signed
    total = buy_sol + sell_sol
    share = buy_sol / total if total > 0 else 0.0
    rise = (m.last_price / first_price - 1.0) if first_price else 0.0
    near_high = (m.last_price / high) if high > 0 else 0.0
    return buys, len(buyers), buy_sol - sell_sol, share, rise, near_high


def observe(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        price = price_of(state.curves.get(mint))
        m = mints.get(mint)
        if m is None:
            m = Mint(slot, price)
            mints[mint] = m
        if price > 0:
            if m.first_price <= 0:
                m.first_price = price
            m.last_price = price
        if e["event"] == "CreateEvent":
            m.created_slot = slot
            m.creator = e.get("creator") or e.get("user")
            if price > 0:
                m.first_price = price
        elif e["event"] == "TradeEvent":
            m.trades += 1
            m.last_trade_slot = slot
            active[mint] = slot
            sol = int(e.get("sol_amount") or 0)
            is_buy = bool(e.get("is_buy"))
            user = e.get("user")
            if is_buy:
                m.buy_sol += sol
                if user and user != m.creator:
                    m.buyers.add(user)
                if user == m.creator and slot == m.created_slot:
                    m.dev_buy += sol
            else:
                m.sell_sol += sol
                if user == m.creator:
                    m.dev_sold = True
            m.flow.append((slot, sol if is_buy else -sol, is_buy, price, user))


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def entry_score(state, mint, m, slot):
    """(score, sniped) -- score > 0 when the mint is worth a seat."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or m.last_price <= 0:
        return 0.0, False
    real_sol = curve.real_quote_reserves / SOL
    age = slot - m.created_slot

    if age <= SNIPER_MAX_AGE:
        if m.dev_sold:
            return 0.0, False
        if not (SNIPER_MIN_REAL <= real_sol <= SNIPER_MAX_REAL):
            return 0.0, False
        dev_buy = m.dev_buy / SOL
        if not (SNIPER_MIN_DEV_BUY <= dev_buy <= SNIPER_MAX_DEV_BUY):
            return 0.0, False
        if not (SNIPER_MIN_BUYERS <= len(m.buyers) <= SNIPER_MAX_BUYERS):
            return 0.0, False
        if m.trades < SNIPER_MIN_TRADES:
            return 0.0, False
        total = m.buy_sol + m.sell_sol
        if total > 0 and m.sell_sol / total > SNIPER_MAX_SELL_SHARE:
            return 0.0, False
        if m.first_price > 0 and m.last_price / m.first_price > SNIPER_MAX_RUNUP:
            return 0.0, False
        return 100.0 + dev_buy * 10.0 + len(m.buyers) * 2.0 + real_sol * 2.0, True

    return 0.0, False

def on_batch(state, batch):
    slot = batch["slot"]
    observe(state, batch)
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    orders = []
    selling = pending_mints(state, "sell")
    buying = pending_mints(state, "buy")
    free = state.free_cash_lamports()
    exposure = sum(h.cost_lamports for h in state.positions.values())
    for mint in state.positions:
        m = mints.get(mint)
        if m is not None and m.intent_until >= 0:
            m.intent_until = -1
            m.entry_slot = slot
            m.entries += 1
            m.sniped = m.intent_sniped
            m.last_add_slot = slot

    # ---- exits ----
    for mint in list(state.positions):
        if len(orders) >= max_orders or mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue  # the harness closes completed curves itself
        m = mints.get(mint)
        gain = mark_gain(state, mint)
        if m is not None and gain > m.peak_gain:
            m.peak_gain = gain
        held = slot - m.entry_slot if (m is not None and m.entry_slot is not None) else 0
        reason = (
            gain <= STOP_LOSS
            or gain >= HARD_TAKE
            or (m is not None and m.peak_gain >= TRAIL_ARM
                and gain <= m.peak_gain - TRAIL_GAP)
            or held >= TIME_STOP_SLOTS
            or (m is not None and slot - m.last_trade_slot >= DEAD_SLOTS)
            or (m is not None and m.sniped and m.dev_sold)
        )
        if reason:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            exposure -= state.positions[mint].cost_lamports
            if m is not None:
                m.cooldown_until = slot + REENTRY_COOLDOWN
                m.entry_slot = None
                m.adds = 0
                m.peak_gain = 0.0

    # ---- pyramid adds into green, flow-confirmed positions ----
    for mint in list(state.positions):
        if len(orders) >= max_orders or mint in selling or mint in buying:
            continue
        m = mints.get(mint)
        curve = state.curves.get(mint)
        if m is None or curve is None or curve.complete or m.adds >= MAX_ADDS:
            continue
        if slot - m.last_add_slot < ADD_COOLDOWN:
            continue
        if m.sniped and m.dev_sold:
            continue
        holding = state.positions[mint]
        if holding.cost_lamports >= MAX_POSITION_SOL * SOL:
            continue
        if exposure >= MAX_EXPOSURE_SOL * SOL:
            continue
        gain_now = mark_gain(state, mint)
        held_slots = slot - m.entry_slot if m.entry_slot is not None else 9999
        if held_slots > 120 or gain_now < -0.10 or gain_now > 0.30:
            continue
        _buys, _buyers, _net, share, _rise, _nh = flow_stats(m, slot, FLOW_WINDOW)
        if share < ADD_MIN_BUY_SHARE:
            continue
        amount = min(state.max_buy_lamports(mint), int(ADD_MAX_SOL * SOL),
                     int(MAX_POSITION_SOL * SOL) - holding.cost_lamports,
                     int(MAX_EXPOSURE_SOL * SOL) - exposure)
        if amount < MIN_BUY_SOL * SOL or free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= amount + tx
        exposure += amount
        m.adds += 1
        m.last_add_slot = slot

    # ---- signals become persistent buy intents ----
    stale = [mint for mint, seen in active.items() if slot - seen > 30]
    for mint in stale:
        del active[mint]
    for mint in active:
        if mint in state.positions:
            continue
        m = mints[mint]
        if m.intent_until >= slot:
            continue
        if slot < m.cooldown_until or m.entries >= MAX_ENTRIES_PER_MINT:
            continue
        score, sniped = entry_score(state, mint, m, slot)
        if score > 0:
            m.intent_until = slot + INTENT_SLOTS
            m.intent_price = m.last_price
            m.intent_score = score
            m.intent_sniped = sniped
            m.intent_amount = PROBE_MAX_SOL

    # ---- send probes for live intents, best score first ----
    seats = caps["max_open_positions"] - state.committed_position_count()
    if seats > 0 and len(orders) < max_orders and exposure < MAX_EXPOSURE_SOL * SOL:
        intents = []
        for mint, m in mints.items():
            if m.intent_until < slot or mint in state.positions or mint in buying:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                m.intent_until = -1
                continue
            if m.intent_sniped and m.dev_sold:
                m.intent_until = -1
                continue
            if m.intent_price > 0:
                move = m.last_price / m.intent_price - 1.0
                if move > INTENT_MAX_RISE or move < -INTENT_MAX_DROP:
                    m.intent_until = -1
                    continue
            intents.append((m.intent_score, mint))
        intents.sort(reverse=True)
        for _score, mint in intents:
            if seats <= 0 or len(orders) >= max_orders:
                break
            amount = min(state.max_buy_lamports(mint), int(mints[mint].intent_amount * SOL),
                         int(MAX_EXPOSURE_SOL * SOL) - exposure)
            if amount < MIN_BUY_SOL * SOL or free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free -= amount + tx
            exposure += amount
            seats -= 1
            m = mints[mint]
            m.adds = 0
            m.peak_gain = 0.0
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
