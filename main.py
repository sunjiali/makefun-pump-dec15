"""Reserve-velocity ladder bot for the pump.fun 6-hour paper sprint.

Protocol: agent-fun/replay/v2 -- the harness sends a hello, then one batch
per slot (events, marks, fills, account), and this bot answers each batch
with orders. Paper money only. Fully deterministic: no clock, no random,
no environment reads; candidates are sorted by score, then mint address.

The entry signal is the speed at which real SOL is still arriving in a
young coin's bonding curve, not just the level it has reached. A coin
qualifies when, over roughly the last 150 slots, its real reserves have
grown by at least a quarter, its price is up a moderate (not parabolic)
amount, buy flow dominates recent volume, a broad set of distinct buyers
has shown up, and the price still sits close to its peak -- strength that
is still being funded, rather than a top being distributed into. Stake
size ladders with proven liquidity: near the harness size cap (1% of real
reserves) for deep curves, smaller for shallow ones, because a round trip
costs about 2.5% in fees and thin coins cannot pay that toll.

Exits are staged. Half the position is banked at +40%; the remainder
rides a trailing stop that arms at a +25% peak and fires 15% below it.
Losers are cut at -20%, on a sudden sell-flow reversal, on reserve
collapse, or when trading stalls. A pace check watches the 20-coin
round-trip guardrail: if distinct coins traded fall behind the pace the
6-hour window allows, entry filters loosen in two steps with small
stakes, so qualifying never depends on finding 20 perfect setups. An
equity brake stops new entries well before the 50% drawdown guardrail,
and everything is flattened in the final minutes so paper PnL ends as
cash. Only coins touched by the current batch are evaluated for entry,
which keeps each batch cheap however many mints the window contains.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- window -----------------------------------------------------------------
WINDOW_SEC = 6 * 3600
NO_ENTRY_AFTER = WINDOW_SEC - 35 * 60      # last 35 min: no normal entries
RESCUE_UNTIL = WINDOW_SEC - 18 * 60        # guardrail rescue buys stop here
FLATTEN_AFTER = WINDOW_SEC - 12 * 60       # last 12 min: sell everything
GUARDRAIL_COINS = 20
PACE_COINS = 26                            # aim above the guardrail

# --- entry signal ------------------------------------------------------------
AGE_MIN_SLOTS = 60
AGE_MAX_SLOTS = 400
REAL_MIN = 4 * SOL                         # 4 SOL of real reserves
REAL_MAX = 55 * SOL                        # late curve: upside capped
TRADES_MIN = 24
BUYERS_MIN = 12
LOOKBACK_SLOTS = 150
VELOCITY_MIN_BPS = 2500                    # real reserves +25% over lookback
MOM_MIN_BPS = 1200                         # price +12% over lookback ...
MOM_MAX_BPS = 10000                        # ... but not more than +100%
PEAK_DD_MAX_BPS = 2000                     # price within 20% of its peak
FLOW_SLOTS = 500
BUY_SHARE_MIN_BPS = 6000                   # buys >= 60% of recent flow
STAKE_DEEP = 45 * SOL // 100               # 0.45 SOL when real >= 15 SOL
STAKE_SHALLOW = 30 * SOL // 100            # 0.30 SOL otherwise (cap may cut)
STAKE_MIN = 35 * SOL // 1000               # 0.035 SOL floor
BUY_SLIPPAGE_BPS = 1500

# --- loosened tiers, only when the guardrail pace is behind ------------------
LOOSE_REAL_MIN = 12 * SOL // 10            # 1.2 SOL
LOOSE_TRADES_MIN = 6
LOOSE_BUYERS_MIN = 4
LOOSE_BUY_SHARE_BPS = 5200
LOOSE_STAKE = 8 * SOL // 100               # 0.08 SOL
RESCUE_REAL_MIN = 6 * SOL // 10            # 0.6 SOL
RESCUE_TRADES_MIN = 3
RESCUE_STAKE = 5 * SOL // 100              # 0.05 SOL
RESCUE_STAKE_MIN = 12 * SOL // 1000        # 0.012 SOL, above the 0.01 bar

# --- exits -------------------------------------------------------------------
STOP_LOSS_BPS = 2000                       # -20% vs entry: sell all
BANK_BPS = 4000                            # +40%: bank half, once
TAKE_PROFIT_BPS = 11000                    # +110%: sell all
TRAIL_ARM_BPS = 2500                       # trailing stop arms at +25% peak
TRAIL_DROP_BPS = 1500                      # ... fires 15% below the peak
REVERSAL_SLOTS = 200                       # sell-flow reversal window
REVERSAL_SELL_BPS = 7000                   # sells >= 70% of that flow ...
STALL_SLOTS = 700                          # no trades this long: sell
MAX_HOLD_SLOTS = 4500
SELL_SLIPPAGE_BPS = 2500

# --- portfolio brake ----------------------------------------------------------
ENTRY_BRAKE_EQUITY = 86 * SOL // 10        # 8.6 SOL: stop normal entries
FLATTEN_EQUITY = 76 * SOL // 10            # 7.6 SOL: flatten and halt


class Coin:
    """Per-mint bookkeeping: flow, snapshots, and our position lifecycle."""

    __slots__ = (
        "born_slot", "trades", "buyers", "flow", "snaps", "peak_price",
        "peak_real", "last_trade_slot", "state", "entry_price",
        "entry_slot", "banked",
    )

    def __init__(self, slot):
        self.born_slot = slot
        self.trades = 0
        self.buyers = set()
        self.flow = deque()        # (slot, signed lamports), buys positive
        self.snaps = deque()       # (slot, price_x1e12, real_quote)
        self.peak_price = 0
        self.peak_real = 0
        self.last_trade_slot = slot
        self.state = "watch"       # watch -> held -> done (never re-enter)
        self.entry_price = 0
        self.entry_slot = 0
        self.banked = False


coins = {}
traded = set()       # distinct mints we have bought (round-trip guardrail)
halted = False
t0 = None            # timestamp of the first event seen
first_slot = None


def price_x(curve):
    if curve.virtual_token_reserves <= 0:
        return 0
    return curve.virtual_quote_reserves * 10**12 // curve.virtual_token_reserves


def elapsed_sec(state, batch):
    """Seconds into the window, from event timestamps when present."""
    global t0, first_slot
    if first_slot is None:
        first_slot = state.slot
    for e in batch["events"]:
        ts = e.get("block_time") or e.get("timestamp")
        if ts:
            now = int(ts)
            if t0 is None:
                t0 = now
            return now - t0
    return (state.slot - first_slot) * 2 // 5   # ~2.5 slots per second


def observe(state, batch):
    """Fold this batch's events into per-coin stats; return touched mints."""
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(e.get("slot", state.slot))
            coins[mint] = coin
        if e["event"] == "CreateEvent":
            coin.born_slot = e.get("slot", state.slot)
        elif e["event"] == "TradeEvent":
            coin.trades += 1
            coin.last_trade_slot = e.get("slot", state.slot)
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if e.get("is_buy"):
                if e.get("user"):
                    coin.buyers.add(e["user"])
                coin.flow.append((state.slot, amount))
            else:
                coin.flow.append((state.slot, -amount))
            while coin.flow and state.slot - coin.flow[0][0] > FLOW_SLOTS:
                coin.flow.popleft()
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    # Sparse snapshots for touched coins still young enough to buy, plus
    # anything we hold (exit logic reads the live curve, snaps feed entry).
    for mint in touched:
        coin = coins[mint]
        if coin.state == "done":
            continue
        if coin.state == "watch" and state.slot - coin.born_slot > AGE_MAX_SLOTS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        px = price_x(curve)
        if px > coin.peak_price:
            coin.peak_price = px
        if curve.real_quote_reserves > coin.peak_real:
            coin.peak_real = curve.real_quote_reserves
        if not coin.snaps or state.slot - coin.snaps[-1][0] >= 25:
            coin.snaps.append((state.slot, px, curve.real_quote_reserves))
            while coin.snaps and state.slot - coin.snaps[0][0] > 2 * LOOKBACK_SLOTS:
                coin.snaps.popleft()
    return touched


def lookback(coin, slot):
    """Snapshot from about LOOKBACK_SLOTS ago, or None if not old enough."""
    target = slot - LOOKBACK_SLOTS
    best = None
    for snap in coin.snaps:
        if snap[0] <= target:
            best = snap
        else:
            break
    return best


def flow_share_bps(coin, slot, window):
    """Buy share of flow inside the window, in bps (0 when no flow)."""
    buy = sell = 0
    for s, amt in coin.flow:
        if slot - s <= window:
            if amt > 0:
                buy += amt
            else:
                sell -= amt
    if buy + sell == 0:
        return 0
    return buy * 10000 // (buy + sell)


def equity(state):
    total = state.cash
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        gross = holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
        total += gross * 9875 // 10000     # haircut for the sell-side fee
    return total


def exit_orders(state, elapsed, max_orders):
    """Sell orders for held coins whose exit rule fired (full or bank-half)."""
    orders = []
    pending_sells = {
        p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"
    }
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        if mint in pending_sells:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue        # the harness closes completed curves itself
        holding = state.positions[mint]
        px = price_x(curve)
        if px > coin.peak_price:
            coin.peak_price = px
        if curve.real_quote_reserves > coin.peak_real:
            coin.peak_real = curve.real_quote_reserves
        full = halted or elapsed >= FLATTEN_AFTER
        if not full and coin.entry_price > 0:
            gain_bps = (px - coin.entry_price) * 10000 // coin.entry_price
            if gain_bps <= -STOP_LOSS_BPS or gain_bps >= TAKE_PROFIT_BPS:
                full = True
            elif (
                coin.peak_price * 10000 >= coin.entry_price * (10000 + TRAIL_ARM_BPS)
                and px * 10000 <= coin.peak_price * (10000 - TRAIL_DROP_BPS)
            ):
                full = True
            elif (
                gain_bps < 500
                and flow_share_bps(coin, state.slot, REVERSAL_SLOTS) <= 10000 - REVERSAL_SELL_BPS
                and state.slot - coin.entry_slot >= REVERSAL_SLOTS
            ):
                full = True     # sellers took over before it ever ran
            elif coin.peak_real >= 3 * SOL and curve.real_quote_reserves * 2 < coin.peak_real:
                full = True     # reserves halved from their peak
            elif state.slot - coin.entry_slot >= MAX_HOLD_SLOTS:
                full = True
            elif (
                state.slot - coin.last_trade_slot >= STALL_SLOTS
                and state.slot - coin.entry_slot >= STALL_SLOTS
            ):
                full = True
            elif not coin.banked and gain_bps >= BANK_BPS:
                half = holding.token_amount // 2
                if half > 0:
                    orders.append({
                        "side": "sell", "mint": mint, "token_amount": half,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })
                    coin.banked = True
                continue
        if full:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            coin.state = "done"
    return orders


def entry_candidate(state, mint, tier):
    """(score, stake) if this coin qualifies at the given tier, else None.

    Tier 0 is the full reserve-velocity signal; tier 1 loosens the filters
    and tier 2 is the small-stake guardrail rescue. Both loosened tiers
    only run when the distinct-coin pace is behind.
    """
    coin = coins[mint]
    curve = state.curves.get(mint)
    if coin.state != "watch" or curve is None or curve.complete:
        return None
    age = state.slot - coin.born_slot
    if age < AGE_MIN_SLOTS or age > AGE_MAX_SLOTS:
        return None
    real = curve.real_quote_reserves
    cap = state.max_buy_lamports(mint)
    if tier == 0:
        if real < REAL_MIN or real > REAL_MAX:
            return None
        if coin.trades < TRADES_MIN or len(coin.buyers) < BUYERS_MIN:
            return None
        past = lookback(coin, state.slot)
        if past is None or past[1] <= 0 or past[2] <= 0:
            return None
        px = price_x(curve)
        velocity_bps = (real - past[2]) * 10000 // past[2]
        mom_bps = (px - past[1]) * 10000 // past[1]
        if velocity_bps < VELOCITY_MIN_BPS:
            return None
        if mom_bps < MOM_MIN_BPS or mom_bps > MOM_MAX_BPS:
            return None
        if coin.peak_price > 0 and px * 10000 < coin.peak_price * (10000 - PEAK_DD_MAX_BPS):
            return None
        share = flow_share_bps(coin, state.slot, FLOW_SLOTS)
        if share < BUY_SHARE_MIN_BPS:
            return None
        stake = min(cap, STAKE_DEEP if real >= 15 * SOL else STAKE_SHALLOW)
        if stake < STAKE_MIN:
            return None
        score = velocity_bps // 100 + share // 100 + min(len(coin.buyers), 60)
        return score, stake
    if tier == 1:
        if real < LOOSE_REAL_MIN or real > REAL_MAX:
            return None
        if coin.trades < LOOSE_TRADES_MIN or len(coin.buyers) < LOOSE_BUYERS_MIN:
            return None
        share = flow_share_bps(coin, state.slot, FLOW_SLOTS)
        if share < LOOSE_BUY_SHARE_BPS:
            return None
        stake = min(cap, LOOSE_STAKE)
        if stake < STAKE_MIN:
            return None
        return share // 100 + min(len(coin.buyers), 40), stake
    # tier 2: rescue -- any live young coin with some real demand
    if real < RESCUE_REAL_MIN or coin.trades < RESCUE_TRADES_MIN:
        return None
    stake = min(cap, RESCUE_STAKE)
    if stake < RESCUE_STAKE_MIN:
        return None
    return min(coin.trades, 50), stake


def reconcile_fills(state, batch):
    """Undo optimistic state changes for orders the market rejected."""
    for f in batch["fills"]:
        if f.get("status") != "rejected":
            continue
        coin = coins.get(f.get("mint"))
        if coin is None:
            continue
        if f.get("side") == "buy" and coin.state == "held" and f["mint"] not in state.positions:
            coin.state = "watch"
            traded.discard(f["mint"])
        elif f.get("side") == "sell" and f["mint"] in state.positions:
            coin.state = "held"
            coin.banked = False


def on_batch(state, batch):
    global halted
    reconcile_fills(state, batch)
    touched = observe(state, batch)
    elapsed = elapsed_sec(state, batch)
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]

    eq = equity(state)
    if eq <= FLATTEN_EQUITY and len(traded) >= GUARDRAIL_COINS:
        halted = True

    orders = exit_orders(state, elapsed, max_orders)
    if halted or elapsed >= RESCUE_UNTIL:
        return orders

    # Pace: distinct coins we should have by now to clear the guardrail
    # comfortably before entries close.
    pace_due = PACE_COINS * min(elapsed, NO_ENTRY_AFTER) // NO_ENTRY_AFTER
    behind = len(traded) < pace_due
    if elapsed >= NO_ENTRY_AFTER:
        tier = 2 if len(traded) < GUARDRAIL_COINS else -1
    elif behind and elapsed >= WINDOW_SEC * 2 // 3 and len(traded) < GUARDRAIL_COINS:
        tier = 2
    elif behind and elapsed >= WINDOW_SEC // 3:
        tier = 1
    else:
        tier = 0
    if tier < 0:
        return orders
    if tier == 0 and eq <= ENTRY_BRAKE_EQUITY:
        return orders

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0:
        return orders
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    ranked = []
    for mint in touched:
        got = entry_candidate(state, mint, tier)
        if got is not None:
            ranked.append((-got[0], mint, got[1]))
    ranked.sort()
    for _neg_score, mint, stake in ranked:
        if len(orders) >= max_orders or slots_free <= 0:
            break
        if free < stake + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        coin = coins[mint]
        coin.state = "held"
        coin.entry_slot = state.slot
        coin.entry_price = price_x(state.curves[mint])
        coin.peak_price = max(coin.peak_price, coin.entry_price)
        coin.peak_real = max(coin.peak_real, state.curves[mint].real_quote_reserves)
        traded.add(mint)
        free -= stake + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    # Deterministic replay entrypoint: on_batch derives every decision from
    # event timestamps/slots only (no clock, no randomness), so the two
    # graded runs produce byte-identical action logs.
    makefun_bot.run(on_batch)
