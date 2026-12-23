#!/usr/bin/env python3
"""
Kalshi BTC 15 min paper trading bot 3: momentum, sit out after a loss

Rules (from a strategy posted on r/algotrading):
  * BTC on Coinbase must be at least $22 past the window's target price
  * BTC's 5 minute move must be at least 0.02% in that same direction
  * Then buy that side if it costs between 32 and 80 cents, hold to settlement
  * After a losing trade, sit out the next 3 markets

Timing: the main version only enters between minute 5 and minute 13. From
minute 5 on, the 5 minute move covers only the current window. Stopping at
minute 13 avoids the last stretch, where prices jump fastest and bots fill
first. Two other timing versions run alongside so the data can show which
part of the window works best. Each version has its own fake $1,000.

No Kalshi account, no API key, no real money.

Run:   python3 kalshi_paper_bot_3.py        (Windows: py kalshi_paper_bot_3.py)
Stop:  Ctrl+C. Everything is saved, and the next run picks up where it left off.
Reset: delete the bot3_data folder.

Files in bot3_data/ (next to this script):
  trades.csv            every finished trade, with what the signal looked like at entry
  results.csv           how every window settled
  ticks_YYYY-MM-DD.csv  every price snapshot (odds, BTC, gap to target, 5 min move)
  state.json            balances, open positions, sit out timers
"""

import collections
import csv
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

# ============================== SETTINGS ==============================
SERIES = "KXBTC15M"            # Kalshi's BTC 15 min series
START_BALANCE = 1000.00        # fake money per version
DOLLARS_PER_TRADE = 10.00      # spent on each trade
SLIPPAGE = 0.01                # assume every fill is this much worse than the quoted price
MIN_GAP_DOLLARS = 22.0         # BTC must be at least this far past the target
MIN_MOVE_5M = 0.0002           # and have moved at least 0.02% the same way in 5 minutes
PRICE_FLOOR = 0.32             # only buy if the contract costs at least this
PRICE_CEILING = 0.80           # and at most this
SIT_OUT_AFTER_LOSS = 3         # markets to skip after a losing trade
FEE_RATE = 0.07                # Kalshi taker fee: round up(0.07 x C x P x (1 - P))
POLL_SECONDS = 2               # how often to pull prices
LIVE_TICKER = True             # one status line that updates every second
USE_ORDERBOOK = True           # read live prices from the order book (False = old market list)
FRESHNESS_EVERY_SECONDS = 300  # how often to print how fresh the prices are
STATUS_EVERY_SECONDS = 30      # used only if the live line is off

# When each version is allowed to enter, in minutes into the 15 minute window
TIMINGS = {
    "main":  {"start_min": 5,  "end_min": 13, "enabled": True},
    "early": {"start_min": 2,  "end_min": 7,  "enabled": True},
    "late":  {"start_min": 10, "end_min": 13, "enabled": True},
}

API_HOSTS = [
    "https://api.elections.kalshi.com/trade-api/v2",
    "https://external-api.kalshi.com/trade-api/v2",
]
BTC_PRICE_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
BTC_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60"
# ======================================================================

WINDOW_SECONDS = 15 * 60
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "bot3_data")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
TRADES_FILE = os.path.join(DATA_DIR, "trades.csv")
RESULTS_FILE = os.path.join(DATA_DIR, "results.csv")

TRADE_COLUMNS = ["version", "ticker", "side", "entered", "entry_minute", "secs_left",
                 "target", "btc_at_entry", "gap_dollars", "move_5m_pct", "entry_price",
                 "spread", "contracts", "cost", "fee", "result", "payout", "pnl",
                 "version_balance"]
RESULT_COLUMNS = ["ticker", "close_time", "target", "result"]
TICK_COLUMNS = ["time", "ticker", "secs_left", "target", "btc_spot", "gap_dollars",
                "move_5m_pct", "yes_bid", "yes_ask", "no_bid", "no_ask", "volume", "quote_source"]


# ----------------------------- data feeds -----------------------------

def fetch_json(url, timeout=10):
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "paper-bot/3.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def get_json(path, params=None):
    query = ("?" + urllib.parse.urlencode(params)) if params else ""
    last_err = None
    for host in API_HOSTS:
        try:
            return fetch_json(host + path + query)
        except urllib.error.URLError as e:
            last_err = e
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise SystemExit(
                    "SSL certificate error. On a Mac, open your Python folder in "
                    "Applications and run 'Install Certificates.command', then try again.")
    raise RuntimeError(f"Could not reach Kalshi: {last_err}")


def get_open_markets():
    data = get_json("/markets", {"series_ticker": SERIES, "status": "open", "limit": 100})
    return data.get("markets", []) or []


def get_market(ticker):
    return get_json("/markets/" + urllib.parse.quote(ticker)).get("market", {})


def get_btc_price():
    return float(fetch_json(BTC_PRICE_URL, timeout=5)["data"]["amount"])


class BtcHistory:
    """Recent BTC prices, used for the 5 minute move."""

    def __init__(self):
        self.points = collections.deque()

    def seed(self, now):
        """Fill the last 15 minutes from Coinbase candles so there's no 5 minute warm up."""
        try:
            for c in sorted(fetch_json(BTC_CANDLES_URL, timeout=8))[-16:]:
                if c[0] + 60 <= now:
                    self.points.append((c[0] + 60, float(c[4])))
        except Exception:
            pass

    def add(self, ts, price):
        if price is None:
            return
        self.points.append((ts, price))
        while self.points and ts - self.points[0][0] > 1200:
            self.points.popleft()

    def move(self, now, seconds=300, tolerance=60):
        """Fractional change over the last 5 minutes, or None without data that old."""
        if not self.points:
            return None
        latest = self.points[-1][1]
        for ts, p in reversed(self.points):
            if ts <= now - seconds:
                return (latest - p) / p if now - seconds - ts <= tolerance else None
        return None


# ------------------------------ helpers ------------------------------

def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def read_price(m, name):
    v = m.get(name + "_dollars")
    if v not in (None, ""):
        return float(v)
    v = m.get(name)
    if v not in (None, ""):
        return float(v) / 100
    return None


def read_num(m, name):
    v = m.get(name + "_fp", m.get(name))
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def book(m, side):
    if side == "yes":
        bid, ask, avail = read_price(m, "yes_bid"), read_price(m, "yes_ask"), read_num(m, "yes_ask_size")
    else:
        bid, ask, avail = read_price(m, "no_bid"), read_price(m, "no_ask"), read_num(m, "yes_bid_size")
    bid = bid if bid is not None and 0 < bid < 1 else None
    ask = ask if ask is not None and 0 < ask < 1 else None
    prob = (bid + ask) / 2 if (bid and ask) else (ask or bid)
    return {"bid": bid, "ask": ask, "prob": prob, "avail": avail}


def target_of(m):
    for k in ("floor_strike", "cap_strike"):
        v = m.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    for k in ("yes_sub_title", "subtitle", "title"):
        found = re.search(r"\$\s?([\d,]+(?:\.\d+)?)", m.get(k) or "")
        if found:
            return float(found.group(1).replace(",", ""))
    return None


def yes_means_above(m):
    return m.get("strike_type") not in ("less", "less_or_equal")


def kalshi_fee(contracts, price):
    return math.ceil(round(FEE_RATE * contracts * price * (1 - price) * 100, 6)) / 100


def clock(ts=None):
    return datetime.fromtimestamp(ts or time.time()).strftime("%H:%M:%S")


def stamp(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def money(x):
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


def mmss(sec):
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def event(msg, now):
    print(f"[{clock(now)}] {msg}")


def append_csv(path, columns, row):
    new_file = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        if new_file:
            w.writeheader()
        w.writerow(row)


def current_market(markets, now):
    live = []
    for m in markets:
        try:
            o, c = parse_time(m["open_time"]), parse_time(m["close_time"])
        except (KeyError, ValueError):
            continue
        if o <= now < c:
            live.append((c, m))
    return min(live, key=lambda x: x[0])[1] if live else None


# ------------------------------- state -------------------------------

def new_version():
    return {"balance": START_BALANCE, "open": {}, "done": [], "cooldown_until": 0,
            "stats": {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0, "risked": 0.0,
                      "peak": 0.0, "max_dd": 0.0, "sat_out": 0}}


def load_state():
    os.makedirs(DATA_DIR, exist_ok=True)
    state = {"versions": {}, "pending": {}}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    for name in TIMINGS:
        state["versions"].setdefault(name, new_version())
    return state


def save_state(state):
    for V in state["versions"].values():
        V["done"] = V["done"][-300:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ------------------------------ strategy ------------------------------

def signal(m, btc, move):
    """Returns (trade or None, short explanation). Shared by every version."""
    target = target_of(m)
    if btc is None or target is None:
        return None, "waiting for BTC price / target"
    if move is None:
        return None, "warming up BTC history"
    gap = btc - target
    if gap >= MIN_GAP_DOLLARS and move >= MIN_MOVE_5M:
        up = True
    elif gap <= -MIN_GAP_DOLLARS and move <= -MIN_MOVE_5M:
        up = False
    else:
        return None, "no signal"
    side = "yes" if up == yes_means_above(m) else "no"
    b = book(m, side)
    if not b["ask"] or not (PRICE_FLOOR <= b["ask"] <= PRICE_CEILING):
        price = f"{b['ask'] * 100:.0f}c" if b["ask"] else "none"
        return None, (f"{side.upper()} signal but {price} is outside "
                      f"{PRICE_FLOOR * 100:.0f} to {PRICE_CEILING * 100:.0f}c")
    return {"side": side, "book": b, "gap": gap, "move": move, "target": target,
            "btc": btc}, f"{side.upper()} signal at {b['ask'] * 100:.0f}c"


def try_enter(state, name, cfg, m, now, sig):
    V = state["versions"][name]
    ticker = m["ticker"]
    if ticker in V["open"] or ticker in V["done"]:
        return
    open_t, close_t = parse_time(m["open_time"]), parse_time(m["close_time"])

    if close_t <= V["cooldown_until"]:
        V["done"].append(ticker)
        V["stats"]["sat_out"] += 1
        event(f"{name:<6} sitting out {ticker} (recent loss)", now)
        return
    if any(p["close_ts"] <= now for p in V["open"].values()):
        return          # last trade hasn't settled yet, so we don't know if it lost

    minute = (now - open_t) / 60
    if not (cfg["start_min"] <= minute < cfg["end_min"]) or sig is None:
        return

    b = sig["book"]
    ask = b["ask"]
    ask = min(0.99, round(ask + SLIPPAGE, 4))   # you rarely get the exact quoted price
    contracts = int(DOLLARS_PER_TRADE // ask)
    if b["avail"] is not None and b["avail"] > 0:
        contracts = min(contracts, int(b["avail"]))
    if contracts < 1:
        return
    cost, fee = round(contracts * ask, 2), kalshi_fee(contracts, ask)
    if cost + fee > V["balance"]:
        event(f"{name:<6} out of fake money, skipped {ticker}", now)
        V["done"].append(ticker)
        return

    V["balance"] = round(V["balance"] - cost - fee, 2)
    V["open"][ticker] = {
        "side": sig["side"], "price": ask, "contracts": contracts, "cost": cost, "fee": fee,
        "close_ts": close_t, "entered": stamp(now), "entry_minute": round(minute, 2),
        "secs_left": int(close_t - now), "target": sig["target"], "btc": sig["btc"],
        "gap": round(sig["gap"], 2), "move": round(sig["move"] * 100, 4),
        "spread": round(b["ask"] - b["bid"], 2) if b["bid"] else "",
    }
    V["done"].append(ticker)
    event(f"{name:<6} BUY {sig['side'].upper()} {contracts} @ {ask:.2f}  "
          f"BTC {sig['gap']:+,.0f} vs target, 5m move {sig['move']:+.3%}, "
          f"minute {minute:.1f}", now)


def settle_pending(state, now):
    checked = 0
    for ticker, info in list(state["pending"].items()):
        if now < info["close_ts"] + 5 or checked >= 3:
            continue
        checked += 1
        result = (get_market(ticker).get("result") or "").lower()
        if result not in ("yes", "no"):
            if now > info["close_ts"] + 7200:
                del state["pending"][ticker]
                for V in state["versions"].values():
                    V["open"].pop(ticker, None)
                event(f"Gave up waiting for {ticker} to settle", now)
            continue
        append_csv(RESULTS_FILE, RESULT_COLUMNS, {
            "ticker": ticker, "close_time": stamp(info["close_ts"]),
            "target": info["target"], "result": result.upper()})
        del state["pending"][ticker]

        settled_any = False
        for name, V in state["versions"].items():
            pos = V["open"].pop(ticker, None)
            if not pos:
                continue
            settled_any = True
            payout = float(pos["contracts"]) if result == pos["side"] else 0.0
            pnl = round(payout - pos["cost"] - pos["fee"], 2)
            V["balance"] = round(V["balance"] + payout, 2)
            s = V["stats"]
            s["trades"] += 1
            s["wins" if pnl > 0 else "losses"] += 1
            s["pnl"] = round(s["pnl"] + pnl, 2)
            s["risked"] = round(s["risked"] + pos["cost"] + pos["fee"], 2)
            s["peak"] = max(s["peak"], s["pnl"])
            s["max_dd"] = round(max(s["max_dd"], s["peak"] - s["pnl"]), 2)
            append_csv(TRADES_FILE, TRADE_COLUMNS, {
                "version": name, "ticker": ticker, "side": pos["side"].upper(),
                "entered": pos["entered"], "entry_minute": pos["entry_minute"],
                "secs_left": pos["secs_left"], "target": pos["target"],
                "btc_at_entry": pos["btc"], "gap_dollars": pos["gap"],
                "move_5m_pct": pos["move"], "entry_price": pos["price"],
                "spread": pos["spread"], "contracts": pos["contracts"],
                "cost": pos["cost"], "fee": pos["fee"], "result": result.upper(),
                "payout": payout, "pnl": pnl, "version_balance": V["balance"],
            })
            msg = f"{name:<6} {'WIN ' if pnl > 0 else 'LOSS'} {pos['side'].upper()}  P&L {money(pnl)}"
            if pnl < 0:
                V["cooldown_until"] = max(V["cooldown_until"],
                                          pos["close_ts"] + SIT_OUT_AFTER_LOSS * WINDOW_SECONDS + 1)
                msg += f"  (sitting out the next {SIT_OUT_AFTER_LOSS} markets)"
            event(msg, now)
        if settled_any:
            print_table(state)


def log_tick(m, now, btc, move):
    target = target_of(m)
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    append_csv(os.path.join(DATA_DIR, f"ticks_{day}_book.csv"), TICK_COLUMNS, {
        "time": stamp(now), "ticker": m["ticker"],
        "secs_left": int(parse_time(m["close_time"]) - now), "target": target,
        "btc_spot": btc, "gap_dollars": round(btc - target, 2) if btc and target else "",
        "move_5m_pct": round(move * 100, 4) if move is not None else "",
        "yes_bid": read_price(m, "yes_bid"), "yes_ask": read_price(m, "yes_ask"),
        "no_bid": read_price(m, "no_bid"), "no_ask": read_price(m, "no_ask"),
        "volume": read_num(m, "volume"), "quote_source": m.get("quote_source", ""),
    })


# ------------------------------- output -------------------------------

def print_table(state):
    print(f"\n    {'version':<8}{'minutes':>9}{'trades':>8}{'win %':>7}{'P&L':>11}"
          f"{'ROI':>8}{'max DD':>10}{'sat out':>9}{'balance':>12}")
    for name, cfg in TIMINGS.items():
        if not cfg.get("enabled", True):
            continue
        V = state["versions"][name]
        s = V["stats"]
        wr = f"{s['wins'] / s['trades']:.0%}" if s["trades"] else "n/a"
        roi = f"{s['pnl'] / s['risked']:+.1%}" if s["risked"] else "n/a"
        mins = f"{cfg['start_min']} to {cfg['end_min']}"
        print(f"    {name:<8}{mins:>9}{s['trades']:>8}{wr:>7}{money(s['pnl']):>11}"
              f"{roi:>8}{money(s['max_dd']):>10}{s['sat_out']:>9}{money(V['balance']):>12}")
    print()


def status_line(m, now, btc, move, why):
    y, n = book(m, "yes")["prob"], book(m, "no")["prob"]
    odds = f"YES {y:.0%} / NO {n:.0%}" if y is not None and n is not None else "odds n/a"
    target = target_of(m)
    gap = f"  BTC {btc - target:+,.0f} vs target" if btc and target else ""
    mv = f"  5m {move:+.3%}" if move is not None else ""
    minute = (now - parse_time(m["open_time"])) / 60
    print(f"[{clock(now)}] {m['ticker']}  min {minute:.1f}  {odds}{gap}{mv}  |  {why}")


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


def ticker_text(snap, state, now):
    if not snap or now >= parse_time(snap["m"]["close_time"]):
        return f"[{clock(now)}] waiting for the next window"
    m = snap["m"]
    y, n = book(m, "yes")["prob"], book(m, "no")["prob"]
    odds = f"YES {y:.0%} / NO {n:.0%}" if y is not None and n is not None else "odds n/a"
    target = target_of(m)
    gap = f"  BTC {snap['btc'] - target:+,.0f}" if snap["btc"] and target else ""
    mv = f"  5m {snap['move']:+.3%}" if snap["move"] is not None else ""
    minute = (now - parse_time(m["open_time"])) / 60
    left = parse_time(m["close_time"]) - now
    return (f"[{clock(now)}] min {minute:.1f}  {mmss(left)} left  "
            f"{odds}{gap}{mv}  |  {snap['why']}")


# -------------------------------- main --------------------------------

def main():
    state = load_state()
    hist = BtcHistory()
    hist.seed(time.time())

    print("Kalshi BTC 15 min PAPER bot 3 (fake money, no real orders)")
    print(f"Rule: BTC {money(MIN_GAP_DOLLARS)}+ past target and 5 min move "
          f"{MIN_MOVE_5M:.2%}+ the same way, buy that side at "
          f"{PRICE_FLOOR * 100:.0f}c to {PRICE_CEILING * 100:.0f}c, hold to settlement.")
    print(f"After a loss, sit out the next {SIT_OUT_AFTER_LOSS} markets.")
    print(f"Logs: {DATA_DIR}")
    print_table(state)
    print("Ctrl+C to stop.\n")

    btc, btc_ts, last_status, errors = None, 0, 0, 0
    console = start_ticker()
    snap, last_fetch = None, 0
    while True:
        now = time.time()
        if now - last_fetch >= (POLL_SECONDS if errors < 5 else 30):
            last_fetch = now
            try:
                try:
                    btc, btc_ts = get_btc_price(), now
                    hist.add(now, btc)
                except Exception:
                    pass
                live_btc = btc if now - btc_ts < 30 else None
                move = hist.move(now) if live_btc else None

                m = current_market(get_open_markets(), now)
                if m is not None:
                    refresh_quotes(m, now)
                    state["pending"].setdefault(
                        m["ticker"], {"close_ts": parse_time(m["close_time"]), "target": target_of(m)})
                    log_tick(m, now, live_btc, move)
                    sig, why = signal(m, live_btc, move)
                    for name, cfg in TIMINGS.items():
                        if cfg.get("enabled", True):
                            try_enter(state, name, cfg, m, now, sig)
                    snap = {"m": m, "btc": live_btc, "move": move, "why": why}
                    if console is None and now - last_status >= STATUS_EVERY_SECONDS:
                        status_line(m, now, live_btc, move, why)
                        last_status = now

                FRESH.report(now)
                settle_pending(state, now)
                save_state(state)
                errors = 0
            except RuntimeError as e:
                errors += 1
                event(str(e), now)
            except Exception as e:                # keep running through blips
                errors += 1
                event(f"Error ({type(e).__name__}): {e}", now)
        if console:
            console.ticker(ticker_text(snap, state, time.time()))
        time.sleep(max(0.05, 1 - (time.time() % 1)))   # tick once a second


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Final standings:")
        try:
            print_table(load_state())
        except Exception:
            pass
