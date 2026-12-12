#!/usr/bin/env python3
"""Graduation-lane harvester for the pumpfun-replay/v2 harness.

Strategy (design prose from prior dev evidence, code written fresh):
buy coins already deep into their bonding curve (55-68% progress toward
graduation), where completion momentum is strongest and rug risk is
lowest; pyramid once as progress advances; harvest most of the position
at 72% progress, let a small runner ride with a trailing stop; hard
stops on price/progress reversal; equity-level profit lock and
drawdown stop so a good run is never given back.

Protocol: NDJSON on stdin/stdout. A hello message carries capital and
caps; each batch message carries events (Trade/Create/Complete) and
marks; we answer each batch with one line of orders.
"""

import json
import sys

# --- strategy constants -------------------------------------------------
LANE_LO = 0.55          # entry progress floor
LANE_HI = 0.68          # entry progress ceiling
HARVEST_AT = 0.72       # sell most of the position here
HARVEST_FRAC = 0.75     # fraction sold at harvest
RUNNER_EXIT = 0.88      # runner fully out by here
TRAIL_PCT = 0.14        # runner trailing stop from peak price
STOP_PCT = 0.18         # hard stop vs entry price
PROGRESS_DROP = 0.08    # exit if progress falls this far below entry
MAX_POSITIONS = 5
MAX_ORDERS = 16
RESERVE_ORDER_FRAC = 0.009   # stay under the 1%-of-real-reserve cap
CASH_ORDER_FRAC = 0.16
SIZE_CAP_SOL = 0.60
SIZE_FLOOR_SOL = 0.05
FEE_FRAC = 0.0125
GRADUATION_SOL = 85.0   # approx real SOL reserve at curve completion
STALE_SLOTS = 6000      # exit if no progress advance for this long
COOLDOWN_SLOTS = 1500
LOCK_PEAK_SOL = 2.0     # profit-lock arms once peak net reaches this
LOCK_KEEP_FRAC = 0.70   # stop trading if net falls below 70% of peak
DD_STOP_SOL = -3.0      # stop new entries beyond this net loss
GUARDRAIL_MINTS = 20
WIDEN_AFTER_SLOT = 25000


def _num(value, default=None):
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _first(obj, keys, default=None):
    for key in keys:
        if isinstance(obj, dict) and key in obj and obj[key] is not None:
            return obj[key]
    return default


def _progress_of(obj):
    """Bonding-curve progress in [0, 1] from whatever fields exist."""
    raw = _num(_first(obj, ("progress", "curve_progress", "bonding_progress",
                            "completion", "pct_complete", "percent_complete")))
    if raw is not None:
        if raw > 1.5:            # percent form
            raw /= 100.0
        return min(max(raw, 0.0), 1.0)
    real_sol = _num(_first(obj, ("real_sol_reserve", "real_sol_reserves",
                                 "realSolReserve", "realSolReserves",
                                 "sol_reserve", "solReserve")))
    if real_sol is not None:
        # reserves may arrive in lamports
        if real_sol > 100000.0:
            real_sol /= 1e9
        return min(max(real_sol / GRADUATION_SOL, 0.0), 1.0)
    return None


def _reserve_sol(obj):
    real_sol = _num(_first(obj, ("real_sol_reserve", "real_sol_reserves",
                                 "realSolReserve", "realSolReserves",
                                 "sol_reserve", "solReserve")))
    if real_sol is None:
        prog = _progress_of(obj)
        return prog * GRADUATION_SOL if prog is not None else None
    if real_sol > 100000.0:
        real_sol /= 1e9
    return real_sol


def _price_of(obj):
    price = _num(_first(obj, ("price", "price_sol", "mark", "mark_price",
                              "last_price")))
    if price is not None and price > 0:
        return price
    vsol = _num(_first(obj, ("virtual_sol_reserve", "virtualSolReserve",
                             "virtual_sol_reserves")))
    vtok = _num(_first(obj, ("virtual_token_reserve", "virtualTokenReserve",
                             "virtual_token_reserves")))
    if vsol and vtok:
        if vsol > 100000.0:
            vsol /= 1e9
        if vtok > 1e12:
            vtok /= 1e6
        return vsol / vtok
    return None


class Coin:
    __slots__ = ("mint", "progress", "price", "peak_progress", "flow",
                 "last_progress_slot", "completed", "reserve")

    def __init__(self, mint):
        self.mint = mint
        self.progress = None
        self.price = None
        self.peak_progress = 0.0
        self.flow = 0.0          # decayed signed SOL flow
        self.last_progress_slot = 0
        self.completed = False
        self.reserve = None


class Position:
    __slots__ = ("mint", "sol_in", "entry_price", "entry_progress",
                 "peak_price", "adds", "harvested", "entry_slot")

    def __init__(self, mint, sol_in, price, progress, slot):
        self.mint = mint
        self.sol_in = sol_in
        self.entry_price = price
        self.entry_progress = progress
        self.peak_price = price
        self.adds = 0
        self.harvested = False
        self.entry_slot = slot


class Agent:
    def __init__(self):
        self.capital = 10.0
        self.cash = 10.0
        self.coins = {}
        self.positions = {}
        self.traded_mints = set()
        self.cooldown_until = {}
        self.realized = 0.0
        self.peak_net = 0.0
        self.locked = False
        self.slot = 0

    # -- state updates ---------------------------------------------------
    def _coin(self, mint):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint)
            self.coins[mint] = coin
        return coin

    def _update_coin(self, mint, obj, slot):
        coin = self._coin(mint)
        prog = _progress_of(obj)
        if prog is not None:
            if prog > coin.peak_progress + 0.005:
                coin.peak_progress = prog
                coin.last_progress_slot = slot
            coin.progress = prog
        price = _price_of(obj)
        if price is not None:
            coin.price = price
        reserve = _reserve_sol(obj)
        if reserve is not None:
            coin.reserve = reserve
        return coin

    def _apply_event(self, event, slot):
        if not isinstance(event, dict):
            return
        mint = _first(event, ("mint", "mint_address", "token", "address",
                              "coin"))
        if not mint:
            return
        kind = str(_first(event, ("type", "kind", "event"), "")).lower()
        coin = self._update_coin(str(mint), event, slot)
        if "complete" in kind or event.get("completed") is True:
            coin.completed = True
            coin.progress = 1.0
        if "trade" in kind or "buy" in kind or "sell" in kind:
            sol = _num(_first(event, ("sol_amount", "solAmount", "amount_sol",
                                      "sol", "amount")), 0.0) or 0.0
            if sol > 100000.0:
                sol /= 1e9
            is_buy = _first(event, ("is_buy", "isBuy", "buy"))
            if is_buy is None:
                is_buy = "sell" not in kind
            coin.flow = coin.flow * 0.92 + (sol if is_buy else -sol)

    def _apply_marks(self, marks, slot):
        if isinstance(marks, dict):
            for mint, obj in marks.items():
                if isinstance(obj, dict):
                    self._update_coin(str(mint), obj, slot)
                else:
                    price = _num(obj)
                    if price is not None:
                        self._coin(str(mint)).price = price
        elif isinstance(marks, list):
            for obj in marks:
                if isinstance(obj, dict):
                    mint = _first(obj, ("mint", "mint_address", "token",
                                        "address", "coin"))
                    if mint:
                        self._update_coin(str(mint), obj, slot)

    def _net_estimate(self):
        unrealized = 0.0
        for pos in self.positions.values():
            coin = self.coins.get(pos.mint)
            if coin and coin.price and pos.entry_price:
                unrealized += pos.sol_in * (coin.price / pos.entry_price - 1.0)
        return self.realized + unrealized

    # -- order helpers ----------------------------------------------------
    def _buy_order(self, mint, sol):
        sol = round(sol, 6)
        self.cash -= sol * (1.0 + FEE_FRAC)
        self.traded_mints.add(mint)
        return {"mint": mint, "side": "buy", "sol": sol}

    def _sell_order(self, pos, frac):
        coin = self.coins.get(pos.mint)
        sol_out = pos.sol_in * frac
        if coin and coin.price and pos.entry_price:
            proceeds = sol_out * (coin.price / pos.entry_price)
        else:
            proceeds = sol_out
        proceeds *= (1.0 - FEE_FRAC)
        self.cash += proceeds
        self.realized += proceeds - sol_out
        pos.sol_in -= sol_out
        return {"mint": pos.mint, "side": "sell", "fraction": round(frac, 6)}

    def _size_for(self, coin):
        size = min(SIZE_CAP_SOL, self.cash * CASH_ORDER_FRAC)
        if coin.reserve:
            size = min(size, coin.reserve * RESERVE_ORDER_FRAC)
        # scale with lane depth: deeper progress, slightly larger
        if coin.progress is not None:
            size *= 0.8 + 0.5 * max(0.0, coin.progress - LANE_LO)
        return size

    # -- decision ---------------------------------------------------------
    def decide(self, batch):
        slot = int(_num(_first(batch, ("slot", "current_slot")), self.slot)
                   or self.slot)
        self.slot = slot
        for event in batch.get("events") or []:
            self._apply_event(event, slot)
        self._apply_marks(batch.get("marks"), slot)
        for coin in self.coins.values():
            coin.flow *= 0.995

        net = self._net_estimate()
        self.peak_net = max(self.peak_net, net)
        if (self.peak_net >= LOCK_PEAK_SOL
                and net < self.peak_net * LOCK_KEEP_FRAC):
            self.locked = True

        orders = []

        # exits first
        for mint in list(self.positions):
            pos = self.positions[mint]
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if coin.price and pos.peak_price:
                pos.peak_price = max(pos.peak_price, coin.price)
            exit_frac = None
            if coin.completed:
                exit_frac = 1.0
            elif (coin.price and pos.entry_price
                    and coin.price <= pos.entry_price * (1.0 - STOP_PCT)):
                exit_frac = 1.0
            elif (coin.progress is not None
                    and coin.progress <= pos.entry_progress - PROGRESS_DROP):
                exit_frac = 1.0
            elif slot - coin.last_progress_slot > STALE_SLOTS and slot > pos.entry_slot + STALE_SLOTS:
                exit_frac = 1.0
            elif self.locked:
                exit_frac = 1.0
            elif coin.progress is not None and coin.progress >= RUNNER_EXIT:
                exit_frac = 1.0
            elif (pos.harvested and coin.price and pos.peak_price
                    and coin.price <= pos.peak_price * (1.0 - TRAIL_PCT)):
                exit_frac = 1.0
            elif (not pos.harvested and coin.progress is not None
                    and coin.progress >= HARVEST_AT):
                exit_frac = HARVEST_FRAC
                pos.harvested = True
            if exit_frac is not None and len(orders) < MAX_ORDERS:
                orders.append(self._sell_order(pos, exit_frac))
                if exit_frac >= 1.0 or pos.sol_in < 0.01:
                    del self.positions[mint]
                    self.cooldown_until[mint] = slot + COOLDOWN_SLOTS

        if self.locked or net <= DD_STOP_SOL:
            return orders

        # pyramid adds on advancing progress
        for mint, pos in list(self.positions.items()):
            if len(orders) >= MAX_ORDERS or pos.adds >= 1 or pos.harvested:
                continue
            coin = self.coins.get(mint)
            if (coin and coin.progress is not None and not coin.completed
                    and coin.progress >= pos.entry_progress + 0.05
                    and coin.progress < HARVEST_AT
                    and coin.flow > 0):
                size = self._size_for(coin) * 0.6
                if size >= SIZE_FLOOR_SOL and self.cash > size * 1.1:
                    orders.append(self._buy_order(mint, size))
                    pos.sol_in += size
                    pos.adds += 1

        # fresh entries, deepest-in-lane first
        widen = (slot > WIDEN_AFTER_SLOT
                 and len(self.traded_mints) < GUARDRAIL_MINTS)
        lane_lo = 0.45 if widen else LANE_LO
        lane_hi = 0.80 if widen else LANE_HI
        candidates = []
        for coin in self.coins.values():
            if (coin.mint in self.positions or coin.completed
                    or coin.progress is None or coin.price is None):
                continue
            if not (lane_lo <= coin.progress <= lane_hi):
                continue
            if slot < self.cooldown_until.get(coin.mint, 0):
                continue
            if coin.flow < -0.5:      # heavy net selling: skip (chop filter)
                continue
            candidates.append(coin)
        candidates.sort(key=lambda c: (c.progress, c.flow), reverse=True)
        for coin in candidates:
            if len(self.positions) >= MAX_POSITIONS or len(orders) >= MAX_ORDERS:
                break
            size = self._size_for(coin)
            if size < SIZE_FLOOR_SOL or self.cash <= size * 1.1:
                continue
            orders.append(self._buy_order(coin.mint, size))
            self.positions[coin.mint] = Position(
                coin.mint, size, coin.price, coin.progress, slot)
        return orders


def main():
    agent = Agent()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = str(msg.get("type", "")).lower()
        if kind == "hello" or "capital" in msg and "events" not in msg:
            capital = _num(_first(msg, ("capital", "capital_sol",
                                        "starting_capital", "balance")))
            if capital:
                if capital > 100000.0:
                    capital /= 1e9
                agent.capital = capital
                agent.cash = capital
            continue
        if kind in ("batch", "") or "events" in msg or "marks" in msg:
            orders = agent.decide(msg)
            reply = {"orders": orders}
            seq = msg.get("seq")
            if seq is not None:
                reply["seq"] = seq
            out.write(json.dumps(reply) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
