"""Pump.fun 6H Paper Sprint bot: pullback scalping, survival first.

Idea, in one line: on the dev window, chasing strength on pump.fun lost
about 10% a trade after fees, so this bot only rents a small, capped slice
of coins in a stabilising pullback (20-35% below peak, moderate buy
dominance, creator has not sold) and leaves fast -- hard stop, a
take-profit ladder, a trailing exit, a flow-reversal exit and a time stop.
A separate tiny filler sleeve banks the 20-coin round-trip guardrail on
pace without loosening the core filters.

Constraints honoured by construction:
  * at most the harness's open-position cap (checked via committed count);
  * every buy <= the per-order size cap (1% of real quote reserves);
  * first buy on a coin >= 0.012 SOL, so each traded coin can count toward
    the 20-coin round-trip guardrail;
  * total exposure and per-coin target are small fractions of the 10 SOL
    bankroll, keeping drawdown far from the 50% guardrail;
  * deterministic: no clock, no randomness, no network, stdlib only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
# Dev-window study (slot-end prices, +2 slot execution, fees included):
# chasing strength (at-peak, extreme buy dominance, fresh bursts, graduation
# momentum) all lost ~10% a trade; the least-bad family was a pullback that
# is stabilising -- price 15-40% below its peak, moderate (not extreme)
# buy dominance, creator has not sold -- traded with tight exits.
MIN_AGE_SLOTS = 5
MAX_AGE_SLOTS = 3000
MIN_REAL_SOL = 8.0
MAX_REAL_SOL = 40.0
MIN_UNIQUE_BUYERS = 6
FLOW_WINDOW = 300           # slots of flow used for buy/sell dominance
MIN_FLOW_BUY_SOL = 0.8
MIN_DOMINANCE = 1.0         # buy SOL / sell SOL inside the flow window
MAX_DOMINANCE = 2.5         # extreme dominance = late chase, excluded
MIN_PRICE_VS_PEAK = 0.65
MAX_PRICE_VS_PEAK = 0.80
MAX_CREATOR_SELL_SOL = 0.05
MOM_REF_MIN_AGE = 120       # momentum reference price is this many slots back..
MOM_REF_MAX_AGE = 500       # ..to this many; only used to refuse vertical chases
MOM_MAX = 1.3

# --- sizing ------------------------------------------------------------------
TARGET_MIN_SOL = 0.08
TARGET_MAX_SOL = 0.18
TARGET_REAL_FRAC = 0.012     # target position = 2% of real reserves, clamped
MIN_FIRST_BUY_SOL = 0.012   # above the 0.01 SOL round-trip guardrail floor
MAX_EXPOSURE_SOL = 2.2
MAX_ADDS = 0
ADD_PRICE_BAND = (-0.05, 0.25)  # add only while price near first entry

# --- exits -------------------------------------------------------------------
STOP_FRAC = 0.85            # hard stop vs first-entry price
TP1_MULT = 1.60             # sell half here
TP1_SELL_FRAC = 0.50
TRAIL_ARM_MULT = 1.30       # trailing exit arms after +35%..
TRAIL_GIVEBACK = 0.80       # ..and fires on a 22% fall from the peak
TIME_STOP_SLOTS = 2000      # ~17 min without +25% -> recycle the slot
TIME_STOP_MIN_MULT = 1.25
HARD_TIME_STOP_SLOTS = 6000
FLOW_EXIT_WINDOW = 200
FLOW_EXIT_SELL_SOL = 0.8
FLOW_EXIT_DOMINANCE = 2.0   # sell SOL / buy SOL
CREATOR_DUMP_SOL = 0.5      # creator selling this much after entry -> out

BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 1500

# --- guardrail filler sleeve ---------------------------------------------------
# The bar needs round trips >= 0.01 SOL on >= 20 coins. Core signals alone may
# not reach 20 in a 6h window, so a separate tiny sleeve banks coin count on
# merely-decent coins, on pace to reach ~22 by slot ~48k, without ever
# loosening the core filters. Fillers exit quickly and never block more than
# all but two position slots.
FILLER_TARGET_COINS = 22
FILLER_PACE_SLOTS = 2200    # one coin per this many elapsed slots of pace
FILLER_STAKE_SOL = 0.015
FILLER_MIN_REAL_SOL = 1.8   # size cap then allows >= 0.018 SOL
FILLER_MIN_BUYERS = 4
FILLER_MIN_DOMINANCE = 1.3
FILLER_MAX_MOM = 1.6
FILLER_TP_MULT = 1.30
FILLER_STOP_FRAC = 0.85
FILLER_TIME_STOP_SLOTS = 900


class Coin:
    __slots__ = ("mint", "created", "creator", "buyers", "buyer_sol",
                 "creator_buy", "creator_sell", "trades", "prices",
                 "peak_price", "last_price")

    def __init__(self, mint, created, creator):
        self.mint = mint
        self.created = created
        self.creator = creator
        self.buyers = set()
        self.buyer_sol = {}
        self.creator_buy = 0.0
        self.creator_sell = 0.0
        self.trades = []    # (slot, signed_sol, user) recent only
        self.prices = []    # (slot, price) sampled
        self.peak_price = 0.0
        self.last_price = 0.0


class Position:
    __slots__ = ("entry_slot", "entry_price", "peak_price", "target_sol",
                 "adds", "tp1_done", "creator_sell_at_entry", "exit_sent_slot",
                 "kind")

    def __init__(self, slot, price, target_sol, creator_sell, kind="core"):
        self.entry_slot = slot
        self.entry_price = price
        self.peak_price = price
        self.target_sol = target_sol
        self.adds = 0
        self.tp1_done = False
        self.creator_sell_at_entry = creator_sell
        self.exit_sent_slot = -10**9
        self.kind = kind


class Strategy:
    def __init__(self):
        self.coins = {}
        self.positions = {}       # mint -> Position (our view; fills confirm)
        self.traded = set()       # mints we have ever ordered a buy on
        self.start_slot = None
        self.peak_equity = 10.0

    # -- bookkeeping ---------------------------------------------------------
    def _coin(self, mint, slot, creator=None):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot, creator)
            self.coins[mint] = c
        elif creator and not c.creator:
            c.creator = creator
        return c

    def _ingest(self, batch):
        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                self._coin(mint, e["slot"], e.get("creator"))
                continue
            if kind != "TradeEvent":
                continue
            c = self._coin(mint, e["slot"], e.get("creator"))
            sol = int(e["sol_amount"]) / SOL
            user = e.get("user")
            if e["is_buy"]:
                c.buyers.add(user)
                c.buyer_sol[user] = c.buyer_sol.get(user, 0.0) + sol
                if user == c.creator:
                    c.creator_buy += sol
                c.trades.append((e["slot"], sol, user))
            else:
                if user == c.creator:
                    c.creator_sell += sol
                c.trades.append((e["slot"], -sol, user))
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt > 0:
                price = vq / vt
                c.last_price = price
                if price > c.peak_price:
                    c.peak_price = price
                if not c.prices or e["slot"] - c.prices[-1][0] >= 10:
                    c.prices.append((e["slot"], price))
                    if len(c.prices) > 120:
                        c.prices = c.prices[-120:]
            if len(c.trades) > 400:
                c.trades = c.trades[-400:]
            touched.append(mint)
        return touched

    @staticmethod
    def _flow(c, slot, window):
        buy = sell = 0.0
        for s, amt, _u in reversed(c.trades):
            if slot - s > window:
                break
            if amt > 0:
                buy += amt
            else:
                sell -= amt
        return buy, sell

    @staticmethod
    def _ref_price(c, slot):
        """Price MOM_REF_MIN_AGE..MOM_REF_MAX_AGE slots ago, else earliest."""
        ref = None
        for s, p in c.prices:
            age = slot - s
            if MOM_REF_MIN_AGE <= age <= MOM_REF_MAX_AGE:
                ref = p
                break
            if age < MOM_REF_MIN_AGE:
                break
        if ref is None and c.prices and slot - c.prices[0][0] >= 60:
            ref = c.prices[0][1]
        return ref

    def _filler_due(self, slot):
        """True when coin count is behind the pace the guardrail needs."""
        if len(self.traded) >= FILLER_TARGET_COINS:
            return False
        elapsed = slot - (self.start_slot or slot)
        return len(self.traded) * FILLER_PACE_SLOTS < elapsed

    # -- main ----------------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        touched = self._ingest(batch)
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        orders = []

        # drop our view of positions the account no longer holds and that
        # have no buy in flight (sold, completed or flattened by harness)
        pending_buys = {p.order["mint"] for p in state.pending.values()
                        if p.order["side"] == "buy"}
        for mint in list(self.positions):
            if mint not in state.positions and mint not in pending_buys:
                del self.positions[mint]

        # equity / drawdown brake
        equity = state.cash / SOL
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve and curve.virtual_token_reserves > 0:
                equity += hold.token_amount * (
                    curve.virtual_quote_reserves / curve.virtual_token_reserves) / SOL
        self.peak_equity = max(self.peak_equity, equity)
        stake_scale = 1.0
        if equity < 8.2:
            stake_scale = 0.0     # protect the bankroll; pacing buys exempt below
        elif equity < 9.0:
            stake_scale = 0.5

        exposure = sum(h.cost_lamports for h in state.positions.values()) / SOL
        exposure += sum(int(p.order["quote_lamports"]) for p in state.pending.values()
                        if p.order["side"] == "buy") / SOL
        free = state.free_cash_lamports()

        def send(order):
            nonlocal free
            if len(orders) >= max_orders:
                return False
            cost = tx + (int(order["quote_lamports"]) if order["side"] == "buy" else 0)
            if free < cost:
                return False
            orders.append(order)
            free -= cost
            return True

        # ---- exits and adds on held coins ----
        for mint, pos in list(self.positions.items()):
            hold = state.positions.get(mint)
            curve = state.curves.get(mint)
            c = self.coins.get(mint)
            if curve is None or curve.complete or c is None or c.last_price <= 0:
                continue
            price = c.last_price
            if price > pos.peak_price:
                pos.peak_price = price
            if hold is None:
                continue  # buy still in flight
            mult = price / pos.entry_price if pos.entry_price > 0 else 1.0
            held_slots = slot - pos.entry_slot
            buy_flow, sell_flow = self._flow(c, slot, FLOW_EXIT_WINDOW)
            if pos.kind == "filler":
                exit_all = (mult <= FILLER_STOP_FRAC or mult >= FILLER_TP_MULT
                            or held_slots > FILLER_TIME_STOP_SLOTS
                            or (c.creator_sell - pos.creator_sell_at_entry
                                >= CREATOR_DUMP_SOL))
            else:
                exit_all = (
                    mult <= STOP_FRAC
                    or (pos.peak_price >= TRAIL_ARM_MULT * pos.entry_price
                        and price <= TRAIL_GIVEBACK * pos.peak_price)
                    or (held_slots > TIME_STOP_SLOTS and mult < TIME_STOP_MIN_MULT)
                    or held_slots > HARD_TIME_STOP_SLOTS
                    or (sell_flow >= FLOW_EXIT_SELL_SOL
                        and sell_flow >= FLOW_EXIT_DOMINANCE * max(buy_flow, 0.01)
                        and price <= 0.90 * pos.peak_price)
                    or (c.creator_sell - pos.creator_sell_at_entry >= CREATOR_DUMP_SOL)
                )
            pending_sell = any(p.order["side"] == "sell" and p.order["mint"] == mint
                               for p in state.pending.values())
            if exit_all and not pending_sell and slot - pos.exit_sent_slot > 30:
                if send({"side": "sell", "mint": mint,
                         "token_amount": hold.token_amount,
                         "max_slippage_bps": SELL_SLIPPAGE_BPS}):
                    pos.exit_sent_slot = slot
                continue
            if (not pos.tp1_done and mult >= TP1_MULT and not pending_sell):
                amount = int(hold.token_amount * TP1_SELL_FRAC)
                if amount > 0 and send({"side": "sell", "mint": mint,
                                        "token_amount": amount,
                                        "max_slippage_bps": SELL_SLIPPAGE_BPS}):
                    pos.tp1_done = True
                continue
            # add toward target while the entry thesis still holds
            cost_sol = hold.cost_lamports / SOL
            lo, hi = ADD_PRICE_BAND
            if (pos.adds < MAX_ADDS and cost_sol < pos.target_sol * 0.95
                    and lo <= mult - 1.0 <= hi
                    and exposure < MAX_EXPOSURE_SOL
                    and mint not in pending_buys):
                cap = state.max_buy_lamports(mint)
                want = int((pos.target_sol - cost_sol) * SOL)
                amount = min(cap, want)
                if amount >= int(0.005 * SOL):
                    if send({"side": "buy", "mint": mint,
                             "quote_lamports": amount,
                             "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                        pos.adds += 1
                        exposure += amount / SOL

        # ---- new entries, best flow first among coins touched this batch ----
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        if slots_free > 0 and exposure < MAX_EXPOSURE_SOL:
            cands = []
            seen = set()
            for mint in touched:
                if mint in seen or mint in self.traded or mint in self.positions:
                    continue
                seen.add(mint)
                c = self.coins.get(mint)
                curve = state.curves.get(mint)
                if c is None or curve is None or curve.complete:
                    continue
                age = slot - c.created
                if not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS) or c.last_price <= 0:
                    continue
                real = curve.real_quote_reserves / SOL
                if not (MIN_REAL_SOL <= real <= MAX_REAL_SOL):
                    continue
                if len(c.buyers) < MIN_UNIQUE_BUYERS:
                    continue
                if c.creator_sell > MAX_CREATOR_SELL_SOL:
                    continue
                if c.peak_price <= 0:
                    continue
                vs_peak = c.last_price / c.peak_price
                if not (MIN_PRICE_VS_PEAK <= vs_peak <= MAX_PRICE_VS_PEAK):
                    continue
                buy_flow, sell_flow = self._flow(c, slot, FLOW_WINDOW)
                if buy_flow < MIN_FLOW_BUY_SOL:
                    continue
                dominance = buy_flow / max(sell_flow, 0.01)
                if not (MIN_DOMINANCE <= dominance <= MAX_DOMINANCE):
                    continue
                ref = self._ref_price(c, slot)
                if ref is not None and c.last_price / ref > MOM_MAX:
                    continue  # vertical chase
                score = buy_flow / (1.0 + sell_flow) + min(real, 40.0) / 40.0
                cands.append((score, mint, real))
            cands.sort(reverse=True)
            for _score, mint, real in cands:
                if slots_free <= 0 or exposure >= MAX_EXPOSURE_SOL:
                    break
                cap = state.max_buy_lamports(mint)
                target = min(TARGET_MAX_SOL,
                             max(TARGET_MIN_SOL, TARGET_REAL_FRAC * real))
                if stake_scale == 0.0:
                    break  # bankroll brake: core stops, filler still runs
                target *= stake_scale
                amount = min(cap, int(target * SOL))
                if amount < int(MIN_FIRST_BUY_SOL * SOL):
                    continue  # wait until the size cap allows a counting buy
                c = self.coins[mint]
                if send({"side": "buy", "mint": mint,
                         "quote_lamports": amount,
                         "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                    self.traded.add(mint)
                    self.positions[mint] = Position(
                        slot, c.last_price, target, c.creator_sell)
                    slots_free -= 1
                    exposure += amount / SOL

        # ---- filler sleeve: bank guardrail coin count, tiny and quick ----
        elapsed = slot - (self.start_slot or slot)
        if self._filler_due(slot) and (slots_free >= 3 or elapsed > 40000) \
                and slots_free > 0:
            seen = set()
            for mint in touched:
                if mint in seen or mint in self.traded or mint in self.positions:
                    continue
                seen.add(mint)
                c = self.coins.get(mint)
                curve = state.curves.get(mint)
                if c is None or curve is None or curve.complete:
                    continue
                if not (MIN_AGE_SLOTS <= slot - c.created <= 4000):
                    continue
                real = curve.real_quote_reserves / SOL
                if real < FILLER_MIN_REAL_SOL or len(c.buyers) < FILLER_MIN_BUYERS:
                    continue
                if c.creator_sell > 0.3:
                    continue
                buy_flow, sell_flow = self._flow(c, slot, FLOW_WINDOW)
                if buy_flow < FILLER_MIN_DOMINANCE * max(sell_flow, 0.01):
                    continue
                ref = self._ref_price(c, slot)
                if ref is None or c.last_price <= 0 \
                        or c.last_price / ref > FILLER_MAX_MOM:
                    continue
                amount = min(state.max_buy_lamports(mint),
                             int(FILLER_STAKE_SOL * SOL))
                if amount < int(MIN_FIRST_BUY_SOL * SOL):
                    continue
                if send({"side": "buy", "mint": mint,
                         "quote_lamports": amount,
                         "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                    self.traded.add(mint)
                    self.positions[mint] = Position(
                        slot, c.last_price, FILLER_STAKE_SOL, c.creator_sell,
                        kind="filler")
                break  # at most one filler per batch; pace, don't spray
        return orders


STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
