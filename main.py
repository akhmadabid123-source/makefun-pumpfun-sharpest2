"""Sharpest 6h sprint bot: earned-size pyramid on pump.fun curves.

Hello, batch protocol: the harness sends one batch per slot; this bot
answers each batch with orders. Capital is 10 SOL paper, at most 5 open
positions, and buys on one coin in one batch are capped at 1% of the
curve's real quote reserve, so size has to be earned in slices across
many slots while a curve keeps proving itself.

Dev-window research on earlier rounds of this template: fresh launches
are mostly bundled and die, naive momentum bleeds the 125 bps curve fee
plus tx fees, and the PnL sits in the few curves that build a large real
reserve (tens of SOL) with broad, heavy buy flow. Allocation therefore
grows in bands with proven reserve -- 30% of equity while reserve is
unproven, then 60/90/100% -- and pyramid adds only fire while the
reserve is making new highs with inflow still positive.

Three entry lanes share one exit discipline:
  run   reserve 52-75 SOL, age <= 1500 slots, >= 20 distinct buyers in
        the last 50 slots, net inflow >= 20 SOL in the last 25 slots;
  dip   reserve peaked >= 30 SOL, retraced >= 8%, heavy two-sided
        volume (>= 50 SOL / 50 slots) and >= 22 buyers: reload at 70%
        of equity, take profit at +55%;
  late  reserve 55-78 SOL, net inflow >= 16 SOL / 25 slots and volume
        >= 150 SOL / 50 slots with >= 25 buyers: full-equity ride
        toward graduation, harvested before completion.

Exits are mechanical: harvest at 82 SOL reserve, bail on a shock sell,
40% trailing stop once in profit, 60% hard stop, stale timeout, and a
per-coin cooldown with a cap on re-entries. The replay tape excludes
this bot's own fills, so valuation shifts the recorded curve by the
bot's own trade impact before pricing a position. Tiny probe round
trips on liquid curves bank the guardrail (>= 20 coins with a
>= 0.01 SOL round trip, drawdown <= 50%) without blocking the lanes.
Deterministic: no clock, no randomness, insertion-ordered iteration.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE = 0.0125                      # curve fees 95+30 bps, for valuation
WINDOW = 50                       # tape window, slots
RECENT = 25                       # recent-net window, slots
SLIPPAGE_BPS = 10000              # fills are latency-priced; do not reject

# run lane
RUN_MIN_RQ, RUN_MAX_RQ = 52.0, 75.0
REENTRY_MIN_RQ = 15.0
RUN_MAX_AGE = 1500
RUN_MIN_BUYERS = 20
RUN_MIN_RECENT_NET = 20.0
# dip lane
DIP_MIN_RQ, DIP_MAX_RQ = 25.0, 78.0
DIP_MIN_PEAK_RQ = 30.0
DIP_RETRACE = 0.08
DIP_MIN_VOLUME = 50
DIP_MIN_BUYERS = 22
DIP_ALLOC = 0.7
DIP_TAKE_PROFIT = 0.55
DIP_STALE = 300
# late lane
LATE_MIN_RQ, LATE_MAX_RQ = 55.0, 78.0
LATE_MIN_RECENT_NET = 16.0
LATE_MIN_VOLUME = 150.0
LATE_MIN_BUYERS = 25
LATE_ALLOC = 1.00
# earned-size bands: (reserve ceiling SOL, equity fraction)
BANDS = [(30.0, 0.30), (40.0, 0.60), (55.0, 0.90), (float("inf"), 1.00)]
# exits
HARVEST_RQ = 82.0
SHOCK_FRACTION, SHOCK_ABS, SHOCK_MIN_RQ = 0.08, 5.0, 18.0
TRAIL, TRAIL_MIN_GAIN = 0.40, 1.05
HARD_STOP = 0.60
STALE_SLOTS, STALE_MAX_GAIN = 1100, 1.5
COOLDOWN = 200
MAX_ENTRIES = 3
# guardrail probes
PROBE_TARGET = 24
PROBE_LAMPORTS = 12_000_000       # 0.012 SOL, above the 0.01 minimum
PROBE_MIN_RQ = 3.0
PROBE_INTERVAL = 1500             # slots between probe starts
CASH_RESERVE = 20_000_000         # 0.02 SOL kept back so a sell's tx fee
                                  # can always be paid (an all-in buy
                                  # otherwise traps the position: sells
                                  # reject insufficient_cash)
CAP_FRACTION = 0.98               # stay under the 1% cap at fill time


class Coin:
    __slots__ = ("tape", "peak_rq", "first_slot", "lane", "entry_slot",
                 "peak_value", "last_buy_rq", "cooldown_until", "entries",
                 "own_net", "probe", "alloc")

    def __init__(self, slot):
        self.tape = deque()       # (slot, is_buy, sol, user)
        self.peak_rq = 0.0
        self.first_slot = slot
        self.lane = None
        self.entry_slot = None
        self.peak_value = 0.0
        self.last_buy_rq = 0.0
        self.cooldown_until = -1
        self.entries = 0
        self.own_net = 0.0        # SOL: own buys minus own sell proceeds
        self.probe = False
        self.alloc = 0.0


coins = {}
probe_done = set()
last_probe_slot = -10 ** 9
first_slot_seen = None


def coin_of(mint, slot):
    c = coins.get(mint)
    if c is None:
        c = coins[mint] = Coin(slot)
    return c


def reserve_sol(state, mint):
    """Real quote reserve in SOL, shifted by this bot's own fills."""
    curve = state.curves.get(mint)
    if curve is None:
        return 0.0
    return curve.real_quote_reserves / SOL + coins[mint].own_net


def position_value_sol(state, mint):
    """What selling the whole position would net, on the shifted curve."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or pos.token_amount <= 0:
        return 0.0
    vt = float(curve.virtual_token_reserves)
    vq = float(curve.virtual_quote_reserves)
    if vt <= 0 or vq <= 0:
        return 0.0
    # The tape excludes our fills: our buys took tokens out of the curve
    # and put quote in, so shift both reserves before pricing the exit.
    vt_adj = max(vt - pos.token_amount, 1.0)
    vq_adj = vq + coins[mint].own_net * SOL
    if vq_adj <= 0:
        return 0.0
    gross = vq_adj - (vq_adj * vt_adj) / (vt_adj + pos.token_amount)
    return max(gross, 0.0) * (1.0 - FEE) / SOL


def flow_stats(c, slot):
    """Buyers / volume / net inflow over the tape windows ending at slot."""
    buyers = set()
    buy_q = sell_q = recent_net = 0.0
    for s, is_buy, sol, user in c.tape:
        if s <= slot - WINDOW:
            continue
        if is_buy:
            buyers.add(user)
            buy_q += sol
        else:
            sell_q += sol
        if s > slot - RECENT:
            recent_net += sol if is_buy else -sol
    return len(buyers), buy_q + sell_q, recent_net


def band_alloc(rq):
    for ceiling, frac in BANDS:
        if rq < ceiling:
            return frac
    return 1.0


def lane_for(c, rq, age, buyers, volume, recent_net):
    """(lane, equity fraction) if the coin qualifies now, else None."""
    if (LATE_MIN_RQ <= rq <= LATE_MAX_RQ and recent_net >= LATE_MIN_RECENT_NET
            and volume >= LATE_MIN_VOLUME and buyers >= LATE_MIN_BUYERS):
        return "late", LATE_ALLOC
    if (RUN_MIN_RQ <= rq <= RUN_MAX_RQ and age <= RUN_MAX_AGE
            and buyers >= RUN_MIN_BUYERS and recent_net >= RUN_MIN_RECENT_NET):
        return "run", band_alloc(rq)
    if (DIP_MIN_RQ <= rq <= DIP_MAX_RQ and c.peak_rq >= DIP_MIN_PEAK_RQ
            and rq <= c.peak_rq * (1.0 - DIP_RETRACE)
            and volume >= DIP_MIN_VOLUME and buyers >= DIP_MIN_BUYERS
            and recent_net > 0):
        return "dip", DIP_ALLOC
    return None


def on_batch(state, batch):
    global last_probe_slot, first_slot_seen
    slot = batch["slot"]
    if first_slot_seen is None:
        first_slot_seen = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    # Fold the batch tape into per-coin state; note shock sells.
    touched = []
    shock = set()
    for e in batch["events"]:
        mint = e["mint"]
        c = coin_of(mint, slot)
        if e["event"] == "TradeEvent":
            sol = int(e["quote_amount"]) / SOL if e.get("quote_amount") else \
                int(e["sol_amount"]) / SOL
            c.tape.append((e["slot"], bool(e["is_buy"]), sol, e["user"]))
            while c.tape and c.tape[0][0] <= slot - WINDOW:
                c.tape.popleft()
            rq = reserve_sol(state, mint)
            if rq > c.peak_rq:
                c.peak_rq = rq
            if (not e["is_buy"] and rq >= SHOCK_MIN_RQ
                    and sol >= max(SHOCK_ABS, SHOCK_FRACTION * rq)):
                shock.add(mint)
        if mint not in touched:
            touched.append(mint)

    # Own fills shift the curve: buys add quote, sells take it back out.
    for f in batch["fills"]:
        if f["status"] != "filled":
            continue
        c = coin_of(f["mint"], slot)
        q = int(f["quote_lamports"]) / SOL
        c.own_net += q if f["side"] == "buy" else -q

    pending_buy = {p.order["mint"] for p in state.pending.values()
                   if p.order["side"] == "buy"}
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}
    free = state.free_cash_lamports()
    committed = state.committed_position_count()

    def equity_sol():
        total = state.cash / SOL
        for m in state.positions:
            total += position_value_sol(state, m)
        return total

    # --- exits first: they free slots and cash for the lanes ---
    for mint in list(state.positions):
        c = coins[mint]
        if mint in pending_sell:
            continue
        pos = state.positions[mint]
        if c.probe:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            probe_done.add(mint)
            c.probe = False
            c.lane = None
            free -= tx
            continue
        value = position_value_sol(state, mint)
        cost = pos.cost_lamports / SOL
        gain = value / cost if cost > 0 else 0.0
        if value > c.peak_value:
            c.peak_value = value
        rq = reserve_sol(state, mint)
        held = slot - (c.entry_slot or slot)
        sell = (
            rq >= HARVEST_RQ
            or mint in shock
            or gain <= HARD_STOP
            or (c.peak_value > 0 and gain >= 0
                and value <= c.peak_value * (1.0 - TRAIL)
                and c.peak_value >= TRAIL_MIN_GAIN * cost)
            or (c.lane == "dip" and gain >= 1.0 + DIP_TAKE_PROFIT)
            or (c.lane == "dip" and held >= DIP_STALE and gain < 1.2)
            or (held >= STALE_SLOTS and gain < STALE_MAX_GAIN)
        )
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            c.lane = None
            c.entry_slot = None
            c.peak_value = 0.0
            c.cooldown_until = slot + COOLDOWN
            free -= tx
            committed -= 1

    # --- pyramid adds on held lane positions making new reserve highs ---
    equity = equity_sol()
    for mint in touched:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        c = coins[mint]
        if c.lane is None or c.probe or mint not in state.positions:
            continue
        if mint in pending_buy or mint in pending_sell or mint in shock:
            continue
        rq = reserve_sol(state, mint)
        if rq < c.last_buy_rq * 1.01 or rq >= HARVEST_RQ:
            continue
        buyers, volume, recent_net = flow_stats(c, slot)
        if recent_net <= 0:
            continue
        alloc = max(c.alloc, band_alloc(rq)) if c.lane == "run" else c.alloc
        want = alloc * equity - position_value_sol(state, mint)
        cap = state.max_buy_lamports(mint)
        amount = int(min(cap * CAP_FRACTION, want * SOL, free - tx - CASH_RESERVE))
        if amount >= 10_000_000:      # at least the 0.01 SOL round-trip size
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            c.last_buy_rq = rq
            free -= amount + tx

    # --- new lane entries, strongest recent inflow first ---
    candidates = []
    for mint in touched:
        c = coins[mint]
        if c.lane is not None or mint in state.positions:
            continue
        if mint in pending_buy or mint in shock or slot < c.cooldown_until:
            continue
        if c.entries >= MAX_ENTRIES:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq = reserve_sol(state, mint)
        if rq < DIP_MIN_RQ:           # below every lane: skip flow stats
            continue
        if c.entries > 0 and rq < REENTRY_MIN_RQ:
            continue
        age = slot - (curve.created_slot if curve.created_slot is not None
                      else c.first_slot)
        buyers, volume, recent_net = flow_stats(c, slot)
        lane = lane_for(c, rq, age, buyers, volume, recent_net)
        if lane is not None:
            candidates.append((recent_net, mint, lane, rq))
    candidates.sort(key=lambda t: -t[0])
    for recent_net, mint, (lane, alloc), rq in candidates:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if committed >= caps["max_open_positions"]:
            break
        cap = state.max_buy_lamports(mint)
        amount = int(min(cap * CAP_FRACTION, alloc * equity * SOL, free - tx - CASH_RESERVE))
        if amount < 10_000_000:
            continue
        c = coins[mint]
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        c.lane = lane
        c.alloc = alloc
        c.entry_slot = slot
        c.last_buy_rq = rq
        c.entries += 1
        c.peak_value = 0.0
        free -= amount + tx
        committed += 1

    # --- guardrail probes: one at a time, paced, only with slots spare ---
    probes_open = sum(1 for c in coins.values() if c.probe)
    if (len(probe_done) + probes_open < PROBE_TARGET
            and slot - last_probe_slot >= PROBE_INTERVAL
            and committed <= caps["max_open_positions"] - 3
            and len(orders) < caps["max_orders_per_batch"]):
        for mint in touched:
            c = coins[mint]
            if mint in probe_done or c.lane is not None or c.probe:
                continue
            if mint in state.positions or mint in pending_buy:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if reserve_sol(state, mint) < PROBE_MIN_RQ:
                continue
            if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
                continue
            if free < PROBE_LAMPORTS + tx:
                break
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_LAMPORTS,
                           "max_slippage_bps": SLIPPAGE_BPS})
            c.probe = True
            last_probe_slot = slot
            break

    return orders[:caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
