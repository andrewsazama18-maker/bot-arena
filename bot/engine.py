"""Paper-trading arena: six strategies, each with $1,000 of fake USD.

Runs on a timer in GitHub Actions. Each run it:
  1. loads data/state.json (portfolios, trades, history)
  2. pulls hourly candles and current prices (Coinbase for crypto, Yahoo for stocks)
  3. lets every strategy decide, simulating fills with a 0.1% fee
  4. writes the new state back for the dashboard to read

No real money and no broker are involved. Standard library only.
"""

import json
import math
import os
import random
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "docs", "data", "state.json")

START_CASH = 1000.0
FEE = 0.001            # 0.1% per fill, covers fees and slippage
STOP_LOSS = -0.08      # sell a dip-buy position after an 8% loss
MAX_HISTORY = 3000     # equity points kept (about a month at 15-minute runs)
MAX_TRADES = 1500

CRYPTO = ["BTC", "ETH", "SOL"]
STOCKS = ["SPY", "QQQ", "AAPL", "NVDA", "TSLA", "MSFT"]
ASSETS = STOCKS + CRYPTO
NY = ZoneInfo("America/New_York")

STRATEGIES = [
    {"id": "hold", "name": "Buy and hold",
     "about": "Splits $1,000 evenly across all nine assets once and never sells. The benchmark to beat."},
    {"id": "ma", "name": "Trend follower",
     "about": "Buys when the 10-hour average price rises above the 30-hour average, sells when it drops back below."},
    {"id": "rsi", "name": "Dip buyer",
     "about": "Buys when RSI(14) falls under 30 (oversold) and sells when it climbs over 65, or after an 8% loss."},
    {"id": "mom", "name": "Momentum rotation",
     "about": "Once a day, holds the three assets with the biggest gains over the last five days, if they are up."},
    {"id": "boll", "name": "Bounce trader",
     "about": "Buys when price drops below the lower Bollinger band and sells when it gets back to the 20-hour average."},
    {"id": "monkey", "name": "Random monkey",
     "about": "Buys and sells at random. If a strategy cannot beat the monkey, it is not a strategy."},
]

UA = {"User-Agent": "Mozilla/5.0 (paper-trading-arena; educational)"}


# ---------------------------------------------------------------- data

def get_json(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # network hiccup or rate limit
            last = e
            time.sleep(2 * (i + 1))
    raise last


def crypto_data(sym):
    """Hourly closes (oldest first) plus the live price from Coinbase."""
    candles = get_json(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles?granularity=3600")
    candles.sort(key=lambda c: c[0])
    closes = [float(c[4]) for c in candles]
    tick = get_json(f"https://api.exchange.coinbase.com/products/{sym}-USD/ticker")
    price = float(tick["price"])
    return {"closes": closes[:-1] + [price], "price": price, "open": True, "asof": int(time.time())}


def stock_data(sym):
    """Hourly closes plus the latest price from Yahoo Finance's chart endpoint."""
    last = None
    for host in ("query1", "query2"):
        try:
            j = get_json(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?interval=1h&range=1mo")
            res = j["chart"]["result"][0]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            meta = res["meta"]
            price = float(meta.get("regularMarketPrice") or closes[-1])
            mtime = int(meta.get("regularMarketTime") or 0)
            if closes:
                closes[-1] = price
            return {"closes": closes, "price": price, "open": market_open(mtime), "asof": mtime}
        except Exception as e:
            last = e
    raise last


def market_open(last_trade_ts):
    """Regular US session, and Yahoo saw a trade in the last 30 minutes (catches holidays)."""
    now = datetime.now(NY)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    if not (9 * 60 + 30 <= mins < 16 * 60):
        return False
    return time.time() - last_trade_ts < 30 * 60


def load_market():
    market, errors = {}, []
    for s in CRYPTO:
        try:
            market[s] = crypto_data(s)
        except Exception as e:
            errors.append(f"{s}: {e}")
    for s in STOCKS:
        try:
            market[s] = stock_data(s)
        except Exception as e:
            errors.append(f"{s}: {e}")
    return market, errors


# ---------------------------------------------------------------- indicators

def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def rsi(xs, n=14):
    if len(xs) < n + 1:
        return None
    gains = losses = 0.0
    for a, b in zip(xs[-n - 1:-1], xs[-n:]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = (gains / n) / (losses / n)
    return 100 - 100 / (1 + rs)


def bollinger(xs, n=20, k=2):
    if len(xs) < n:
        return None
    w = xs[-n:]
    m = sum(w) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
    return m - k * sd, m, m + k * sd


def momentum(sym, xs):
    bars = 120 if sym in CRYPTO else 35   # about five days of hourly bars
    if len(xs) <= bars:
        bars = len(xs) - 1
    if bars < 5:
        return None
    return xs[-1] / xs[-1 - bars] - 1


# ---------------------------------------------------------------- portfolio

def new_portfolio():
    return {"cash": START_CASH, "pos": {}, "basis": {}, "flags": {}}


def equity(p, prices):
    return p["cash"] + sum(q * prices.get(s, 0) for s, q in p["pos"].items())


def buy(state, sid, sym, dollars, price, reason, now):
    p = state["portfolios"][sid]
    dollars = min(dollars, p["cash"])
    if dollars < 5 or price <= 0:
        return
    qty = dollars * (1 - FEE) / price
    p["cash"] -= dollars
    old = p["pos"].get(sym, 0)
    p["basis"][sym] = (p["basis"].get(sym, 0) * old + price * qty) / (old + qty)
    p["pos"][sym] = old + qty
    log(state, sid, "buy", sym, qty, price, dollars, reason, now)


def sell(state, sid, sym, price, reason, now):
    p = state["portfolios"][sid]
    qty = p["pos"].pop(sym, 0)
    if qty <= 0:
        return
    value = qty * price * (1 - FEE)
    pnl = value - qty * p["basis"].pop(sym, price)
    p["cash"] += value
    log(state, sid, "sell", sym, qty, price, value, reason, now, pnl)


def log(state, sid, side, sym, qty, price, value, reason, now, pnl=None):
    t = {"t": now, "s": sid, "side": side, "sym": sym, "qty": round(qty, 8),
         "price": round(price, 4), "value": round(value, 2), "why": reason}
    if pnl is not None:
        t["pnl"] = round(pnl, 2)
    state["trades"].append(t)


# ---------------------------------------------------------------- strategies

def slot(p, prices, frac=0.2):
    return equity(p, prices) * frac


def run_hold(state, m, prices, now):
    p = state["portfolios"]["hold"]
    bought = p["flags"].setdefault("bought", [])
    per = START_CASH / len(ASSETS)
    for s in ASSETS:
        if s in m and m[s]["open"] and s not in bought:
            buy(state, "hold", s, per, m[s]["price"], "Initial even split", now)
            bought.append(s)


def run_ma(state, m, prices, now):
    p = state["portfolios"]["ma"]
    for s, d in m.items():
        if not d["open"]:
            continue
        f, sl = sma(d["closes"], 10), sma(d["closes"], 30)
        if f is None or sl is None:
            continue
        if f > sl and s not in p["pos"] and len(p["pos"]) < 5:
            buy(state, "ma", s, slot(p, prices), d["price"], f"10h avg {f:,.2f} crossed above 30h avg {sl:,.2f}", now)
        elif f < sl and s in p["pos"]:
            sell(state, "ma", s, d["price"], f"10h avg {f:,.2f} fell below 30h avg {sl:,.2f}", now)


def run_rsi(state, m, prices, now):
    p = state["portfolios"]["rsi"]
    for s, d in m.items():
        if not d["open"]:
            continue
        r = rsi(d["closes"])
        if r is None:
            continue
        if s in p["pos"]:
            chg = d["price"] / p["basis"][s] - 1
            if r > 65:
                sell(state, "rsi", s, d["price"], f"RSI {r:.0f}, no longer oversold", now)
            elif chg <= STOP_LOSS:
                sell(state, "rsi", s, d["price"], f"Stop loss at {chg:.1%}", now)
        elif r < 30 and len(p["pos"]) < 5:
            buy(state, "rsi", s, slot(p, prices), d["price"], f"RSI {r:.0f}, oversold", now)


def run_mom(state, m, prices, now):
    p = state["portfolios"]["mom"]
    today = datetime.now(NY).strftime("%Y-%m-%d")
    done = p["flags"].get("days", {})
    scores = {s: momentum(s, d["closes"]) for s, d in m.items()}
    ranked = sorted([(v, s) for s, v in scores.items() if v is not None and v > 0], reverse=True)
    target = [s for _, s in ranked[:3]]
    # rebalance once per day per asset class, when that class can trade
    for cls, members in (("crypto", CRYPTO), ("stocks", STOCKS)):
        if done.get(cls) == today:
            continue
        live = [s for s in members if s in m and m[s]["open"]]
        if not live:
            continue
        for s in list(p["pos"]):
            if s in live and s not in target:
                sell(state, "mom", s, m[s]["price"], f"Dropped out of top 3 (5-day {scores[s]:+.1%})", now)
        wanted = [s for s in target if s in live and s not in p["pos"]]
        open_slots = 3 - len(p["pos"])
        for s in wanted[:max(open_slots, 0)]:
            share = p["cash"] / max(open_slots, 1)
            buy(state, "mom", s, share, m[s]["price"], f"Top 3 by 5-day gain ({scores[s]:+.1%})", now)
            open_slots -= 1
        done[cls] = today
    p["flags"]["days"] = done


def run_boll(state, m, prices, now):
    p = state["portfolios"]["boll"]
    for s, d in m.items():
        if not d["open"]:
            continue
        b = bollinger(d["closes"])
        if b is None:
            continue
        lo, mid, _ = b
        if s in p["pos"]:
            chg = d["price"] / p["basis"][s] - 1
            if d["price"] >= mid:
                sell(state, "boll", s, d["price"], f"Bounced back to the 20h average {mid:,.2f}", now)
            elif chg <= STOP_LOSS:
                sell(state, "boll", s, d["price"], f"Stop loss at {chg:.1%}", now)
        elif d["price"] < lo and len(p["pos"]) < 5:
            buy(state, "boll", s, slot(p, prices), d["price"], f"Below the lower band {lo:,.2f}", now)


def run_monkey(state, m, prices, now):
    p = state["portfolios"]["monkey"]
    rng = random.Random(now)
    live = [s for s, d in m.items() if d["open"]]
    if not live or rng.random() > 0.15:
        return
    held = [s for s in p["pos"] if s in live]
    if held and (rng.random() < 0.5 or p["cash"] < 20):
        s = rng.choice(held)
        sell(state, "monkey", s, m[s]["price"], "Felt like it", now)
    else:
        s = rng.choice(live)
        buy(state, "monkey", s, slot(p, prices, 0.25), m[s]["price"], "Picked at random", now)


RUNNERS = {"hold": run_hold, "ma": run_ma, "rsi": run_rsi, "mom": run_mom,
           "boll": run_boll, "monkey": run_monkey}


# ---------------------------------------------------------------- main

def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            st = json.load(f)
    else:
        st = {"started": int(time.time()), "trades": [], "history": [], "portfolios": {}}
    for s in STRATEGIES:
        st["portfolios"].setdefault(s["id"], new_portfolio())
    return st


def thin(history):
    """Keep the newest points exact; thin older ones to every 4th so the file stays small."""
    if len(history) <= MAX_HISTORY:
        return history
    cut = len(history) - MAX_HISTORY // 2
    return history[:cut][::4] + history[cut:]


def run(market=None, errors=None, now=None):
    now = now or int(time.time())
    state = load_state()
    if market is None:
        market, errors = load_market()
    prices = {s: d["price"] for s, d in market.items()}
    # carry forward the last known price for anything that failed to load this run
    for s, v in state.get("prices", {}).items():
        prices.setdefault(s, v["price"])

    for strat in STRATEGIES:
        RUNNERS[strat["id"]](state, market, prices, now)

    state["strategies"] = STRATEGIES
    state["assets"] = {"crypto": CRYPTO, "stocks": STOCKS}
    state["prices"] = {
        s: {"price": round(prices[s], 4),
            "open": market[s]["open"] if s in market else False,
            "chg24": (round(market[s]["closes"][-1] / market[s]["closes"][-(25 if s in CRYPTO else 8)] - 1, 5)
                      if s in market and len(market[s]["closes"]) > 25 else None)}
        for s in ASSETS if s in prices
    }
    state["market_open"] = any(market[s]["open"] for s in STOCKS if s in market)
    state["last_run"] = now
    state["errors"] = errors or []
    state["start_cash"] = START_CASH
    state["history"].append({"t": now, **{sid: round(equity(p, prices), 2)
                                          for sid, p in state["portfolios"].items()}})
    state["history"] = thin(state["history"])
    state["trades"] = state["trades"][-MAX_TRADES:]

    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)

    board = sorted(((equity(p, prices), sid) for sid, p in state["portfolios"].items()), reverse=True)
    print("Run", datetime.fromtimestamp(now, timezone.utc).isoformat(), "| stock market open:", state["market_open"])
    for eq, sid in board:
        print(f"  {sid:7s} ${eq:9.2f}")
    if errors:
        print("Data errors:", *errors, sep="\n  ")
    if len(market) == 0:
        sys.exit("No market data loaded")


if __name__ == "__main__":
    run()
