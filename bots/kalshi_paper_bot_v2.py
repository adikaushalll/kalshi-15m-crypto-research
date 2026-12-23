#!/usr/bin/env python3
"""
Kalshi BTC 15 min paper trading bot, version 2

What it does (all with fake money, no account, no real orders):
  * Runs several strategies side by side. Each one has its own $1,000.
  * AUTO is an extra portfolio that copies whichever strategy is doing best.
    Until some strategy has AUTO_MIN_TRADES finished trades, AUTO copies orig_80.
    If every strategy with enough trades is losing, AUTO sits out.
  * Logs every price it sees, so new ideas can be tested on the data later.

Run:   python3 kalshi_paper_bot_v2.py        (Windows: py kalshi_paper_bot_v2.py)
Stop:  Ctrl+C. Everything is saved, and the next run picks up where it left off.
Reset: delete the bot_data folder.

Files in bot_data/ (next to this script):
  trades.csv            every finished trade, with the strategy that made it
  results.csv           how every 15 min window settled (YES or NO)
  ticks_YYYY-MM-DD.csv  every price snapshot: odds, BTC price, target, time left
  state.json            balances and open positions

Add your own strategy: copy one of the entries in STRATEGIES, give it a new
name and change the numbers. Set "enabled": False to turn one off.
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
from datetime import datetime, timezone

# ============================== SETTINGS ==============================
SERIES = "KXBTC15M"            # Kalshi's BTC 15 min series
START_BALANCE = 1000.00        # fake money per strategy
DOLLARS_PER_TRADE = 10.00      # spent on each trade
SLIPPAGE = 0.01                # assume every fill is this much worse than the quoted price
FEE_RATE = 0.07                # Kalshi taker fee: round up(0.07 x C x P x (1 - P))
POLL_SECONDS = 2               # how often to pull prices
LIVE_TICKER = True             # one status line that updates every second
USE_ORDERBOOK = True           # read live prices from the order book (False = old market list)
FRESHNESS_EVERY_SECONDS = 300  # how often to print how fresh the prices are
STATUS_EVERY_SECONDS = 30      # used only if the live line is off
AUTO_MIN_TRADES = 30           # trades a strategy needs before AUTO trusts it
AUTO_PRIOR_DOLLARS = 100       # damping so a lucky streak doesn't win AUTO over
DEFAULT_BTC_VOL = 0.50         # yearly BTC volatility guess, used only until data comes in

# kind "rule":  after start_min, buy the side whose probability is above trigger
# kind "model": after start_min, buy the side the BTC vs target math says is
#               underpriced by at least edge (stops buying with min_left seconds to go)
# max_prob:     never buy a side whose probability is above this (the 91% cap)
# max_price:    never pay more than this
# stop:         sell early if your side's probability falls below this (None = hold)
STRATEGIES = {
    "orig_80": {"enabled": True, "kind": "rule", "start_min": 12, "trigger": 0.80,
                "max_prob": 0.91, "max_price": 0.99, "stop": None,
                "about": "Your rule: after minute 12, buy the side at 80% to 91%"},
    "cap_90": {"enabled": True, "kind": "rule", "start_min": 12, "trigger": 0.80,
               "max_prob": 0.91, "max_price": 0.90, "stop": None,
               "about": "Same, but never pay more than 90 cents"},
    "stop_55": {"enabled": True, "kind": "rule", "start_min": 12, "trigger": 0.80,
                "max_prob": 0.91, "max_price": 0.99, "stop": 0.55,
                "about": "Same as yours, but sell if it drops below 55%"},
    "late_85": {"enabled": True, "kind": "rule", "start_min": 13, "trigger": 0.85,
                "max_prob": 0.91, "max_price": 0.99, "stop": None,
                "about": "After minute 13, buy the side at 85% to 91%"},
    "fair_value": {"enabled": True, "kind": "model", "start_min": 10, "min_left": 60,
                   "edge": 0.05, "max_price": 0.91, "stop": None,
                   "about": "BTC vs target math, buy when 5+ points cheap"},
}

API_HOSTS = [
    "https://api.elections.kalshi.com/trade-api/v2",
    "https://external-api.kalshi.com/trade-api/v2",
]
BTC_PRICE_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
BTC_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60"
# ======================================================================

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "bot_data")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
TRADES_FILE = os.path.join(DATA_DIR, "trades.csv")
RESULTS_FILE = os.path.join(DATA_DIR, "results.csv")
SECONDS_PER_YEAR = 365 * 24 * 3600

TRADE_COLUMNS = ["strategy", "copied_from", "ticker", "target", "side", "entered",
                 "entry_prob", "entry_price", "contracts", "cost", "entry_fee",
                 "exited", "exit_reason", "exit_price", "exit_fee", "result",
                 "payout", "pnl", "strategy_balance"]
RESULT_COLUMNS = ["ticker", "close_time", "target", "result"]
TICK_COLUMNS = ["time", "ticker", "secs_left", "target", "btc_spot", "yes_bid",
                "yes_ask", "no_bid", "no_ask", "yes_bid_size", "yes_ask_size",
                "volume", "model_yes", "quote_source"]


# ----------------------------- data feeds -----------------------------

def fetch_json(url, timeout=10):
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "paper-bot/2.0"})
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
    """Best bid, best ask, probability (midpoint) and contracts offered for a side."""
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


# --------------------------- BTC volatility ---------------------------

class Volatility:
    """Estimates how much BTC moves per second, from 1 minute samples."""

    def __init__(self):
        self.samples = collections.deque()
        self.seed = None

    def seed_from_coinbase(self):
        try:
            candles = sorted(fetch_json(BTC_CANDLES_URL, timeout=8))[-120:]
            closes = [c[4] for c in candles]
            self.seed = self._rms(closes, 60)
        except Exception:
            self.seed = None

    @staticmethod
    def _rms(prices, gap_seconds):
        rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a > 0 and b > 0]
        if len(rets) < 10:
            return None
        return math.sqrt(sum(r * r for r in rets) / len(rets)) / math.sqrt(gap_seconds)

    def add(self, ts, price):
        if price is None:
            return
        if not self.samples or ts - self.samples[-1][0] >= 60:
            self.samples.append((ts, price))
        while self.samples and ts - self.samples[0][0] > 3600:
            self.samples.popleft()

    def per_second(self):
        if len(self.samples) >= 11:
            rets = [math.log(b / a) / math.sqrt(t2 - t1)
                    for (t1, a), (t2, b) in zip(self.samples, list(self.samples)[1:])]
            own = math.sqrt(sum(r * r for r in rets) / len(rets))
            if own > 0:
                return own
        return self.seed or DEFAULT_BTC_VOL / math.sqrt(SECONDS_PER_YEAR)


def fair_yes(btc, target, secs_left, sigma, above=True):
    """Rough chance YES wins, from BTC's distance to the target and time left.
    Kalshi settles on the average of the last 60 seconds, which removes about
    40 seconds' worth of movement, hence secs_left - 40."""
    if not btc or not target or not sigma or secs_left <= 0:
        return None
    d = math.log(btc / target) / (sigma * math.sqrt(max(secs_left - 40, 1)))
    p_above = 0.5 * (1 + math.erf(d / math.sqrt(2)))
    p = p_above if above else 1 - p_above
    return min(0.99, max(0.01, p))


# ------------------------------- state -------------------------------

def new_strat():
    return {"balance": START_BALANCE, "open": {}, "done": [],
            "stats": {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0,
                      "risked": 0.0, "fees": 0.0}}


def load_state():
    os.makedirs(DATA_DIR, exist_ok=True)
    state = {"strats": {}, "pending": {}}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    for name in list(STRATEGIES) + ["auto"]:
        state["strats"].setdefault(name, new_strat())
    return state


def save_state(state):
    for S in state["strats"].values():
        S["done"] = S["done"][-300:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ------------------------------ trading ------------------------------

def signal(cfg, m, now, model_yes):
    """Return (side, book) if this strategy wants to buy right now."""
    open_t, close_t = parse_time(m["open_time"]), parse_time(m["close_time"])
    if now < open_t + cfg["start_min"] * 60 or close_t - now <= cfg.get("min_left", 0):
        return None
    best = None
    for side in ("yes", "no"):
        b = book(m, side)
        if not b["ask"] or b["ask"] > cfg["max_price"]:
            continue
        if cfg["kind"] == "rule":
            score = b["prob"]
            ok = (score is not None and cfg["trigger"] < score <= cfg.get("max_prob", 1.0))
        else:
            if model_yes is None:
                continue
            p = model_yes if side == "yes" else 1 - model_yes
            score = p - b["ask"]
            ok = score >= cfg["edge"]
        if ok and (best is None or score > best[2]):
            best = (side, b, score)
    return (best[0], best[1]) if best else None


def enter(state, name, m, side, b, now, stop, copied_from=""):
    S = state["strats"][name]
    ticker, ask = m["ticker"], b["ask"]
    ask = min(0.99, round(ask + SLIPPAGE, 4))   # you rarely get the exact quoted price
    contracts = int(DOLLARS_PER_TRADE // ask)
    if b["avail"] is not None and b["avail"] > 0:
        contracts = min(contracts, int(b["avail"]))
    if contracts < 1:
        return False
    cost, fee = round(contracts * ask, 2), kalshi_fee(contracts, ask)
    if cost + fee > S["balance"]:
        event(f"{name:<10} out of fake money, skipped {ticker}", now)
        S["done"].append(ticker)
        return False
    S["balance"] = round(S["balance"] - cost - fee, 2)
    S["open"][ticker] = {
        "ticker": ticker, "side": side, "prob": round(b["prob"], 4), "price": ask,
        "contracts": contracts, "cost": cost, "fee": fee, "stop": stop,
        "close_ts": parse_time(m["close_time"]), "target": target_of(m),
        "entered": stamp(now), "copied_from": copied_from,
    }
    S["done"].append(ticker)
    left = parse_time(m["close_time"]) - now
    extra = f" (copying {copied_from})" if copied_from else ""
    event(f"{name:<10} BUY {side.upper()} {contracts} @ {ask:.2f}  prob {b['prob']:.0%}  "
          f"{mmss(left)} left{extra}", now)
    return True


def close_position(state, name, ticker, now, reason, exit_price, payout, exit_fee, result):
    S = state["strats"][name]
    pos = S["open"].pop(ticker)
    S["balance"] = round(S["balance"] + payout - exit_fee, 2)
    pnl = round(payout - exit_fee - pos["cost"] - pos["fee"], 2)
    s = S["stats"]
    s["trades"] += 1
    s["wins" if pnl > 0 else "losses"] += 1
    s["pnl"] = round(s["pnl"] + pnl, 2)
    s["risked"] = round(s["risked"] + pos["cost"] + pos["fee"], 2)
    s["fees"] = round(s["fees"] + pos["fee"] + exit_fee, 2)
    append_csv(TRADES_FILE, TRADE_COLUMNS, {
        "strategy": name, "copied_from": pos.get("copied_from", ""), "ticker": ticker,
        "target": pos["target"], "side": pos["side"].upper(), "entered": pos["entered"],
        "entry_prob": pos["prob"], "entry_price": pos["price"], "contracts": pos["contracts"],
        "cost": pos["cost"], "entry_fee": pos["fee"], "exited": stamp(now),
        "exit_reason": reason, "exit_price": exit_price, "exit_fee": exit_fee,
        "result": result, "payout": payout, "pnl": pnl, "strategy_balance": S["balance"],
    })
    tag = "WIN " if pnl > 0 else "LOSS"
    event(f"{name:<10} {tag} {pos['side'].upper()} {reason}  P&L {money(pnl)}", now)


def check_stops(state, m, now):
    ticker = m["ticker"]
    for name, S in state["strats"].items():
        pos = S["open"].get(ticker)
        if not pos or pos.get("stop") is None:
            continue
        b = book(m, pos["side"])
        if b["prob"] is not None and b["prob"] < pos["stop"] and b["bid"]:
            n = pos["contracts"]
            sell = max(0.01, round(b["bid"] - SLIPPAGE, 4))   # selling fills a bit worse too
            payout = round(sell * n, 2)
            close_position(state, name, ticker, now, f"stop at {b['prob']:.0%}",
                           sell, payout, kalshi_fee(n, sell), "")


def pick_leader(state):
    """Strategy AUTO should copy. None means sit out."""
    best, best_score, anyone_ready = None, 0.0, False
    for name, cfg in STRATEGIES.items():
        if not cfg.get("enabled", True):
            continue
        s = state["strats"][name]["stats"]
        if s["trades"] < AUTO_MIN_TRADES:
            continue
        anyone_ready = True
        score = s["pnl"] / (s["risked"] + AUTO_PRIOR_DOLLARS)
        if score > best_score:
            best, best_score = name, score
    if not anyone_ready:
        return "orig_80" if STRATEGIES.get("orig_80", {}).get("enabled", True) else None
    return best


def run_strategies(state, m, now, model_yes):
    ticker = m["ticker"]
    leader = pick_leader(state)
    for name, cfg in STRATEGIES.items():
        if not cfg.get("enabled", True):
            continue
        S = state["strats"][name]
        if ticker in S["open"] or ticker in S["done"]:
            continue
        sig = signal(cfg, m, now, model_yes)
        if not sig:
            continue
        side, b = sig
        if enter(state, name, m, side, b, now, cfg.get("stop")) and name == leader:
            A = state["strats"]["auto"]
            if ticker not in A["open"] and ticker not in A["done"]:
                enter(state, "auto", m, side, b, now, cfg.get("stop"), copied_from=name)


def settle_pending(state, now):
    """Record how each finished window settled and pay out open positions."""
    checked = 0
    for ticker, info in list(state["pending"].items()):
        if now < info["close_ts"] + 5 or checked >= 3:
            continue
        checked += 1
        result = (get_market(ticker).get("result") or "").lower()
        if result not in ("yes", "no"):
            if now > info["close_ts"] + 7200:
                del state["pending"][ticker]
                event(f"Gave up waiting for {ticker} to settle", now)
            continue
        append_csv(RESULTS_FILE, RESULT_COLUMNS, {
            "ticker": ticker, "close_time": stamp(info["close_ts"]),
            "target": info["target"], "result": result.upper()})
        del state["pending"][ticker]
        settled_any = False
        for name, S in state["strats"].items():
            pos = S["open"].get(ticker)
            if pos:
                payout = float(pos["contracts"]) if result == pos["side"] else 0.0
                close_position(state, name, ticker, now, "settled", 1.0 if payout else 0.0,
                               payout, 0.0, result.upper())
                settled_any = True
        if settled_any:
            print_leaderboard(state)


def log_tick(m, now, btc, target, model_yes):
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    append_csv(os.path.join(DATA_DIR, f"ticks_{day}_book.csv"), TICK_COLUMNS, {
        "time": stamp(now), "ticker": m["ticker"],
        "secs_left": int(parse_time(m["close_time"]) - now),
        "target": target, "btc_spot": btc,
        "yes_bid": read_price(m, "yes_bid"), "yes_ask": read_price(m, "yes_ask"),
        "no_bid": read_price(m, "no_bid"), "no_ask": read_price(m, "no_ask"),
        "yes_bid_size": read_num(m, "yes_bid_size"), "yes_ask_size": read_num(m, "yes_ask_size"),
        "volume": read_num(m, "volume"),
        "model_yes": round(model_yes, 4) if model_yes is not None else "",
        "quote_source": m.get("quote_source", ""),
    })


# ------------------------------- output -------------------------------

def print_leaderboard(state):
    leader = pick_leader(state)
    print(f"\n    {'strategy':<11}{'trades':>7}{'win %':>8}{'P&L':>11}{'ROI':>9}{'balance':>13}")
    for name in list(STRATEGIES) + ["auto"]:
        if name != "auto" and not STRATEGIES[name].get("enabled", True):
            continue
        S = state["strats"][name]
        s = S["stats"]
        wr = f"{s['wins'] / s['trades']:.0%}" if s["trades"] else "n/a"
        roi = f"{s['pnl'] / s['risked']:+.1%}" if s["risked"] else "n/a"
        print(f"    {name:<11}{s['trades']:>7}{wr:>8}{money(s['pnl']):>11}{roi:>9}"
              f"{money(S['balance']):>13}")
    if leader is None:
        print("    AUTO is sitting out: every strategy with enough trades is losing")
    else:
        warm = any(state["strats"][n]["stats"]["trades"] >= AUTO_MIN_TRADES for n in STRATEGIES)
        print(f"    AUTO is copying {leader}" +
              ("" if warm else f" until a strategy has {AUTO_MIN_TRADES} trades"))
    print()


def status_line(m, now, btc, target, model_yes):
    y, n = book(m, "yes")["prob"], book(m, "no")["prob"]
    odds = f"YES {y:.0%} / NO {n:.0%}" if y is not None and n is not None else "odds n/a"
    gap = ""
    if btc and target:
        gap = f"  BTC {money(btc)} ({btc - target:+,.0f} vs target)"
    model = f"  model YES {model_yes:.0%}" if model_yes is not None else ""
    left = parse_time(m["close_time"]) - now
    print(f"[{clock(now)}] {m['ticker']}  {mmss(left)} left  {odds}{gap}{model}")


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
    gap = (f"  BTC {snap['btc'] - snap['target']:+,.0f}"
           if snap["btc"] and snap["target"] else "")
    model = f"  model {snap['model']:.0%}" if snap["model"] is not None else ""
    holding = sum(1 for S in state["strats"].values() if m["ticker"] in S["open"])
    left = parse_time(m["close_time"]) - now
    return (f"[{clock(now)}] {mmss(left)} left  {odds}{gap}{model}"
            f"  |  {holding} holding")


# -------------------------------- main --------------------------------

def main():
    state = load_state()
    vol = Volatility()
    vol.seed_from_coinbase()

    print("Kalshi BTC 15 min PAPER bot v2 (fake money, no real orders)")
    for name, cfg in STRATEGIES.items():
        if cfg.get("enabled", True):
            print(f"  {name:<11}{cfg['about']}")
    print(f"  {'auto':<11}Copies the best strategy once it has {AUTO_MIN_TRADES} trades")
    print(f"Logs: {DATA_DIR}")
    print_leaderboard(state)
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
                except Exception:
                    pass
                live_btc = btc if now - btc_ts < 30 else None
                vol.add(now, live_btc)
                sigma = vol.per_second()

                for m in get_open_markets():
                    open_t, close_t = parse_time(m["open_time"]), parse_time(m["close_time"])
                    if not (open_t <= now < close_t):
                        continue
                    refresh_quotes(m, now)
                    target = target_of(m)
                    model_yes = fair_yes(live_btc, target, close_t - now, sigma, yes_means_above(m))
                    state["pending"].setdefault(m["ticker"], {"close_ts": close_t, "target": target})
                    log_tick(m, now, live_btc, target, model_yes)
                    check_stops(state, m, now)
                    run_strategies(state, m, now, model_yes)
                    snap = {"m": m, "btc": live_btc, "target": target, "model": model_yes}
                    if console is None and now - last_status >= STATUS_EVERY_SECONDS:
                        status_line(m, now, live_btc, target, model_yes)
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
            print_leaderboard(load_state())
        except Exception:
            pass
