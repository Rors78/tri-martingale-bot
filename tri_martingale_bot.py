#!/usr/bin/env python3
# Tri-Pair Martingale Paper Bot (Kraken-first, CoinGecko fallback)
# Pairs: BTC/USDT, ETH/USDT, XRP/USDT ONLY
# - Paper trading (no real orders)
# - Tuned scaling: grid buys on dips, closes at TP%, optional SL%
# - Works on Pydroid3 (Android) and desktop Python 3.9+

import requests, time, math, logging, threading
from datetime import datetime
from typing import Dict, List, Tuple, Optional

# ===============================
# USER CONFIG
# ===============================
POLL_SECONDS = 10                 # How often to check price
LOG_LEVEL = "INFO"                # DEBUG for extra details
USD_EQUIV_OK = True               # Allow CoinGecko USD as USDT proxy if Kraken fails

# Per-pair params (90 USDT bankroll each by default)
PAIR_CONFIGS = {
    "BTC/USDT": {
        "total_invest": 90.0,
        "initial_order": 10.0,
        "price_scale": 0.005,   # 0.5% grid spacing (BTC moves slower)
        "take_profit": 0.008,   # 0.8% TP
        "safety_orders": 8,
        "vol_scale": 1.25,
        "step_scale": 1.15,
        "stop_loss_pct": 0.09   # 9% SL from average
    },
    "ETH/USDT": {
        "total_invest": 90.0,
        "initial_order": 10.0,
        "price_scale": 0.007,   # 0.7%
        "take_profit": 0.012,   # 1.2% TP
        "safety_orders": 8,
        "vol_scale": 1.25,
        "step_scale": 1.15,
        "stop_loss_pct": 0.09
    },
    "XRP/USDT": {
        "total_invest": 90.0,
        "initial_order": 10.0,
        "price_scale": 0.010,   # 1.0% (noisier)
        "take_profit": 0.015,   # 1.5% TP
        "safety_orders": 8,
        "vol_scale": 1.25,
        "step_scale": 1.15,
        "stop_loss_pct": 0.10
    },
}

# ===============================
# LOGGING
# ===============================
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)

# ===============================
# PRICE FEEDS
# ===============================
def get_price_kraken(symbol: str) -> Optional[float]:
    # Kraken public Ticker. Handles pair key aliasing.
    pair_plain = symbol.replace("/", "")
    url = f"https://api.kraken.com/0/public/Ticker?pair={pair_plain}"
    try:
        j = requests.get(url, timeout=10).json()
        res = j.get("result", {})
        if not res:
            return None
        # common aliases
        alias_map = {
            "BTCUSDT": ["XBTUSDT", "XXBTZUSDT", "XBTZUSDT"],
            "ETHUSDT": ["ETHUSDT", "XETHZUSDT", "XETHZUSD"],
            "XRPUSDT": ["XRPUSDT", "XXRPZUSDT", "XXRPZUSD", "XRPZUSDT"],
        }
        keys = [pair_plain] + alias_map.get(pair_plain, []) + list(res.keys())
        for k in keys:
            if k in res:
                return float(res[k]["c"][0])
        return None
    except Exception:
        return None

def get_price_coingecko(symbol: str) -> Optional[float]:
    # Fallback to CoinGecko USD price (treated ~USDT).
    ids = {
        "BTC/USDT": "bitcoin",
        "ETH/USDT": "ethereum",
        "XRP/USDT": "ripple",
    }
    cid = ids.get(symbol)
    if not cid:
        return None
    url = f"https://api.coingecko.com/api/v3/simple/price?ids={cid}&vs_currencies=usd"
    try:
        j = requests.get(url, timeout=10).json()
        return float(j[cid]["usd"])
    except Exception:
        return None

def get_price(symbol: str) -> Optional[float]:
    p = get_price_kraken(symbol)
    if p is None and USD_EQUIV_OK:
        p = get_price_coingecko(symbol)
    return p

# ===============================
# MARTINGALE ENGINE (paper)
# ===============================
class MartingaleEngine:
    def __init__(self, symbol: str, cfg: Dict):
        self.symbol = symbol
        self.cfg = cfg
        self.reset_state()

    def reset_state(self):
        self.grid: List[Tuple[float, float]] = []  # list of (buy_price, usdt_amount)
        self.total_usdt_committed: float = 0.0
        self.qty: float = 0.0                       # coin amount
        self.cost: float = 0.0                      # total cost in USDT
        self.avg: Optional[float] = None
        self.base_price: Optional[float] = None
        self.lowest_price_in_cycle: Optional[float] = None
        self.cycle_pnl_usdt: float = 0.0
        self.cumulative_pnl_usdt: float = 0.0

    def _build_grid(self, start_price: float):
        self.grid.clear()
        vol = self.cfg["initial_order"]
        step0 = self.cfg["price_scale"]
        for i in range(self.cfg["safety_orders"]):
            step = step0 * (self.cfg["step_scale"] ** i)      # growing step size
            level_price = round(start_price * (1.0 - step), 6)
            self.grid.append((level_price, round(vol, 4)))    # USDT per buy
            vol *= self.cfg["vol_scale"]
        self.base_price = start_price
        self.lowest_price_in_cycle = start_price
        logging.info(f"[{self.symbol}] Grid built from {start_price:.4f} with {len(self.grid)} levels.")

    def _maybe_buy(self, price: float):
        if not self.grid:
            return
        next_price, usdt_amt = self.grid[0]
        if price <= next_price and (self.total_usdt_committed + usdt_amt) <= self.cfg["total_invest"]:
            # execute buy
            self.grid.pop(0)
            buy_qty = usdt_amt / price
            self.qty += buy_qty
            self.cost += usdt_amt
            self.total_usdt_committed += usdt_amt
            self.avg = self.cost / self.qty
            self.lowest_price_in_cycle = min(self.lowest_price_in_cycle or price, price)
            logging.info(f"[{self.symbol}] BUY ${usdt_amt:.2f} @ {price:.4f} | qty {buy_qty:.6f} | avg {self.avg:.4f} | used ${self.total_usdt_committed:.2f}/{self.cfg['total_invest']:.2f}")

    def _maybe_take_profit(self, price: float) -> bool:
        if self.qty <= 0 or self.avg is None:
            return False
        tp_price = self.avg * (1.0 + self.cfg["take_profit"])
        if price >= tp_price:
            pnl = self.qty * (price - self.avg)
            self.cycle_pnl_usdt += pnl
            self.cumulative_pnl_usdt += pnl
            logging.info(f"[{self.symbol}] TAKE PROFIT @ {price:.4f} | PnL +${pnl:.2f} | Cum ${self.cumulative_pnl_usdt:.2f}")
            self.reset_state()
            self._build_grid(price)  # rebuild around new price
            return True
        return False

    def _maybe_stop_loss(self, price: float) -> bool:
        if self.qty <= 0 or self.avg is None:
            return False
        sl_price = self.avg * (1.0 - self.cfg["stop_loss_pct"])
        if price <= sl_price:
            pnl = self.qty * (price - self.avg)
            self.cycle_pnl_usdt += pnl
            self.cumulative_pnl_usdt += pnl
            logging.warning(f"[{self.symbol}] STOP LOSS @ {price:.4f} | PnL ${pnl:.2f} | Cum ${self.cumulative_pnl_usdt:.2f}")
            self.reset_state()
            self._build_grid(price)  # rebuild off lower price
            return True
        return False

    def step(self):
        price = get_price(self.symbol)
        if price is None:
            logging.error(f"[{self.symbol}] Price fetch failed.")
            return

        if self.base_price is None:
            self._build_grid(price)

        # Buy logic (respect budget)
        self._maybe_buy(price)

        # Exit logic (TP or SL)
        if not self._maybe_take_profit(price):
            self._maybe_stop_loss(price)

        # Heartbeat
        if self.avg:
            dd = (price - self.avg) / self.avg * 100.0
            logging.debug(f"[{self.symbol}] price {price:.4f} | avg {self.avg:.4f} | DD {dd:.2f}% | used ${self.total_usdt_committed:.2f}")
        else:
            logging.debug(f"[{self.symbol}] price {price:.4f} | no position")

# ===============================
# RUNNER
# ===============================
def run_pair(symbol: str, cfg: Dict):
    eng = MartingaleEngine(symbol, cfg)
    logging.info(f"[{symbol}] Starting with config: {cfg}")
    while True:
        try:
            eng.step()
        except Exception as e:
            logging.exception(f"[{symbol}] Error: {e}")
        time.sleep(POLL_SECONDS)

def main():
    threads = []
    for sym, cfg in PAIR_CONFIGS.items():
        t = threading.Thread(target=run_pair, args=(sym, cfg), daemon=True)
        t.start()
        threads.append(t)

    logging.info("Tri-Pair Martingale Paper Bot running. CTRL+C to stop")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logging.info("Shutting down...")

if __name__ == "__main__":
    main()
