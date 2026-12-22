"""Hourly SOL/USDC paper-trading bot (agent-fun/bars-replay/v1, deterministic, paper money only).

Strategy: probe-then-rotate trend following across the whole universe
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF).

1. Probe: on the first tradable bar, buy an equal-weight basket (~6% of equity per
   symbol, ~42% invested). This keeps pace with buy-and-hold from bar one instead of
   sitting in cash while indicators warm up, and the basket is pruned as soon as
   there is enough history to judge trend.
2. Rotate: every 12 bars (once >=8 closes exist), score each symbol by a blend of
   6h/12h/24h momentum plus a fast/slow EMA trend gap, divided by recent hourly
   volatility (risk-adjusted momentum). Hold only scores above a 0.5 risk-adjusted threshold, at most the top
   4, sized in proportion to score and capped at 25% of equity per symbol. Total
   exposure scales with breadth (the share of symbols trending up): a broad uptrend
   is fully invested, a weak tape keeps a large cash reserve. A symbol is only
   traded when its target weight differs from its current weight by >3% of equity,
   so fees (10bps + 5bps slippage per side) are not spent on noise.
3. Protect: checked every bar, a position is sold outright if it is down >=4% from
   its fee-inclusive cost, or >=3.5% below its highest close since entry (trailing
   stop), and that symbol then sits out for 6 bars. Portfolio guardrails sit well
   inside the 25% max-drawdown limit: past 8% drawdown from peak equity, target
   exposure is halved; past 12%, everything is sold and the bot waits 12 bars
   before re-entering.

Orders decided on a bar fill at the next bar's open; a sell's proceeds never fund a
buy in the same reply, so rotation sells go out first and the matching buys follow
on the next bar. Everything is deterministic: fixed parameters, no clock, no
environment, no randomness, ties broken by symbol name. No network, no wallet.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- fixed parameters (hourly bars; the scored window is 72 bars) ---
PROBE_WEIGHT = 0.06          # initial equal-weight probe per symbol
FIRST_ROTATION_BARS = 8      # closes needed before the first rotation
ROTATE_EVERY = 12             # bars between rotations
TOP_N = 4                    # most symbols held after a rotation
MAX_WEIGHT = 0.24            # per-symbol cap, just under the 25% harness cap
MIN_EXPOSURE = 0.35          # exposure when breadth is minimal but something trends up
MAX_EXPOSURE = 0.98
TRADE_BAND = 0.03            # ignore target-vs-current weight gaps below 3% of equity
STOP_LOSS = 0.04             # sell if down this much from fee-inclusive cost
TRAILING_STOP = 0.035        # sell if this far below the peak close since entry
STOP_COOLDOWN = 6            # bars a stopped-out symbol sits out
DD_SOFT = 0.08               # halve exposure past this drawdown from peak equity
DD_HARD = 0.12               # exit everything past this drawdown
DD_COOLDOWN = 12             # bars in cash after a hard drawdown exit
MAX_SLIPPAGE_BPS = 500       # bound the fill move from the latest close
EMA_FAST = 6
SCORE_MIN = 0.5            # minimum risk-adjusted score to hold a symbol
EMA_SLOW = 18


class Bot:
    def __init__(self):
        self.closes = {}        # symbol -> [close as float, ...] one per batch
        self.ema_fast = {}
        self.ema_slow = {}
        self.peak_close = {}    # symbol -> highest close since the position opened
        self.cooldown_until = {}  # symbol -> first seq it may be bought again
        self.probed = False
        self.next_rotation = None
        self.pending_buys = None  # [(symbol, target_weight)] to send this bar
        self.peak_equity = 0
        self.cash_until = -1    # seq before which no buys after a hard DD exit

    # -- indicators ---------------------------------------------------------
    def _record(self, state):
        for entry in state.hello["symbols"]:
            symbol = entry["symbol"]
            close = state.close(symbol)
            history = self.closes.setdefault(symbol, [])
            history.append(None if close is None else float(close))
            if close is None:
                continue
            price = float(close)
            for store, span in ((self.ema_fast, EMA_FAST), (self.ema_slow, EMA_SLOW)):
                alpha = 2.0 / (span + 1)
                store[symbol] = price if symbol not in store else store[symbol] + alpha * (price - store[symbol])
            if symbol in state.positions:
                self.peak_close[symbol] = max(self.peak_close.get(symbol, price), price)

    def _score(self, symbol):
        """Risk-adjusted momentum/trend score, or None without enough history."""
        history = [c for c in self.closes.get(symbol, []) if c is not None]
        if len(history) < FIRST_ROTATION_BARS:
            return None
        now = history[-1]
        momentum = 0.0
        weight = 0.0
        for lookback, w in ((6, 0.5), (12, 0.3), (24, 0.2)):
            if len(history) > lookback:
                momentum += w * (now / history[-1 - lookback] - 1.0)
                weight += w
        if weight == 0:
            return None
        momentum /= weight
        trend = self.ema_fast[symbol] / self.ema_slow[symbol] - 1.0
        returns = [history[i] / history[i - 1] - 1.0 for i in range(max(1, len(history) - 24), len(history))]
        mean = sum(returns) / len(returns)
        vol = math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))
        vol = max(vol, 0.002)  # floor so a quiet symbol cannot dominate on noise
        return (momentum + 0.5 * trend) / vol

    # -- order helpers ------------------------------------------------------
    def _min_notional(self, state):
        return int(state.hello["fees"]["min_notional_quote_units"])

    def _sell_all(self, state, symbols):
        orders = []
        for symbol in sorted(symbols):
            holding = state.positions.get(symbol)
            if holding is not None and holding.qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.peak_close.pop(symbol, None)
        return orders

    def _buys(self, state, targets):
        """Buy toward [(symbol, target_weight)]; sells never fund same-reply buys."""
        orders = []
        cash = state.cash
        max_orders = state.hello["caps"]["max_orders_per_bar"]
        for symbol, target_weight in targets:
            if len(orders) >= max_orders or cash <= 0:
                break
            if state.close(symbol) is None or state.seq < self.cooldown_until.get(symbol, -1):
                continue
            held = state.positions.get(symbol)
            held_value = state.value(symbol, held.qty) if held else 0
            want = int(target_weight * state.equity) - held_value
            want = min(want, cash, state.weight_room(symbol))
            if want < self._min_notional(state):
                continue
            orders.append({"side": "buy", "symbol": symbol, "notional_quote_units": want,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash -= want
        return orders

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        self._record(state)
        if state.warming_up:
            return []
        self.peak_equity = max(self.peak_equity, state.equity)
        drawdown = 1.0 - state.equity / self.peak_equity if self.peak_equity else 0.0

        # Hard drawdown guardrail: exit everything, sit in cash, then re-probe.
        if state.positions and drawdown >= DD_HARD:
            self.cash_until = state.seq + DD_COOLDOWN
            self.peak_equity = state.equity  # fresh reference, else re-entry exits at once
            self.probed = False
            self.pending_buys = None
            self.next_rotation = None
            return self._sell_all(state, list(state.positions))

        # Per-position stops, checked every bar.
        stopped = []
        for symbol, holding in sorted(state.positions.items()):
            close = state.close(symbol)
            if close is None or holding.cost <= 0:
                continue
            value = state.value(symbol, holding.qty)
            peak = self.peak_close.get(symbol, float(close))
            if value <= holding.cost * (1.0 - STOP_LOSS) or float(close) <= peak * (1.0 - TRAILING_STOP):
                stopped.append(symbol)
        if stopped:
            for symbol in stopped:
                self.cooldown_until[symbol] = state.seq + STOP_COOLDOWN
            self.pending_buys = None
            return self._sell_all(state, stopped)

        # Buys queued by last bar's rotation sells (proceeds are now in cash).
        if self.pending_buys is not None:
            targets, self.pending_buys = self.pending_buys, None
            return self._buys(state, targets)

        if state.seq < self.cash_until:
            return []

        # Initial equal-weight probe basket.
        if not self.probed:
            priced = [e["symbol"] for e in state.hello["symbols"] if state.close(e["symbol"]) is not None]
            if not priced:
                return []
            self.probed = True
            have_history = any(len([c for c in h if c is not None]) >= FIRST_ROTATION_BARS
                               for h in self.closes.values())
            self.next_rotation = state.seq + (1 if have_history else FIRST_ROTATION_BARS)
            return self._buys(state, [(s, PROBE_WEIGHT) for s in sorted(priced)])

        if self.next_rotation is None or state.seq < self.next_rotation:
            return []
        self.next_rotation = state.seq + ROTATE_EVERY

        scores = {}
        for entry in state.hello["symbols"]:
            symbol = entry["symbol"]
            score = self._score(symbol)
            if score is not None and state.close(symbol) is not None:
                scores[symbol] = score
        if not scores:
            return []
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        positive = [(s, sc) for s, sc in ranked if sc > SCORE_MIN and state.seq >= self.cooldown_until.get(s, -1)]
        breadth = sum(1 for sc in scores.values() if sc > SCORE_MIN) / len(scores)
        exposure = MIN_EXPOSURE + (MAX_EXPOSURE - MIN_EXPOSURE) * breadth
        if drawdown >= DD_SOFT:
            exposure *= 0.5
        chosen = positive[:TOP_N]
        targets = {}
        if chosen:
            total = sum(math.sqrt(sc) for _, sc in chosen)
            for symbol, sc in chosen:
                targets[symbol] = min(MAX_WEIGHT, exposure * math.sqrt(sc) / total)

        # Sell what is no longer wanted (or far above target); buy the rest next bar.
        sells = []
        trims = []
        for symbol, holding in sorted(state.positions.items()):
            current = state.value(symbol, holding.qty) / state.equity if state.equity else 0.0
            if symbol not in targets:
                sells.append(symbol)
            elif current - targets[symbol] > 2 * TRADE_BAND and current > 0:
                qty = int(holding.qty * (current - targets[symbol]) / current)
                if qty > 0:
                    trims.append({"side": "sell", "symbol": symbol, "qty": qty,
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
        buys = []
        for symbol, target in sorted(targets.items(), key=lambda kv: (-kv[1], kv[0])):
            held = state.positions.get(symbol)
            current = state.value(symbol, held.qty) / state.equity if held and state.equity else 0.0
            if target - current > TRADE_BAND:
                buys.append((symbol, target))
        if sells or trims:
            self.pending_buys = buys or None
            return self._sell_all(state, sells) + trims
        return self._buys(state, buys)


_bot = Bot()
makefun_bars.run(_bot.on_batch)
