#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for agent-fun/bars-replay/v1.

Deterministic, long-only, standard library only. It speaks the wire
protocol directly: one hello line, then batch lines answered with one
reply line each (orders), then done. No clock, environment, network or
randomness is read, so two runs on the same bars are byte-identical.

Strategy (paper money only, no real orders anywhere):
  * First tradable bar: buy an equal ~13% slice of every symbol, so the
    book is invested from the start like buy-and-hold instead of
    sitting in cash while the first move happens.
  * Every 18 bars: rank symbols by a volatility-scaled momentum blend
    (6h and 18h log returns over trailing 18h hourly volatility) and
    keep at most the top 4 with a positive score. Weak names are sold;
    if fewer than 4 qualify the rest stays in cash, which is how the
    bot can beat buy-and-hold in a falling window. A breadth check
    (share of symbols with positive 18h return) halves exposure when
    the whole tape is weak.
  * Sizing is inverse-volatility with a 24% per-symbol cap (below the
    harness 25% max weight) and a 9% floor.
  * A 4.5% stop-loss on cost is checked every bar; a stopped symbol
    is not re-bought until the next rotation.
  * Anti-churn: buys only on a rotation bar and the bar after it (so
    sell proceeds can fund them), trims only when a position is more
    than 14 points overweight, and deficits under 2% of equity are
    ignored. Fees and slippage punish hourly churn.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
ROTATE_EVERY = 18
TOP_N = 4
INITIAL_SLICE = 0.13
TARGET_EXPOSURE = 0.92
MAX_WEIGHT = 0.24
MIN_WEIGHT = 0.09
STOP_LOSS = 0.955
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 450
MIN_NOTIONAL = 1_000_000  # 1 USDC in micro-units


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.history = {sym: [] for sym in self.symbols}
        self.latest_close = {}
        self.targets = {}
        self.rotation_seq = -10**9
        self.stopped = set()
        self.started = False
        self.order_counter = 0

    def value(self, symbol, qty):
        price = self.latest_close.get(symbol)
        if not price or not qty:
            return 0
        meta = self.meta[symbol]
        exponent = meta["qty_scale"] + meta["price_scale"] - self.quote_scale
        if exponent >= 0:
            return qty * price // (10 ** exponent)
        return qty * price * (10 ** (-exponent))

    def next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def buy(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.next_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    def log_return(self, symbol, bars):
        hist = self.history[symbol]
        if len(hist) <= bars or hist[-1 - bars] <= 0 or hist[-1] <= 0:
            return None
        return math.log(hist[-1] / hist[-1 - bars])

    def volatility(self, symbol, bars=18):
        hist = self.history[symbol]
        if len(hist) < 4:
            return 0.01
        window = hist[-(bars + 1):]
        rets = [
            math.log(window[i] / window[i - 1])
            for i in range(1, len(window))
            if window[i] > 0 and window[i - 1] > 0
        ]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def score(self, symbol):
        r6 = self.log_return(symbol, 6)
        r18 = self.log_return(symbol, 18)
        if r6 is None and r18 is None:
            return None
        blend = 0.35 * (r6 or 0.0) + 0.65 * (r18 or 0.0)
        return blend / (self.volatility(symbol) * math.sqrt(6.0) + 0.002)

    def plan_rotation(self):
        scored = []
        positive_breadth = 0
        counted = 0
        for sym in self.symbols:
            r18 = self.log_return(sym, 18)
            if r18 is not None:
                counted += 1
                if r18 > 0:
                    positive_breadth += 1
            s = self.score(sym)
            if s is not None and s > 0:
                scored.append((s, sym))
        scored.sort(key=lambda item: (-item[0], item[1]))
        picks = [sym for _, sym in scored[:TOP_N]]
        self.targets = {}
        if not picks:
            return
        breadth = (positive_breadth / counted) if counted else 0.5
        exposure = TARGET_EXPOSURE * (len(picks) / TOP_N)
        if breadth < 0.30:
            exposure *= 0.50
        elif breadth < 0.45:
            exposure *= 0.78
        inv_vol = {sym: 1.0 / self.volatility(sym) for sym in picks}
        total_inv = sum(inv_vol.values())
        weights = {}
        for sym in picks:
            w = exposure * inv_vol[sym] / total_inv
            weights[sym] = min(MAX_WEIGHT, max(MIN_WEIGHT, w))
        # One deterministic rescale pass so caps/floors cannot push the
        # book over the intended exposure by much.
        total_w = sum(weights.values())
        if total_w > exposure and total_w > 0:
            for sym in picks:
                weights[sym] = min(MAX_WEIGHT, weights[sym] * exposure / total_w)
        self.targets = weights

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            if sym in self.history:
                self.history[sym].append(close)
                self.latest_close[sym] = close
        if seq < self.warmup:
            return []
        rel = seq - self.warmup
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"]) or cash
        positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
            if int(p["qty"]) > 0
        }
        orders = []

        if not self.started:
            self.started = True
            self.rotation_seq = rel
            self.targets = {sym: INITIAL_SLICE for sym in self.symbols}
            spendable = cash
            for sym in self.symbols:
                if sym not in self.latest_close:
                    continue
                notional = int(equity * INITIAL_SLICE)
                notional = min(notional, spendable)
                if notional >= MIN_NOTIONAL:
                    orders.append(self.buy(sym, notional))
                    spendable -= notional
            return orders[: self.max_orders]

        is_rotation = rel > 0 and rel % ROTATE_EVERY == 0
        if is_rotation:
            self.rotation_seq = rel
            self.stopped = set()
            self.plan_rotation()

        # Stop-loss first, every bar; a stopped name waits for rotation.
        sold = set()
        for sym in self.symbols:
            if sym not in positions:
                continue
            qty, cost = positions[sym]
            if cost > 0 and self.value(sym, qty) <= cost * STOP_LOSS:
                orders.append(self.sell(sym, qty))
                sold.add(sym)
                self.stopped.add(sym)

        # Sell names that fell out of the target set, and trim big
        # overweight positions back toward target.
        for sym in self.symbols:
            if sym in sold or sym not in positions:
                continue
            qty, _cost = positions[sym]
            held_value = self.value(sym, qty)
            target_w = self.targets.get(sym, 0.0)
            if target_w <= 0:
                if is_rotation:
                    orders.append(self.sell(sym, qty))
                    sold.add(sym)
                continue
            overweight = held_value - equity * target_w
            if overweight > equity * 0.14 and held_value > 0:
                sell_qty = qty * int(overweight) // held_value
                if 0 < sell_qty < qty:
                    orders.append(self.sell(sym, sell_qty))

        # Buys only near a rotation, funded by cash already on hand
        # (sell proceeds from this same reply cannot fund buys).
        if rel - self.rotation_seq <= 1:
            spendable = cash
            for sym in self.symbols:
                if sym in sold or sym in self.stopped:
                    continue
                target_w = self.targets.get(sym, 0.0)
                if target_w <= 0 or sym not in self.latest_close:
                    continue
                qty = positions.get(sym, (0, 0))[0]
                held_value = self.value(sym, qty)
                deficit = int(equity * target_w) - held_value
                if deficit < equity * 0.02:
                    continue
                notional = min(deficit, spendable)
                # Respect the harness max-weight cap with headroom.
                room = int(equity * MAX_WEIGHT) - held_value
                notional = min(notional, room)
                if notional >= MIN_NOTIONAL:
                    orders.append(self.buy(sym, notional))
                    spendable -= notional
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
