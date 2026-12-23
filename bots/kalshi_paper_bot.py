#!/usr/bin/env python3
"""
Kalshi BTC 15 min paper trading bot

Strategy: once 12 minutes of a 15 minute window have passed, if either side
(YES = BTC finishes at or above the target, NO = below) has a probability
above 80% but not above 91%, buy that side with fake money and hold it until
the market settles.

No Kalshi account, no API key, no real money. It only reads Kalshi's public
market data and keeps a pretend balance.

Run:   python3 kalshi_paper_bot.py        (Windows: py kalshi_paper_bot.py)
Stop:  Ctrl+C. Progress is saved, so the next run picks up where it left off.
Reset: delete paper_state.json and paper_trades.csv.

Files it creates next to itself:
  paper_trades.csv   one row per finished trade (open in Excel or Sheets)
  paper_state.json   balance and open positions
"""

import collections
import csv
import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ============================== SETTINGS ==============================
SERIES = "KXBTC15M"            # Kalshi's BTC 15 min series
START_BALANCE = 1000.00        # fake starting money, in dollars
DOLLARS_PER_TRADE = 10.00      # how much to spend per trade
SLIPPAGE = 0.01                # assume every fill is this much worse than the quoted price
ENTRY_AFTER_MINUTES = 12       # start looking this many minutes into a window
TRIGGER_PROB = 0.80            # buy a side once its probability is above this
MAX_PROB = 0.91                # but never buy a side that is above this
FEE_RATE = 0.07                # Kalshi taker fee: round up(0.07 x C x P x (1 - P))
POLL_SECONDS = 2               # how often to check prices
LIVE_TICKER = True             # one status line that updates every second
USE_ORDERBOOK = True           # read live prices from the order book (False = old market list)
FRESHNESS_EVERY_SECONDS = 300  # how often to print how fresh the prices are
STATUS_EVERY_SECONDS = 30      # used only if the live line is off
API_HOSTS = [
    "https://api.elections.kalshi.com/trade-api/v2",
    "https://external-api.kalshi.com/trade-api/v2",
]
# ======================================================================

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "paper_state.json")
TRADES_FILE = os.path.join(HERE, "paper_trades.csv")
CSV_COLUMNS = [
    "entered", "ticker", "target", "side", "probability", "price",
    "contracts", "cost", "fee", "result", "payout", "pnl", "balance",
]


# ----------------------------- Kalshi API -----------------------------

def get_json(path, params=None):
    """GET a Kalshi public endpoint, trying each host until one works."""
    query = ("?" + urllib.parse.urlencode(params)) if params else ""
    last_err = None
    for host in API_HOSTS:
        req = urllib.request.Request(
            host + path + query,
            headers={"Accept": "application/json", "User-Agent": "paper-bot/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.URLError as e:
            last_err = e
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise RuntimeError(
                    "SSL certificate error. On a Mac, open your Python folder in "
                    "Applications and run 'Install Certificates.command', then try again."
                )
    raise RuntimeError(f"Could not reach Kalshi: {last_err}")


def get_open_markets():
    data = get_json("/markets", {"series_ticker": SERIES, "status": "open", "limit": 100})
    return data.get("markets", []) or []


def get_market(ticker):
    return get_json("/markets/" + urllib.parse.quote(ticker)).get("market", {})


# ------------------------------ helpers ------------------------------

def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def read_price(m, name):
    """Price in dollars. Newer API uses *_dollars strings, older used cents."""
    v = m.get(name + "_dollars")
    if v not in (None, ""):
        return float(v)
    v = m.get(name)
    if v not in (None, ""):
        return float(v) / 100
    return None


def read_size(m, name):
    v = m.get(name + "_fp", m.get(name))
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def quote(m, side):
    """Return (probability, ask price, contracts available at ask) for a side."""
    if side == "yes":
        bid, ask = read_price(m, "yes_bid"), read_price(m, "yes_ask")
        avail = read_size(m, "yes_ask_size")
    else:
        bid, ask = read_price(m, "no_bid"), read_price(m, "no_ask")
        avail = read_size(m, "yes_bid_size")   # buying NO fills against YES bids
    if ask is None or not (0 < ask < 1):
        return None, None, None               # nothing to buy
    prob = (bid + ask) / 2 if bid and 0 < bid < 1 else ask
    return prob, ask, avail


def kalshi_fee(contracts, price):
    raw_cents = FEE_RATE * contracts * price * (1 - price) * 100
    return math.ceil(round(raw_cents, 6)) / 100


def target_of(m):
    t = m.get("floor_strike")
    if t is None:
        t = m.get("cap_strike")
    return t if t is not None else ""


def clock(ts=None):
    return datetime.fromtimestamp(ts or time.time()).strftime("%H:%M:%S")


def money(x):
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.2f}"


# ------------------------------- state -------------------------------

def new_state():
    return {
        "balance": START_BALANCE,
        "open": {},          # ticker -> position
        "watching": {},      # ticker -> close timestamp (in the entry zone, no trade yet)
        "done": [],          # tickers already handled
        "stats": {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0,
                  "spent": 0.0, "fees": 0.0, "contracts": 0, "skipped": 0},
    }


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return new_state()


def save_state(state):
    state["done"] = state["done"][-500:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def write_trade_row(row):
    new_file = not os.path.exists(TRADES_FILE)
    with open(TRADES_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        if new_file:
            w.writeheader()
        w.writerow(row)


# ------------------------------ strategy ------------------------------

def consider(m, state, now):
    """Paper buy this market if the strategy says so."""
    ticker = m.get("ticker")
    if not ticker or ticker in state["open"] or ticker in state["done"]:
        return
    open_t, close_t = parse_time(m["open_time"]), parse_time(m["close_time"])
    if now < open_t + ENTRY_AFTER_MINUTES * 60 or now >= close_t:
        return

    state["watching"][ticker] = close_t
    best = None
    for side in ("yes", "no"):
        prob, ask, avail = quote(m, side)
        if (prob is not None and TRIGGER_PROB < prob <= MAX_PROB
                and (best is None or prob > best[1])):
            best = (side, prob, ask, avail)
    if best is None:
        return                                   # keep checking until close

    side, prob, ask, avail = best
    ask = min(0.99, round(ask + SLIPPAGE, 4))   # you rarely get the exact quoted price
    contracts = int(DOLLARS_PER_TRADE // ask)
    if avail is not None and avail > 0:
        contracts = min(contracts, int(avail))   # can't buy more than is offered
    if contracts < 1:
        return
    cost = round(contracts * ask, 2)
    fee = kalshi_fee(contracts, ask)
    if cost + fee > state["balance"]:
        print(f"[{clock(now)}] Out of fake money, skipping {ticker}")
        return

    state["balance"] = round(state["balance"] - cost - fee, 2)
    state["open"][ticker] = {
        "ticker": ticker, "side": side, "probability": round(prob, 4), "price": ask,
        "contracts": contracts, "cost": cost, "fee": fee, "close_ts": close_t,
        "target": target_of(m), "entered": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
    }
    state["watching"].pop(ticker, None)
    state["done"].append(ticker)
    left = int(close_t - now)
    print(f"[{clock(now)}] BUY {side.upper()} {ticker}  prob {prob:.0%}  "
          f"{contracts} @ {ask:.2f}  cost {money(cost)} + fee {money(fee)}  "
          f"({left // 60}:{left % 60:02d} left)")


def settle_open(state, now):
    """Check closed positions for a result and pay them out."""
    for ticker, pos in list(state["open"].items()):
        if now < pos["close_ts"] + 5:
            continue
        m = get_market(ticker)
        result = (m.get("result") or "").lower()
        if result not in ("yes", "no"):
            continue                              # not settled yet
        won = result == pos["side"]
        payout = float(pos["contracts"]) if won else 0.0
        pnl = round(payout - pos["cost"] - pos["fee"], 2)
        state["balance"] = round(state["balance"] + payout, 2)

        s = state["stats"]
        s["trades"] += 1
        s["wins" if won else "losses"] += 1
        s["pnl"] = round(s["pnl"] + pnl, 2)
        s["spent"] = round(s["spent"] + pos["cost"], 2)
        s["fees"] = round(s["fees"] + pos["fee"], 2)
        s["contracts"] += pos["contracts"]

        write_trade_row({
            "entered": pos["entered"], "ticker": ticker, "target": pos["target"],
            "side": pos["side"].upper(), "probability": pos["probability"],
            "price": pos["price"], "contracts": pos["contracts"], "cost": pos["cost"],
            "fee": pos["fee"], "result": result.upper(), "payout": payout,
            "pnl": pnl, "balance": state["balance"],
        })
        del state["open"][ticker]
        tag = "WIN " if won else "LOSS"
        print(f"[{clock(now)}] {tag} {ticker}  result {result.upper()}  "
              f"P&L {money(pnl)}  balance {money(state['balance'])}")
        print_summary(state)


def expire_watching(state, now):
    """Windows that reached minute 12 but never hit 80% count as skipped."""
    for ticker, close_t in list(state["watching"].items()):
        if now >= close_t:
            del state["watching"][ticker]
            if ticker not in state["open"] and ticker not in state["done"]:
                state["done"].append(ticker)
                state["stats"]["skipped"] += 1
                print(f"[{clock(now)}] No trade on {ticker} (never between "
                      f"{TRIGGER_PROB:.0%} and {MAX_PROB:.0%})")


def print_summary(state):
    s = state["stats"]
    if s["trades"] == 0:
        print(f"    No finished trades yet. Balance {money(state['balance'])}")
        return
    win_rate = s["wins"] / s["trades"]
    breakeven = (s["spent"] + s["fees"]) / s["contracts"]
    print(f"    Trades {s['trades']}  W {s['wins']} / L {s['losses']}  "
          f"win rate {win_rate:.1%}  (need {breakeven:.1%} to break even)  "
          f"total P&L {money(s['pnl'])}  skipped windows {s['skipped']}")


def status_line(markets, state, now):
    parts = []
    for m in markets:
        try:
            left = int(parse_time(m["close_time"]) - now)
        except (KeyError, ValueError):
            continue
        if left <= 0:
            continue
        y, _, _ = quote(m, "yes")
        n, _, _ = quote(m, "no")
        ys = f"{y:.0%}" if y is not None else "?"
        ns = f"{n:.0%}" if n is not None else "?"
        parts.append(f"{m['ticker']} {left // 60}:{left % 60:02d} left  YES {ys} / NO {ns}")
    watching = " | ".join(parts) if parts else "waiting for the next window"
    print(f"[{clock(now)}] {watching}  |  balance {money(state['balance'])}  "
          f"open {len(state['open'])}")


# --------------------------- live order book ---------------------------

class Freshness:
    """Measures how often prices really change, so you can see whether they're live."""

    def __init__(self):
        self.last = {}
        self.gaps = {"book": collections.deque(maxlen=300), "list": collections.deque(maxlen=300)}
        self.last_report = time.time()

    def see(self, source, ticker, prices, now):
        old = self.last.get((source, ticker))
        if old is None or old[0] != prices:
            if old is not None:
                self.gaps[source].append(now - old[1])
            self.last[(source, ticker)] = (prices, now)
        if len(self.last) > 40:
            for key in sorted(self.last, key=lambda k: self.last[k][1])[:20]:
                del self.last[key]

    def report(self, now):
        if now - self.last_report < FRESHNESS_EVERY_SECONDS:
            return
        self.last_report = now
        parts = []
        for source, label in (("book", "order book"), ("list", "old market list")):
            g = sorted(self.gaps[source])
            parts.append(f"{label} every {g[len(g) // 2]:.0f}s" if g else f"{label}: no changes yet")
        print(f"[{clock(now)}] Price freshness (median time between changes): " + ", ".join(parts))


FRESH = Freshness()
BOOK = {"fails": 0, "retry_at": 0.0, "warned": False}


def best_bid(levels):
    """Highest bid in a list of [price, size] levels."""
    best = None
    for level in levels or []:
        try:
            price, size = float(level[0]), float(level[1])
        except (TypeError, ValueError, IndexError):
            continue
        if price >= 1:                    # older format: cents
            price /= 100
        if size > 0 and 0 < price < 1 and (best is None or price > best[0]):
            best = (price, size)
    return best


def refresh_quotes(m, now):
    """Swap the market list's prices (which lag about 30 seconds) for the live order book."""
    ticker = m["ticker"]
    m["quote_source"] = "list"
    FRESH.see("list", ticker, (m.get("yes_bid_dollars", m.get("yes_bid")),
                               m.get("yes_ask_dollars", m.get("yes_ask"))), now)
    if not USE_ORDERBOOK or now < BOOK["retry_at"]:
        return
    try:
        data = get_json("/markets/" + urllib.parse.quote(ticker) + "/orderbook")
    except Exception as e:
        BOOK["fails"] += 1
        if "401" in str(e) or BOOK["fails"] >= 5:
            BOOK["retry_at"] = now + 60
            if not BOOK["warned"]:
                print(f"[{clock(now)}] Order book unavailable ({e}). "
                      "Using the slower market list prices and retrying every minute.")
                BOOK["warned"] = True
        return
    if BOOK["warned"]:
        print(f"[{clock(now)}] Order book is working again.")
    BOOK["fails"], BOOK["warned"] = 0, False
    ob = data.get("orderbook_fp") or data.get("orderbook") or {}
    yes = best_bid(ob.get("yes_dollars") or ob.get("yes"))
    no = best_bid(ob.get("no_dollars") or ob.get("no"))
    if yes is None and no is None:
        return                            # empty book: keep the list prices
    m["yes_bid_dollars"] = f"{yes[0]:.4f}" if yes else "0"
    m["no_bid_dollars"] = f"{no[0]:.4f}" if no else "0"
    m["yes_ask_dollars"] = f"{1 - no[0]:.4f}" if no else "1"   # a NO bid at X is a YES offer at 1 - X
    m["no_ask_dollars"] = f"{1 - yes[0]:.4f}" if yes else "1"
    m["yes_bid_size_fp"] = yes[1] if yes else 0
    m["yes_ask_size_fp"] = no[1] if no else 0
    m["quote_source"] = "book"
    FRESH.see("book", ticker, (m["yes_bid_dollars"], m["yes_ask_dollars"]), now)


# ---------------------------- live ticker ----------------------------

class LiveConsole:
    """Keeps one status line at the bottom that redraws every second.
    Any normal print wipes that line first, so messages never get mixed up."""

    def __init__(self, stream):
        self.stream = stream
        self.shown = False

    def write(self, s):
        if self.shown and s:
            self.stream.write("\r\033[K")
            self.shown = False
        return self.stream.write(s)

    def flush(self):
        self.stream.flush()

    def ticker(self, text):
        width = shutil.get_terminal_size((100, 20)).columns - 1
        self.stream.write("\r\033[K" + text[:width])
        self.stream.flush()
        self.shown = True

    def __getattr__(self, name):
        return getattr(self.stream, name)


def start_ticker():
    """Turn on the live line if the terminal supports it. Returns the console or None."""
    if not LIVE_TICKER or not sys.stdout.isatty():
        return None
    if os.name == "nt":
        os.system("")                    # lets Windows terminals redraw a line in place
    console = LiveConsole(sys.stdout)
    sys.stdout = console
    return console


def mmss(sec):
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def current_market(markets, now):
    """The window that is running right now."""
    live = []
    for m in markets:
        try:
            o, c = parse_time(m["open_time"]), parse_time(m["close_time"])
        except (KeyError, ValueError):
            continue
        if o <= now < c:
            live.append((c, m))
    return min(live, key=lambda x: x[0])[1] if live else None


def ticker_text(markets, state, now):
    bal = f"bal {money(state['balance'])}"
    m = current_market(markets, now)
    if m is None:
        return f"[{clock(now)}] waiting for the next window  |  {bal}"
    open_t, close_t = parse_time(m["open_time"]), parse_time(m["close_time"])
    y, _, _ = quote(m, "yes")
    n, _, _ = quote(m, "no")
    odds = f"YES {y:.0%} / NO {n:.0%}" if y is not None and n is not None else "odds n/a"
    zone_t = open_t + ENTRY_AFTER_MINUTES * 60
    if m["ticker"] in state["open"]:
        zone = f"holding {state['open'][m['ticker']]['side'].upper()}"
    elif now < zone_t:
        zone = f"entry in {mmss(zone_t - now)}"
    else:
        zone = "ENTRY ZONE"
    return f"[{clock(now)}] {mmss(close_t - now)} left  {odds}  |  {zone}  |  {bal}"


# -------------------------------- main --------------------------------

def main():
    state = load_state()
    print("Kalshi BTC 15 min PAPER bot (fake money, no real orders)")
    print(f"Rule: after minute {ENTRY_AFTER_MINUTES}, buy the side above "
          f"{TRIGGER_PROB:.0%} (but not above {MAX_PROB:.0%}), "
          f"{money(DOLLARS_PER_TRADE)} per trade, hold to settlement")
    print(f"Trades log: {TRADES_FILE}")
    print_summary(state)
    print("Ctrl+C to stop.\n")

    console = start_ticker()
    markets, last_fetch, last_status, errors = [], 0, 0, 0
    while True:
        now = time.time()
        if now - last_fetch >= (POLL_SECONDS if errors < 5 else 30):
            last_fetch = now
            try:
                markets = get_open_markets()
                cur = current_market(markets, now)
                if cur is not None:
                    refresh_quotes(cur, now)
                for m in markets:
                    consider(m, state, now)
                FRESH.report(now)
                expire_watching(state, now)
                settle_open(state, now)
                save_state(state)
                if console is None and now - last_status >= STATUS_EVERY_SECONDS:
                    status_line(markets, state, now)
                    last_status = now
                errors = 0
            except RuntimeError as e:
                errors += 1
                print(f"[{clock(now)}] {e}")
                if "SSL" in str(e):
                    sys.exit(1)
            except Exception as e:                # keep running through blips
                errors += 1
                print(f"[{clock(now)}] Error ({type(e).__name__}): {e}")
        if console:
            console.ticker(ticker_text(markets, state, time.time()))
        time.sleep(max(0.05, 1 - (time.time() % 1)))   # tick once a second


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Final stats:")
        try:
            print_summary(load_state())
        except Exception:
            pass
