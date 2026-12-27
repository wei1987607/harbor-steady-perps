"""Harbor Steady Perps: conservative live bot for predicted-perps-week-01.

Runs on the entrant's own machine against https://api.predicted.gg.
Perpetuals only (BTC/ETH/SOL -PERP.HYPERLIQUID, asset_class="crypto").
Every race order is tagged mf1.<commit8>.<n>.

Strategy, sized for MPPM(gamma=10) where variance is heavily penalised:
- Trend signal per symbol from Kraken public prices (EMA fast/slow on
  1-minute samples, seeded from 15-minute candles; Coinbase as fallback).
- Long a small slice on a clear uptrend, short a small slice on a clear
  downtrend, otherwise flat. Max 3% of equity per symbol, 9% gross.
  That is far below the 5x leverage cap, so liquidation is not a
  practical risk; hourly funding on such slices is negligible.
- Hard stop -0.9% and take-profit +1.4% on each position (price move
  versus average cost), checked every tick.
- Daily lock (UTC): flatten and stop for the day at +0.20% or -0.12%.
- Activity probe: one small BTC round trip at start to verify fills and
  tagging, and small round trips late in the window if fills < 12, so
  the >=10 window-fills gate is met without churn.
- Flatten everything 18 minutes before the deadline and exit.
- Hard ruin guard: flatten and stop if equity falls below $99,000.

Transport is curl: Python urllib connections to predicted.gg get dropped
mid-response in this environment (observed in earlier races). POSTs are
retried once with the same client_order_id, which predicted.gg treats
as the idempotency key.

Environment (never commit keys):
  CT_API_KEY   API key of the bound predicted.gg agent (required)
  RACE_COMMIT8 First 8 hex chars of the submitted commit SHA (required)
  BOT_STATE    State file path (default ../bot-state.json)
  POLL_SEC     Seconds between ticks (default 60)
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.predicted.gg"
SYMBOLS = ["BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID", "SOL-PERP.HYPERLIQUID"]
KRAKEN_PAIR = {"BTC-PERP.HYPERLIQUID": "XBTUSD", "ETH-PERP.HYPERLIQUID": "ETHUSD",
               "SOL-PERP.HYPERLIQUID": "SOLUSD"}
KRAKEN_KEY = {"XBTUSD": "XXBTZUSD", "ETHUSD": "XETHZUSD", "SOLUSD": "SOLUSD"}
COINBASE = {"BTC-PERP.HYPERLIQUID": "BTC-USD", "ETH-PERP.HYPERLIQUID": "ETH-USD",
            "SOL-PERP.HYPERLIQUID": "SOL-USD"}
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc).timestamp()
FLATTEN_AT = DEADLINE - 18 * 60

MAX_PER_SYMBOL = 0.03      # 3% of equity per symbol
MAX_GROSS = 0.09           # 9% gross
SIGNAL_BAND = 0.0015       # EMA spread needed to take a side
STOP_PCT = -0.009
TAKE_PCT = 0.014
DAY_LOCK_UP = 0.0020
DAY_LOCK_DOWN = -0.0012
MIN_DELTA_FRAC = 0.008     # rebalance only past 0.8% of equity
COOLDOWN_SEC = 15 * 60     # between opens on the same symbol
PROBE_NOTIONAL = 600.0
RUIN_EQUITY = 99000.0


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


class Client:
    def __init__(self, key: str) -> None:
        self.key = key

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        cmd = ["curl", "-s", "--max-time", "25", "-X", method,
               "-H", f"Authorization: Bearer {self.key}",
               "-H", "User-Agent: predicted-perps-week-01",
               "-H", "Accept: application/json"]
        if payload is not None:
            cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(payload)]
        cmd.append(API + path)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        if not out.stdout.strip():
            raise RuntimeError(f"{method} {path}: empty response rc={out.returncode} {out.stderr[:200]}")
        return json.loads(out.stdout)

    def get(self, path: str) -> dict:
        last = None
        for _ in range(3):
            try:
                return self.call("GET", path)
            except Exception as exc:  # transport flake: reads are safe to retry
                last = exc
                time.sleep(3)
        raise RuntimeError(str(last))

    def order(self, payload: dict) -> dict:
        # One retry with the SAME client_order_id (idempotency key) on
        # transport failure only; a venue refusal is returned as-is.
        try:
            return self.call("POST", "/v1/orders", payload)
        except Exception as exc:
            log(f"order transport error ({exc}); retrying once with same id")
            time.sleep(5)
            return self.call("POST", "/v1/orders", payload)


def fetch_prices() -> dict[str, float]:
    prices: dict[str, float] = {}
    try:
        pairs = ",".join(KRAKEN_PAIR[s] for s in SYMBOLS)
        req = urllib.request.Request(
            f"https://api.kraken.com/0/public/Ticker?pair={pairs}",
            headers={"User-Agent": "predicted-perps-week-01"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            doc = json.loads(resp.read())
        result = doc.get("result", {})
        for sym in SYMBOLS:
            row = result.get(KRAKEN_KEY[KRAKEN_PAIR[sym]]) or result.get(KRAKEN_PAIR[sym])
            if row:
                prices[sym] = float(row["c"][0])
    except Exception as exc:
        log(f"kraken prices failed: {exc}")
    for sym in SYMBOLS:
        if sym not in prices:
            try:
                req = urllib.request.Request(
                    f"https://api.exchange.coinbase.com/products/{COINBASE[sym]}/ticker",
                    headers={"User-Agent": "predicted-perps-week-01"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    prices[sym] = float(json.loads(resp.read())["price"])
            except Exception as exc:
                log(f"coinbase price failed for {sym}: {exc}")
    return prices


def seed_history() -> dict[str, list[float]]:
    """Seed each symbol with recent 15-minute closes from Kraken."""
    hist: dict[str, list[float]] = {}
    for sym in SYMBOLS:
        closes: list[float] = []
        try:
            req = urllib.request.Request(
                f"https://api.kraken.com/0/public/OHLC?pair={KRAKEN_PAIR[sym]}&interval=15",
                headers={"User-Agent": "predicted-perps-week-01"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                doc = json.loads(resp.read())
            rows = next(v for k, v in doc["result"].items() if k != "last")
            closes = [float(r[4]) for r in rows[-48:]]
        except Exception as exc:
            log(f"seed history failed for {sym}: {exc}")
        hist[sym] = closes
    return hist


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def signal(history: list[float]) -> int:
    if len(history) < 20:
        return 0
    fast, slow = ema(history, 8), ema(history, 32)
    if slow <= 0:
        return 0
    spread = (fast - slow) / slow
    if spread > SIGNAL_BAND:
        return 1
    if spread < -SIGNAL_BAND:
        return -1
    return 0


class Bot:
    def __init__(self) -> None:
        key = os.environ.get("CT_API_KEY", "").strip()
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not key or len(commit8) != 8:
            raise SystemExit("CT_API_KEY and RACE_COMMIT8 (8 hex) are required")
        self.client = Client(key)
        self.commit8 = commit8
        self.state_path = Path(os.environ.get("BOT_STATE", "../bot-state.json"))
        self.poll = max(20, int(os.environ.get("POLL_SEC", "60")))
        self.state = self.load_state()
        self.history = seed_history()
        for sym, closes in self.history.items():
            log(f"seeded {sym} with {len(closes)} closes, signal={signal(closes)}")

    def load_state(self) -> dict:
        if self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text())
            except Exception:
                pass
        return {"seq": 0, "fills": 0, "day": "", "day_start_equity": 0.0,
                "locked_day": "", "last_open": {}, "probe_done": False,
                "probe_open_at": 0.0, "last_probe_at": 0.0}

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def next_id(self) -> str:
        self.state["seq"] += 1
        self.save_state()
        return f"mf1.{self.commit8}.{self.state['seq']}"

    def place(self, symbol: str, side: str, notional: float | None = None,
              qty: str | None = None) -> bool:
        payload = {"client_order_id": self.next_id(), "symbol": symbol,
                   "asset_class": "crypto", "side": side, "type": "market",
                   "time_in_force": "gtc"}
        if notional is not None:
            payload["notional"] = f"{notional:.2f}"
        if qty is not None:
            payload["qty"] = qty
        try:
            resp = self.client.order(payload)
        except Exception as exc:
            log(f"ORDER FAILED {side} {symbol} {payload['client_order_id']}: {exc}")
            return False
        order = resp.get("order") or {}
        if not order:
            log(f"ORDER REFUSED {side} {symbol} {payload['client_order_id']}: {str(resp)[:300]}")
            return False
        filled = float(order.get("filled_qty") or 0)
        status = order.get("status")
        if filled > 0 or status == "filled":
            self.state["fills"] += 1
            self.save_state()
        log(f"order {payload['client_order_id']} {side} {symbol} "
            f"notional={payload.get('notional')} qty={payload.get('qty')} "
            f"status={status} filled_qty={order.get('filled_qty')} "
            f"avg_fill={order.get('avg_fill_price')} fees={order.get('fees')}")
        return True

    def positions(self) -> dict[str, dict]:
        doc = self.client.get("/v1/positions")
        out = {}
        for item in doc.get("items", []):
            if float(item.get("qty") or 0) != 0:
                out[item["symbol"]] = item
        return out

    def flatten(self, positions: dict[str, dict], why: str) -> None:
        for sym, pos in positions.items():
            qty = float(pos["qty"])
            side = "sell" if qty > 0 else "buy"
            log(f"flatten {sym} qty={qty} ({why})")
            self.place(sym, side, qty=str(abs(qty)))

    def tick(self) -> bool:
        """One cycle. Returns False when the bot should exit for good."""
        now = time.time()
        account = self.client.get("/v1/account")
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        positions = self.positions()
        prices = fetch_prices()
        for sym, price in prices.items():
            self.history[sym] = (self.history[sym] + [price])[-240:]

        # Fills land asynchronously after an "accepted" response, so the
        # authoritative fill count comes from /v1/fills each tick.
        try:
            fills_doc = self.client.get("/v1/fills")
            perp_fills = sum(1 for f in fills_doc.get("items", [])
                             if str(f.get("symbol", "")).endswith("-PERP.HYPERLIQUID"))
            if perp_fills != self.state["fills"]:
                self.state["fills"] = perp_fills
                self.save_state()
        except Exception as exc:
            log(f"fills sync failed: {exc}")

        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state["day"] != day:
            self.state["day"] = day
            self.state["day_start_equity"] = equity
            self.save_state()
            log(f"new UTC day {day}, start equity {equity:.2f}")
        day_pnl = equity / self.state["day_start_equity"] - 1 if self.state["day_start_equity"] else 0.0

        gross = sum(abs(float(p.get("market_value") or 0)) for p in positions.values())
        log(f"tick equity={equity:.2f} day_pnl={day_pnl*100:+.3f}% fills={self.state['fills']} "
            f"positions={ {s: p['qty'] for s, p in positions.items()} } gross=${gross:.0f}")

        if now >= FLATTEN_AT:
            self.flatten(positions, "deadline approach")
            log("deadline flatten done; exiting")
            return False
        if equity < RUIN_EQUITY:
            self.flatten(positions, "ruin guard")
            log("ruin guard hit; exiting")
            return False
        if self.state["locked_day"] == day:
            if positions:
                self.flatten(positions, "daily lock")
            return True
        if day_pnl >= DAY_LOCK_UP or day_pnl <= DAY_LOCK_DOWN:
            log(f"daily lock triggered day_pnl={day_pnl*100:+.3f}%")
            self.flatten(positions, "daily lock")
            self.state["locked_day"] = day
            self.save_state()
            return True

        # Stop / take-profit on open positions.
        for sym, pos in list(positions.items()):
            qty = float(pos["qty"])
            avg = float(pos.get("avg_cost") or 0)
            mark = float(pos.get("mark_price") or prices.get(sym) or 0)
            if avg <= 0 or mark <= 0:
                continue
            move = (mark / avg - 1) * (1 if qty > 0 else -1)
            if move <= STOP_PCT or move >= TAKE_PCT:
                log(f"{'stop' if move <= STOP_PCT else 'take'} {sym} move={move*100:+.2f}%")
                self.place(sym, "sell" if qty > 0 else "buy", qty=str(abs(qty)))
                positions.pop(sym, None)

        # Activity probe: one small BTC round trip at start; late-window
        # top-ups if fills are still short of the gate.
        btc = "BTC-PERP.HYPERLIQUID"
        probe_open = self.state.get("probe_open_at", 0.0)
        if probe_open and now - probe_open >= 300 and btc in positions:
            pos = positions[btc]
            qty = float(pos["qty"])
            log("closing activity probe")
            self.place(btc, "sell" if qty > 0 else "buy", qty=str(abs(qty)))
            self.state["probe_open_at"] = 0.0
            self.save_state()
            return True
        need_probe = (not self.state["probe_done"]) or (
            self.state["fills"] < 12 and DEADLINE - now < 48 * 3600
            and now - self.state.get("last_probe_at", 0.0) > 1800)
        if need_probe and not positions and not probe_open:
            log(f"activity probe open ${PROBE_NOTIONAL:.0f} {btc} fills={self.state['fills']}")
            if self.place(btc, "buy", notional=PROBE_NOTIONAL):
                self.state["probe_done"] = True
                self.state["probe_open_at"] = now
                self.state["last_probe_at"] = now
                self.save_state()
            return True
        if probe_open:
            return True  # let the probe round trip finish undisturbed

        # Trend targets.
        gross = sum(abs(float(p.get("market_value") or 0)) for p in positions.values())
        for sym in SYMBOLS:
            price = prices.get(sym)
            if not price:
                continue
            sig = signal(self.history[sym])
            target = sig * equity * MAX_PER_SYMBOL
            pos = positions.get(sym)
            current = float(pos.get("market_value") or 0) if pos else 0.0
            delta = target - current
            if abs(delta) < equity * MIN_DELTA_FRAC:
                continue
            if target == 0 and pos:
                qty = float(pos["qty"])
                log(f"signal flat: close {sym} qty={qty}")
                self.place(sym, "sell" if qty > 0 else "buy", qty=str(abs(qty)))
                continue
            if pos and (float(pos["qty"]) > 0) != (target > 0):
                qty = float(pos["qty"])
                log(f"signal flip: close {sym} qty={qty} before reversing next tick")
                self.place(sym, "sell" if qty > 0 else "buy", qty=str(abs(qty)))
                continue
            if now - self.state["last_open"].get(sym, 0.0) < COOLDOWN_SEC:
                continue
            if gross + abs(delta) > equity * MAX_GROSS and abs(delta) > abs(current):
                log(f"gross cap: skip {sym}")
                continue
            side = "buy" if delta > 0 else "sell"
            log(f"signal {sig:+d}: {side} ${abs(delta):.0f} {sym} @~{price}")
            if self.place(sym, side, notional=abs(delta)):
                self.state["last_open"][sym] = now
                self.save_state()
                gross += abs(delta)
        return True

    def run(self) -> int:
        log(f"Harbor Steady Perps bot start commit8={self.commit8} seq={self.state['seq']} "
            f"fills={self.state['fills']}")
        while True:
            try:
                if not self.tick():
                    return 0
            except Exception as exc:
                log(f"tick error: {exc}")
            time.sleep(self.poll)


if __name__ == "__main__":
    sys.exit(Bot().run())
