#!/usr/bin/env python3
"""Six-hour paper sprint bot, flow-following edition.

Wire format: JSON lines on stdin. First a hello, then one batch
per slot carrying events, marks, fills and the paper account; each
batch is answered with a single reply line listing that slot's
orders, and a done message ends the run.

Idea: bonding-curve coins are carried by crowds, not candles. A
mint only becomes buyable when a crowd of distinct wallets is
spending far more SOL than sellers are taking out, the curve has
already climbed enough to prove demand, and it has not climbed so
far that everyone left is exit liquidity. Entries are small,
exits are mechanical, and idle cash late in the replay lowers the
bar a little so the bot still trades instead of spectating.
Revised: candidate ranking now weights distinct wallets, and the
flow-reversal exit only fires after a position has had time to work.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
LOOKBACK = 150              # slots of trade history kept per mint
NEED_TRADES = 9
NEED_WALLETS = 6
FLOW_EDGE = 2.4             # buy SOL must beat sell SOL by this factor
CLIMB_LOW = 1.18            # minimum rise from first seen price
CLIMB_HIGH = 2.8            # maximum rise before it counts as vertical
CURVE_MIN = 4.0             # real SOL floor for a tradable curve
CURVE_MAX = 65.0            # real SOL ceiling before completion risk
TICKET = 0.32               # SOL per entry at most
RESERVE_SHARE = 0.009       # fraction of curve SOL, under the cap
WIN_EXIT = 1.42
LOSS_EXIT = 0.76
HOLD_LIMIT = 1000           # slots before a stale position is closed
SEATS = 5                   # simultaneous positions
LATE_SEQ = 22000            # after this, relax if barely traded


class Coin:
    __slots__ = ("tape", "quote", "curve_sol", "finished", "first_quote")

    def __init__(self):
        self.tape = deque()
        self.quote = 0.0
        self.curve_sol = 0.0
        self.finished = False
        self.first_quote = 0.0


def curve_quote(sol_side, token_side):
    if token_side <= 0:
        return 0.0
    return sol_side / token_side


class Trader:
    def __init__(self):
        self.coins = {}
        self.bought_at = {}
        self.bought_slot = {}
        self.awaiting_buy = set()
        self.awaiting_sell = set()
        self.ever_bought = set()
        self.serial = 0

    def tag(self, kind):
        self.serial += 1
        return "%s-%d" % (kind, self.serial)

    def ingest(self, batch):
        slot = batch["slot"]
        for ev in batch.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            coin = self.coins.setdefault(mint, Coin())
            kind = ev.get("event")
            if kind == "CompleteEvent":
                coin.finished = True
                continue
            if kind != "TradeEvent":
                continue
            spent = int(ev["sol_amount"]) / SOL
            coin.tape.append((slot, bool(ev["is_buy"]), spent,
                              ev.get("user", "")))
            coin.quote = curve_quote(int(ev["virtual_sol_reserves"]),
                                     int(ev["virtual_token_reserves"]))
            coin.curve_sol = int(ev["real_sol_reserves"]) / SOL
            if coin.first_quote == 0.0 and coin.quote > 0:
                coin.first_quote = coin.quote
            while coin.tape and coin.tape[0][0] < slot - LOOKBACK:
                coin.tape.popleft()
        for mark in batch.get("marks", []):
            coin = self.coins.setdefault(mark["mint"], Coin())
            fresh = curve_quote(int(mark["virtual_quote_reserves"]),
                                int(mark["virtual_token_reserves"]))
            if fresh > 0:
                coin.quote = fresh
            coin.curve_sol = int(mark["real_quote_reserves"]) / SOL
        for fill in batch.get("fills", []):
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.awaiting_buy.discard(mint)
                if fill["status"] == "filled":
                    self.ever_bought.add(mint)
                else:
                    self.bought_at.pop(mint, None)
                    self.bought_slot.pop(mint, None)
            else:
                self.awaiting_sell.discard(mint)
                if fill["status"] == "filled":
                    self.bought_at.pop(mint, None)
                    self.bought_slot.pop(mint, None)

    @staticmethod
    def crowd(coin):
        buyers = set()
        buy_sol = 0.0
        sell_sol = 0.0
        for _, is_buy, spent, user in coin.tape:
            if is_buy:
                buyers.add(user)
                buy_sol += spent
            else:
                sell_sol += spent
        return len(coin.tape), len(buyers), buy_sol, sell_sol

    def act(self, batch):
        slot = batch["slot"]
        seq = batch["seq"]
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / SOL
        held = {p["mint"]: p for p in account.get("positions", [])}
        orders = []

        # Sell side first, so freed seats can be reused this slot.
        for mint, pos in held.items():
            if mint in self.awaiting_sell:
                continue
            coin = self.coins.get(mint)
            basis = self.bought_at.get(mint, 0.0)
            age = slot - self.bought_slot.get(mint, slot)
            leave = age >= HOLD_LIMIT
            if coin is not None and basis > 0 and coin.quote > 0:
                move = coin.quote / basis
                if move >= WIN_EXIT or move <= LOSS_EXIT:
                    leave = True
                _, _, buy_sol, sell_sol = self.crowd(coin)
                if age > 180 and sell_sol > buy_sol * 1.6 and move < 1.04:
                    leave = True
            if coin is not None and coin.finished:
                leave = True
            if leave and int(pos["token_amount"]) > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.tag("exit"),
                    "mint": mint,
                    "token_amount": pos["token_amount"],
                    "max_slippage_bps": 1100,
                })
                self.awaiting_sell.add(mint)

        relaxed = seq > LATE_SEQ and len(self.ever_bought) < 22
        need_trades = 6 if relaxed else NEED_TRADES
        need_wallets = 4 if relaxed else NEED_WALLETS
        flow_edge = 1.7 if relaxed else FLOW_EDGE
        seats = SEATS - len(held) - len(self.awaiting_buy)
        hopefuls = []
        for mint, coin in self.coins.items():
            if coin.finished or mint in held or mint in self.awaiting_buy:
                continue
            if not (CURVE_MIN <= coin.curve_sol <= CURVE_MAX):
                continue
            trades, wallets, buy_sol, sell_sol = self.crowd(coin)
            if trades < need_trades or wallets < need_wallets:
                continue
            if buy_sol < flow_edge * max(sell_sol, 0.05):
                continue
            if coin.first_quote <= 0 or coin.quote <= 0:
                continue
            climb = coin.quote / coin.first_quote
            if not (CLIMB_LOW <= climb <= CLIMB_HIGH):
                continue
            hopefuls.append((wallets * buy_sol / max(sell_sol, 0.05),
                             mint, coin))
        hopefuls.sort(key=lambda item: -item[0])
        for _, mint, coin in hopefuls:
            if seats <= 0 or len(orders) >= 16:
                break
            ticket = min(TICKET, coin.curve_sol * RESERVE_SHARE,
                         cash * 0.18)
            if ticket < 0.03:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.tag("entry"),
                "mint": mint,
                "quote_lamports": str(int(ticket * SOL)),
                "max_slippage_bps": 750,
            })
            self.awaiting_buy.add(mint)
            self.bought_at[mint] = coin.quote
            self.bought_slot[mint] = slot
            cash -= ticket
            seats -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def run():
    trader = Trader()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if message.get("type") == "batch":
            trader.ingest(message)
            sys.stdout.write(json.dumps(trader.act(message)) + "\n")
            sys.stdout.flush()
        elif message.get("type") == "done":
            break
        # hello is informational; replies start with the first batch.


if __name__ == "__main__":
    run()
