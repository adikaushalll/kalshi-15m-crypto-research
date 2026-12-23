#!/usr/bin/env python3
"""
Speed test paper bot, version 2: can a bot catch the "model edge12" trade, and WHY does the gap close?

PAPER ONLY. No account, no API key, and it never places a real order.

    py speed_bot.py            watch all six coins live (leave it running 1 to 2 days)
    py speed_bot.py report     print the results so far (works while the bot is running)
(On a Mac or Linux server, use python3 instead of py.)

What it does
  It reads each coin's live price on Coinbase and its live Kalshi order book, twice a second
  for DOGE and HYPE and every 1.5 seconds for the others (Coinbase limits how often you can ask).
  The moment the price math says a side is worth 12+ points more than its ask (after minute 5,
  never above 80c), it makes a fake $10 trade at that ask. It also scores smaller gaps
  (8 to 12 points) as a separate "edge8" trade. Then for 60 seconds it records, every half second,
  the Kalshi ask, the Coinbase price (last trade and midpoint) and the model's chance.

New in version 2 (trading rules unchanged, only more logging)
  1. Why the gap closed: did Kalshi's price move, did the coin move back, or did time run out?
     Profit is reported separately for each cause.
  2. Fresh move: how much the coin moved in the 10, 30 and 60 seconds before the signal.
  3. Fills: contracts for sale at the ask and the next 2 cents, and whether the price was still
     there half a second and one second later (and whether those survivors made money).
  4. Midpoint check: the same math using Coinbase's bid/ask midpoint instead of the last trade,
     to see if trade-price bounce creates fake signals.

Files (in the speed_data folder next to this script)
  signals2.csv  every signal (version 2)        signals.csv  signals from version 1, still read
  paths.csv     the half-second path after each signal
  results.csv   how each window settled
"""

import collections
import csv
import http.client
import json
import math
import os
import re
import shutil
import statistics
import sys
import threading
import time
import urllib.parse
from datetime import datetime

# ============================== SETTINGS ==============================
WATCH = ["doge", "hype", "btc", "eth", "sol", "xrp"]
FAST_COINS = ["doge", "hype"]  # read twice a second; the rest every SLOW_EVERY seconds
EDGE = 0.12                    # the edge12 trade: the math says a side is worth this much more
SMALL_EDGE = 0.08              # the edge8 trade: smaller gaps, logged and scored separately
START_MIN = 5                  # not before minute 5 of the window
MIN_LEFT = 60                  # stop with this many seconds to go
MAX_PRICE = 0.80               # never pay more than this
DOLLARS_PER_TRADE = 10.00
SLIPPAGE = 0.01                # every paper buy is 1c worse than the ask
FEE_RATE = 0.07                # Kalshi taker fee
DELAYS = [0, 1, 2, 5, 10, 30, 60]  # seconds late to score each signal at
PATH_EVERY = 0.5               # seconds between path samples after a signal
PATH_SECONDS = 60              # how long to follow each signal
FAST_EVERY = 0.5               # seconds between reads for FAST_COINS (Kalshi and Coinbase)
SLOW_EVERY = 1.5               # seconds between reads for the other coins
SIGNAL_GAP = 20                # log at most one signal per coin and side every this many seconds
SUMMARY_EVERY = 1800           # print the results table this often (seconds)
DEFAULT_VOL = 0.50             # yearly volatility guess until Coinbase history loads
LIVE_TICKER = True

COINS = {
    "btc":  ("KXBTC15M",  "BTC-USD"),
    "eth":  ("KXETH15M",  "ETH-USD"),
    "sol":  ("KXSOL15M",  "SOL-USD"),
    "doge": ("KXDOGE15M", "DOGE-USD"),
    "xrp":  ("KXXRP15M",  "XRP-USD"),
    "hype": ("KXHYPE15M", "HYPE-USD"),
}
KALSHI_URLS = [os.environ.get("SPEED_KALSHI_URL") or "https://api.elections.kalshi.com/trade-api/v2",
               "https://external-api.kalshi.com/trade-api/v2"]
COINBASE_URL = os.environ.get("SPEED_COINBASE_URL") or "https://api.exchange.coinbase.com"
# ======================================================================

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("SPEED_DATA_DIR") or os.path.join(HERE, "speed_data")
OLD_SIGNALS_FILE = os.path.join(DATA_DIR, "signals.csv")
SIGNALS_FILE = os.path.join(DATA_DIR, "signals2.csv")
PATHS_FILE = os.path.join(DATA_DIR, "paths.csv")
RESULTS_FILE = os.path.join(DATA_DIR, "results.csv")
SECONDS_PER_YEAR = 365 * 24 * 3600
LATE = [d for d in DELAYS if d > 0]
SIGNAL_COLUMNS = (["id", "time", "coin", "ticker", "close_ts", "edge12_trade", "edge8_trade", "side",
                   "above", "secs_left", "spot", "spot_mid", "target", "sigma", "model_prob",
                   "model_prob_mid", "edge", "edge_mid", "ask", "ask_size", "depth_1c", "depth_2c",
                   "bid", "need", "book_age", "spot_age", "move_10s", "move_30s", "move_60s", "z_30s"]
                  + [f"{k}_{d}s" for d in LATE for k in ("ask", "size", "edge")])
PATH_COLUMNS = ["id", "t", "ask", "size", "bid", "spot", "spot_mid", "left", "sigma", "book_age"]
RESULT_COLUMNS = ["ticker", "coin", "result", "settled_at"]

LOCK = threading.Lock()
STOP = threading.Event()


# ----------------------------- connections -----------------------------

class RateLimited(Exception):
    pass


class Http:
    """Keeps one connection open, so each read skips the slow connection setup."""

    def __init__(self, base):
        u = urllib.parse.urlsplit(base)
        self.https = u.scheme == "https"
        self.host, self.port, self.prefix = u.hostname, u.port, u.path.rstrip("/")
        self.conn = None
        self.ms = []

    def close(self):
        try:
            if self.conn:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def get(self, path, params=None, timeout=5):
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        for attempt in (1, 2):
            try:
                if self.conn is None:
                    cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
                    self.conn = cls(self.host, self.port, timeout=timeout)
                t = time.time()
                self.conn.request("GET", self.prefix + path + query,
                                  headers={"Accept": "application/json",
                                           "User-Agent": "speed-paper-bot/2.0"})
                r = self.conn.getresponse()
                body = r.read()
                self.ms = (self.ms + [(time.time() - t) * 1000])[-200:]
                if r.status == 429:
                    raise RateLimited()
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                return json.loads(body.decode())
            except RateLimited:
                raise
            except Exception as e:
                self.close()
                if "CERTIFICATE_VERIFY_FAILED" in str(e):
                    print("SSL certificate error. On a Mac, run 'Install Certificates.command' "
                          "in your Python folder, then try again.")
                    STOP.set()
                    raise
                if attempt == 2:
                    raise


class Kalshi:
    def __init__(self):
        self.clients = [Http(u) for u in KALSHI_URLS]
        self.i = 0

    def get(self, path, params=None):
        try:
            return self.clients[self.i].get(path, params)
        except RateLimited:
            raise
        except Exception:
            self.i = (self.i + 1) % len(self.clients)
            raise

    @property
    def ms(self):
        return self.clients[self.i].ms


# ------------------------------- helpers -------------------------------

def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def clock(ts=None):
    return datetime.fromtimestamp(ts or time.time()).strftime("%H:%M:%S")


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


def bid_levels(levels):
    """[(price, size)] bids, best first."""
    out = []
    for level in levels or []:
        try:
            price, size = float(level[0]), float(level[1])
        except (TypeError, ValueError, IndexError):
            continue
        if price >= 1:                     # older format: cents
            price /= 100
        if size > 0 and 0 < price < 1:
            out.append((price, size))
    return sorted(out, reverse=True)


def ask_side(opposite_bids):
    """Asks for one side from the other side's bids. A NO bid at X is a YES offer at 1 - X.
    Returns (best ask, contracts at best, within 1c, within 2c)."""
    if not opposite_bids:
        return None, 0, 0, 0
    asks = [(round(1 - p, 4), s) for p, s in opposite_bids]
    best = asks[0][0]
    depth = [sum(s for p, s in asks if p <= best + k / 100 + 1e-9) for k in (0, 1, 2)]
    return best, depth[0], depth[1], depth[2]


def fair_yes(spot, target, secs_left, sigma, above=True):
    """Chance YES wins from the price's distance to the target. Kalshi settles on a
    60 second average, which removes about 40 seconds of movement: secs_left - 40."""
    if not spot or not target or not sigma or secs_left is None:
        return None
    d = math.log(spot / target) / (sigma * math.sqrt(max(secs_left - 40, 1)))
    p = 0.5 * (1 + math.erf(d / math.sqrt(2)))
    return min(0.99, max(0.01, p if above else 1 - p))


def side_prob(spot, target, left, sigma, above, side):
    p = fair_yes(spot, target, left, sigma, above)
    if p is None:
        return None
    return p if side == "yes" else 1 - p


def kalshi_fee(contracts, price):
    return math.ceil(round(FEE_RATE * contracts * price * (1 - price) * 100, 6)) / 100


def paper_pnl(ask, won):
    """Profit and money at risk of a $10 market buy at this ask, held to settlement."""
    if ask is None:
        return None, None
    price = min(0.99, round(ask + SLIPPAGE, 4))
    n = int(DOLLARS_PER_TRADE // price)
    if n < 1:
        return None, None
    fee = kalshi_fee(n, price)
    return (n if won else 0) - n * price - fee, n * price + fee


def contracts_needed(ask):
    price = min(0.99, round(ask + SLIPPAGE, 4))
    return int(DOLLARS_PER_TRADE // price)


def side_quote(book, side):
    """(ask, size at ask, within 1c, within 2c, bid) for one side."""
    return (book.get(side + "_ask"), book.get(side + "_ask_size"), book.get(side + "_depth1"),
            book.get(side + "_depth2"), book.get(side + "_bid"))


def append_csv(path, columns, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in columns})


def append_rows(path, columns, rows):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        if new:
            w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in columns})


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def all_signals():
    return read_csv(OLD_SIGNALS_FILE) + read_csv(SIGNALS_FILE)


# ------------------------------ live feeds ------------------------------

class Coin:
    def __init__(self, name):
        self.name = name
        self.series, self.product = COINS[name]
        self.every = FAST_EVERY if name in FAST_COINS else SLOW_EVERY
        self.market = None
        self.book = None
        self.spot = None                   # (last trade, time read, midpoint)
        self.spot_hist = collections.deque(maxlen=400)
        self.sigma = DEFAULT_VOL / math.sqrt(SECONDS_PER_YEAR)
        self.sigma_live = False
        self.book_gaps = []
        self.errors = 0
        self.kalshi = Kalshi()
        self.coinbase = Http(COINBASE_URL)


def pick_market(coin, now):
    data = coin.kalshi.get("/markets", {"series_ticker": coin.series, "status": "open",
                                        "limit": 100})
    best = None
    for m in data.get("markets") or []:
        try:
            o, c = parse_time(m["open_time"]), parse_time(m["close_time"])
        except (KeyError, ValueError):
            continue
        if o <= now < c and (best is None or c < best["close_ts"]):
            best = {"ticker": m["ticker"], "open_ts": o, "close_ts": c, "target": target_of(m),
                    "above": m.get("strike_type") not in ("less", "less_or_equal")}
    return best


def book_loop(coin):
    every, next_market = coin.every, 0.0
    while not STOP.is_set():
        start = time.time()
        try:
            m = coin.market
            if m is None or start >= m["close_ts"] or (m["target"] is None and start >= next_market):
                m = pick_market(coin, start)
                with LOCK:
                    coin.market, coin.book = m, None
                next_market = start + 5
            if m:
                data = coin.kalshi.get("/markets/" + urllib.parse.quote(m["ticker"]) + "/orderbook")
                ob = data.get("orderbook_fp") or data.get("orderbook") or {}
                yes = bid_levels(ob.get("yes_dollars") or ob.get("yes"))
                no = bid_levels(ob.get("no_dollars") or ob.get("no"))
                now = time.time()
                ya, ys, y1, y2 = ask_side(no)
                na, ns, n1, n2 = ask_side(yes)
                book = {"ticker": m["ticker"], "t": now,
                        "yes_ask": ya, "yes_ask_size": ys, "yes_depth1": y1, "yes_depth2": y2,
                        "yes_bid": yes[0][0] if yes else None,
                        "no_ask": na, "no_ask_size": ns, "no_depth1": n1, "no_depth2": n2,
                        "no_bid": no[0][0] if no else None}
                with LOCK:
                    old = coin.book
                    key = (book["yes_ask"], book["no_ask"])
                    if old and old["ticker"] == book["ticker"] and (old["yes_ask"], old["no_ask"]) == key:
                        book["changed"] = old["changed"]
                    else:
                        if old and old["ticker"] == book["ticker"]:
                            coin.book_gaps = (coin.book_gaps + [now - old["changed"]])[-300:]
                        book["changed"] = now
                    coin.book = book
            every = max(coin.every, every * 0.98)
            coin.errors = 0
        except RateLimited:
            every = min(3.0, every * 1.5)
        except Exception:
            coin.errors += 1
            time.sleep(min(10, coin.errors))
        STOP.wait(max(0.0, every - (time.time() - start)))


def spot_loop(coin):
    next_vol = 0.0
    while not STOP.is_set():
        start = time.time()
        try:
            tk = coin.coinbase.get(f"/products/{coin.product}/ticker")
            px = float(tk["price"])
            try:
                mid = (float(tk["bid"]) + float(tk["ask"])) / 2
            except (KeyError, TypeError, ValueError):
                mid = px
            now = time.time()
            with LOCK:
                coin.spot = (px, now, mid)
                coin.spot_hist.append((now, px, mid))
            if start >= next_vol:
                rows = coin.coinbase.get(f"/products/{coin.product}/candles", {"granularity": 60})
                closes = [r[4] for r in sorted(rows, key=lambda r: r[0])][-61:]
                rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a and b]
                if len(rets) >= 20:
                    with LOCK:
                        coin.sigma = math.sqrt(sum(r * r for r in rets) / len(rets)) / math.sqrt(60)
                        coin.sigma_live = True
                next_vol = start + 60
        except RateLimited:
            time.sleep(2)
        except Exception:
            time.sleep(2)
        STOP.wait(max(0.0, coin.every - (time.time() - start)))


def settle_loop(pending):
    """Ask Kalshi how each closed window settled."""
    http = Kalshi()
    done = {r["ticker"] for r in read_csv(RESULTS_FILE)}
    while not STOP.is_set():
        now = time.time()
        with LOCK:
            todo = {t: c for t, (c, close) in pending.items() if now > close + 5 and t not in done}
        for ticker, coin in todo.items():
            try:
                m = http.get("/markets/" + urllib.parse.quote(ticker)).get("market", {})
            except Exception:
                continue
            result = (m.get("result") or "").lower()
            if result in ("yes", "no"):
                append_csv(RESULTS_FILE, RESULT_COLUMNS, {"ticker": ticker, "coin": coin,
                                                          "result": result, "settled_at": clock()})
                done.add(ticker)
                with LOCK:
                    pending.pop(ticker, None)
                announce_settled(ticker, coin, result)
        STOP.wait(15)


# ------------------------------ signals ------------------------------

def model_now(coin, now):
    """Everything needed to judge the current window, or None if data is missing or stale."""
    m, book, spot = coin.market, coin.book, coin.spot
    if not (m and book and spot and m["target"]) or book["ticker"] != m["ticker"]:
        return None
    if now - book["t"] > 3 or now - spot[1] > 3:
        return None
    left = m["close_ts"] - now
    p_yes = fair_yes(spot[0], m["target"], left, coin.sigma, m["above"])
    if p_yes is None:
        return None
    return m, book, spot, left, p_yes


def spot_before(coin, now, secs):
    """Last-trade price about secs seconds ago."""
    best = None
    for t, px, _ in coin.spot_hist:
        if t <= now - secs:
            best = px
        else:
            break
    return best


def find_signal(coin, now):
    got = model_now(coin, now)
    if not got:
        return None
    m, book, spot, left, p_yes = got
    if now - m["open_ts"] < START_MIN * 60 or left <= MIN_LEFT:
        return None
    best = None
    for side in ("yes", "no"):
        ask, size, d1, d2, bid = side_quote(book, side)
        if not ask or not 0 < ask <= MAX_PRICE:
            continue
        prob = p_yes if side == "yes" else 1 - p_yes
        if prob - ask >= SMALL_EDGE and (best is None or prob - ask > best["edge"]):
            best = {"side": side, "ask": ask, "ask_size": size, "depth_1c": d1, "depth_2c": d2,
                    "bid": bid, "model_prob": round(prob, 4), "edge": round(prob - ask, 4)}
    if not best:
        return None
    side = best["side"]
    p_mid = side_prob(spot[2], m["target"], left, coin.sigma, m["above"], side)
    toward = 1 if (side == "yes") == m["above"] else -1      # +1: coin going up helps this side
    sig_min = coin.sigma * math.sqrt(60)
    moves = {}
    for secs in (10, 30, 60):
        before = spot_before(coin, now, secs)
        moves[secs] = (toward * math.log(spot[0] / before)) if before else None
    best.update({
        "id": f"{m['ticker']}|{side}|{int(now * 10)}", "coin": coin.name, "ticker": m["ticker"],
        "close_ts": int(m["close_ts"]), "t0": now, "time": clock(now), "secs_left": round(left, 1),
        "above": int(m["above"]), "spot": spot[0], "spot_mid": spot[2], "target": m["target"],
        "sigma": coin.sigma, "model_prob_mid": round(p_mid, 4) if p_mid is not None else "",
        "edge_mid": round(p_mid - best["ask"], 4) if p_mid is not None else "",
        "need": contracts_needed(best["ask"]),
        "book_age": round(now - book["t"], 2), "spot_age": round(now - spot[1], 2),
        "move_10s": round(moves[10] * 100, 4) if moves[10] is not None else "",
        "move_30s": round(moves[30] * 100, 4) if moves[30] is not None else "",
        "move_60s": round(moves[60] * 100, 4) if moves[60] is not None else "",
        "z_30s": round(moves[30] / (sig_min * math.sqrt(0.5)), 3) if moves[30] is not None else "",
    })
    return best


def follow_up(coin, sig, d, now):
    """What the same side costs d seconds after the signal."""
    got = model_now(coin, now)
    if not got or got[0]["ticker"] != sig["ticker"]:
        return
    _, book, _, _, p_yes = got
    ask, size, _, _, _ = side_quote(book, sig["side"])
    if ask:
        prob = p_yes if sig["side"] == "yes" else 1 - p_yes
        sig[f"ask_{d}s"], sig[f"size_{d}s"], sig[f"edge_{d}s"] = ask, size, round(prob - ask, 4)


def path_sample(coin, sig, now):
    m, book, spot = coin.market, coin.book, coin.spot
    if not (m and book and spot) or book["ticker"] != sig["ticker"]:
        return
    ask, size, _, _, bid = side_quote(book, sig["side"])
    sig["path"].append({"id": sig["id"], "t": round(now - sig["t0"], 2), "ask": ask, "size": size,
                        "bid": bid, "spot": spot[0], "spot_mid": spot[2],
                        "left": round(m["close_ts"] - now, 2), "sigma": coin.sigma,
                        "book_age": round(now - book["t"], 2)})


def describe_signal(s):
    kinds = [k for k in ("edge12", "edge8") if s[k + "_trade"]]
    return (f"[{s['time']}] {s['coin'].upper()} signal: {s['side'].upper()} at {s['ask'] * 100:.0f}c, "
            f"math says {s['model_prob'] * 100:.0f}% (+{s['edge'] * 100:.0f} pts), "
            f"{s['ask_size']:.0f} for sale, prices {s['book_age']:.1f}s old, "
            f"{int(s['secs_left']) // 60}:{int(s['secs_left']) % 60:02d} left  ["
            + (", ".join(kinds) + " paper trade" if kinds else "timing only") + "]")


def describe_later(s):
    parts = []
    for d in LATE:
        a = s.get(f"ask_{d}s")
        parts.append(f"{d}s {a * 100:.0f}c" if a else f"{d}s ?")
    return f"   {s['coin'].upper()} {s['side'].upper()} later: " + ", ".join(parts)


def announce_settled(ticker, coin, result):
    rows = all_signals()
    for kind in ("edge12", "edge8"):
        for r in rows:
            if r["ticker"] != ticker or r.get(kind + "_trade") != "1":
                continue
            won = r["side"] == result
            bits = []
            for d in DELAYS:
                a = num(r["ask"] if d == 0 else r.get(f"ask_{d}s"))
                pnl = paper_pnl(a, won)[0] if a else None
                bits.append(f"{d}s {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}" if pnl is not None
                            else f"{d}s ?")
            print(f"[{clock()}] {coin.upper()} {kind} settled {result.upper()}, "
                  f"you {'won' if won else 'lost'}: " + ", ".join(bits))


# ------------------------------- report -------------------------------

def num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def money(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def roi_line(rows, results):
    """n, win %, avg price, P&L, ROI %, 2 SE for buying each signal right away."""
    pnls, risks, wins, prices = [], [], 0, []
    for s in rows:
        a = num(s["ask"])
        won = s["side"] == results[s["ticker"]]
        pnl, risk = paper_pnl(a, won)
        if pnl is None:
            continue
        pnls.append(pnl)
        risks.append(risk)
        wins += won
        prices.append(min(0.99, a + SLIPPAGE))
    if not pnls:
        return None
    rois = [p / r for p, r in zip(pnls, risks)]
    se = statistics.stdev(rois) / math.sqrt(len(rois)) if len(rois) > 1 else 0
    return (len(pnls), 100 * wins / len(pnls), statistics.mean(prices), sum(pnls),
            100 * sum(pnls) / sum(risks), 200 * se)


def fmt_roi(label, r, width=34):
    if not r:
        return f"   {label:<{width}}  no settled signals yet"
    n, win, price, pnl, roi, se = r
    return (f"   {label:<{width}} {n:5d}   {win:3.0f}%    {price:.2f}   {money(pnl):>11}"
            f"   {roi:+6.1f}% ± {se:.0f}%")


def roi_header(width=34):
    return f"   {'':<{width}} trades   win   price           P&L      ROI per trade"


def timing_rows(sigs, lines):
    lines.append("   seconds late   price no worse   edge still there   avg move   contracts for sale")
    for d in DELAYS:
        same = still = n = 0
        moves, sizes = [], []
        for s in sigs:
            a0 = num(s["ask"])
            a = a0 if d == 0 else num(s.get(f"ask_{d}s"))
            e0 = num(s["edge"]) or 0
            e = num(s["edge"] if d == 0 else s.get(f"edge_{d}s"))
            z = num(s["ask_size"] if d == 0 else s.get(f"size_{d}s"))
            if a is None or a0 is None:
                continue
            n += 1
            same += a <= a0 + 1e-9
            floor = EDGE if e0 >= EDGE - 1e-9 else SMALL_EDGE
            still += (e or 0) >= floor - 1e-9
            moves.append((a - a0) * 100)
            if z is not None:
                sizes.append(z)
        if n:
            lines.append(f"   {d:>4}s          {100 * same / n:5.0f}%            {100 * still / n:5.0f}%"
                         f"       {statistics.mean(moves):+5.1f}c      median "
                         f"{statistics.median(sizes) if sizes else 0:.0f}   ({n} signals)")


def profit_rows(trades, results, lines):
    lines.append("   seconds late   trades   win   avg price          P&L        ROI   +/- (2 SE)")
    for d in DELAYS:
        pnls, risks, wins, prices = [], [], 0, []
        for s in trades:
            a = num(s["ask"] if d == 0 else s.get(f"ask_{d}s"))
            if a is None:
                continue
            won = s["side"] == results[s["ticker"]]
            pnl, risk = paper_pnl(a, won)
            if pnl is None:
                continue
            pnls.append(pnl)
            risks.append(risk)
            wins += won
            prices.append(min(0.99, a + SLIPPAGE))
        if pnls:
            rois = [p / r for p, r in zip(pnls, risks)]
            se = statistics.stdev(rois) / math.sqrt(len(rois)) if len(rois) > 1 else 0
            lines.append(f"   {d:>4}s          {len(pnls):5d}   {100 * wins / len(pnls):3.0f}%     "
                         f"{statistics.mean(prices):.2f}     {money(sum(pnls)):>10}"
                         f"   {100 * sum(pnls) / sum(risks):+6.1f}%   {200 * se:.1f}%")


def at_time(path, h):
    """The last path sample at or before h seconds."""
    best = None
    for p in path:
        if p["t"] <= h + 0.25:
            best = p
        else:
            break
    return best


REPORT_HORIZONS = (0.5, 1, 2, 5, 10, 30, 60)


def load_paths(want):
    """Read paths.csv one signal at a time and keep only the samples the report uses
    (the last one at or before each horizon), so memory stays small however big the file gets."""
    out = {}
    if not os.path.exists(PATHS_FILE):
        return out

    def keep(pid, rows):
        rows.sort(key=lambda r: r["t"])
        picked = []
        for h in REPORT_HORIZONS:
            p = at_time(rows, h)
            if p is not None and (not picked or picked[-1] is not p):
                picked.append(p)
        if picked:
            out[pid] = picked

    with open(PATHS_FILE, newline="") as f:
        cur, rows = None, []
        for p in csv.DictReader(f):
            pid = p["id"]
            if pid != cur:
                if cur in want and rows:
                    keep(cur, rows)
                cur, rows = pid, []
            if pid not in want:
                continue
            row = {"t": num(p["t"]), "ask": num(p["ask"]), "size": num(p["size"]),
                   "spot": num(p["spot"]), "left": num(p["left"]), "sigma": num(p["sigma"])}
            if row["t"] is not None and row["spot"] and row["left"] is not None and row["sigma"]:
                rows.append(row)
        if cur in want and rows:
            keep(cur, rows)
    return out


def why_closed(s, path, h):
    """Split the change in the gap over h seconds into Kalshi, coin, time and volatility parts.
    Positive part = it closed the gap. Returns (category, parts) or None."""
    p = at_time(path, h)
    if not p or p["ask"] is None:
        return None
    side, above, target = s["side"], s["above"] == "1", num(s["target"])
    spot0, left0, sig0, ask0 = num(s["spot"]), num(s["secs_left"]), num(s["sigma"]), num(s["ask"])
    if None in (spot0, left0, sig0, ask0, target):
        return None
    p0 = side_prob(spot0, target, left0, sig0, above, side)
    p_spot = side_prob(p["spot"], target, left0, sig0, above, side)
    p_time = side_prob(p["spot"], target, p["left"], sig0, above, side)
    p_h = side_prob(p["spot"], target, p["left"], p["sigma"], above, side)
    parts = {"Kalshi moved toward the math": p["ask"] - ask0,
             "coin moved back": p0 - p_spot,
             "time ran down": p_spot - p_time,
             "volatility estimate changed": p_time - p_h}
    floor = EDGE if num(s["edge"]) >= EDGE - 1e-9 else SMALL_EDGE
    if p_h - p["ask"] >= floor - 1e-9:
        return "still open", parts
    return max(parts, key=parts.get), parts


def report_text(full=True):
    sigs = all_signals()
    results = {r["ticker"]: r["result"] for r in read_csv(RESULTS_FILE)}
    if not sigs:
        return "No signals yet. Leave the bot running; most hours bring a few."
    coins = [c for c in COINS if any(s["coin"] == c for s in sigs)]
    big = [s for s in sigs if (num(s["edge"]) or 0) >= EDGE - 1e-9]
    small = [s for s in sigs if (num(s["edge"]) or 0) < EDGE - 1e-9]
    trades = {k: [s for s in sigs if s.get(k + "_trade") == "1"] for k in ("edge12", "edge8")}
    settled = {k: [s for s in v if s["ticker"] in results] for k, v in trades.items()}
    L = [f"SPEED TEST RESULTS   {datetime.now():%Y-%m-%d %H:%M}   coins: "
         + ", ".join(c.upper() for c in coins),
         f"{len(sigs)} signals logged ({len(big)} at 12+ points, {len(small)} at 8 to 12). "
         f"Paper trades: edge12 {len(trades['edge12'])} ({len(settled['edge12'])} settled), "
         f"edge8 {len(trades['edge8'])} ({len(settled['edge8'])} settled)", ""]
    L.append("1. HOW LONG THE CHEAP PRICE LASTS")
    for label, group in (("Gaps of 12+ points", big), ("Gaps of 8 to 12 points", small)):
        if group:
            L.append(f"  {label}:")
            timing_rows(group, L)
    L.append("")
    L.append("2. PAPER PROFIT IF YOU BUY THIS MANY SECONDS LATE "
             "(settled trades, $10 each, 1c slippage, fees)")
    for kind, label in (("edge12", "edge12 (the main test: first 12+ point gap in each window)"),
                        ("edge8", "edge8 (looser: first 8+ point gap in each window)")):
        if settled[kind]:
            L.append(f"  {label}:")
            profit_rows(settled[kind], results, L)
    L.append("")
    L.append("3. BY COIN (buy right away)")
    L.append("   coin    edge12 trades        P&L      edge8 trades        P&L")
    for c in coins:
        cells = []
        for kind in ("edge12", "edge8"):
            cs = [s for s in settled[kind] if s["coin"] == c]
            tot = sum(paper_pnl(num(s["ask"]), s["side"] == results[s["ticker"]])[0] or 0 for s in cs)
            cells.append(f"{len(cs):13d}   {money(tot):>10}")
        L.append(f"   {c.upper():<5}" + "    ".join(cells))

    # ---------------- version 2 sections ----------------
    if not full:
        L.append("")
        L.append("(Sections 4 to 8: run  python3 speed_bot.py report)")
        return "\n".join(L)
    v2 = read_csv(SIGNALS_FILE)
    want = {s["id"] for s in v2 if (num(s["edge"]) or 0) >= EDGE - 1e-9}
    paths = load_paths(want)
    big2 = [s for s in v2 if s["id"] in want and s["id"] in paths]
    big2_set = [s for s in big2 if s["ticker"] in results]
    L.append("")
    L.append("=" * 92)
    L.append("VERSION 2 CHECKS (12+ point signals with a recorded path; every signal counts, not just")
    L.append("the first per window, so signals in the same window are related; buy right away at the ask)")
    L.append(f"{len(big2)} signals with paths, {len(big2_set)} settled")
    if not big2:
        L.append("Nothing yet. These fill in as version 2 runs.")
        return "\n".join(L)

    L.append("")
    L.append("4. WHY THE GAP CLOSED")
    L.append("   Each gap's change is split into: Kalshi's price moving toward the math, the coin moving back,")
    L.append("   time running down, and the volatility estimate changing. The biggest part names the cause.")
    for h in (10, 30, 60):
        cats = collections.defaultdict(list)
        sums = collections.defaultdict(float)
        n = 0
        for s in big2:
            got = why_closed(s, paths[s["id"]], h)
            if not got:
                continue
            cat, parts = got
            cats[cat].append(s)
            n += 1
            for k, v in parts.items():
                sums[k] += v
        if not n:
            continue
        L.append(f"  After {h} seconds ({n} signals):")
        L.append(roi_header() + "   share")
        for cat in ("still open", "Kalshi moved toward the math", "coin moved back", "time ran down",
                    "volatility estimate changed"):
            group = cats.get(cat, [])
            r = roi_line([s for s in group if s["ticker"] in results], results)
            line = fmt_roi(cat, r)
            L.append(f"{line}   {100 * len(group) / n:4.0f}% of signals")
        L.append("   average change, in points of gap closed: "
                 + ", ".join(f"{k.split()[0]} {100 * v / n:+.1f}" for k, v in sums.items()))
    L.append("   Latency edge: profit should come from 'Kalshi moved toward the math'.")
    L.append("   Momentum in disguise: profit comes from 'still open' (the coin kept going), losses from 'coin moved back'.")

    L.append("")
    L.append("5. DID KALSHI'S PRICE MOVE TOWARD THE MATH? (average change in the ask, cents)")
    L.append("   seconds later      all signals      winners      losers")
    for h in (2, 5, 10, 30, 60):
        rows = {"all": [], "win": [], "lose": []}
        for s in big2:
            p = at_time(paths[s["id"]], h)
            a0 = num(s["ask"])
            if not p or p["ask"] is None or a0 is None:
                continue
            ch = (p["ask"] - a0) * 100
            rows["all"].append(ch)
            if s["ticker"] in results:
                rows["win" if s["side"] == results[s["ticker"]] else "lose"].append(ch)
        cells = [f"{statistics.mean(v):+6.2f}c ({len(v)})" if v else "      ?     " for v in rows.values()]
        L.append(f"   {h:>4}s          " + "   ".join(cells))
    L.append("   If Kalshi lags, the ask should rise after signals (most of all on winners).")

    L.append("")
    L.append("6. FRESH MOVE: how far the coin moved toward our side in the 30 seconds before the signal")
    L.append("   (in typical 30 second moves; 1.0 means a normal-sized move)")
    L.append(roi_header())
    buckets = (("moved against us or flat (under 0.5)", lambda z: z < 0.5),
               ("normal move (0.5 to 1.5)", lambda z: 0.5 <= z < 1.5),
               ("big fresh move (1.5 or more)", lambda z: z >= 1.5))
    for label, test in buckets:
        group = [s for s in big2_set if num(s.get("z_30s")) is not None and test(num(s["z_30s"]))]
        L.append(fmt_roi(label, roi_line(group, results)))
    L.append("   Lag predicts big fresh moves do best. If flat or against-us signals do as well, the gap")
    L.append("   is not coming from Kalshi lagging a move.")

    L.append("")
    L.append("7. LAST TRADE VERSUS MIDPOINT (does Coinbase trade-price bounce create fake signals?)")
    L.append(roi_header())
    agree = [s for s in big2_set if (num(s.get("edge_mid")) or -1) >= EDGE - 1e-9]
    only = [s for s in big2_set if (num(s.get("edge_mid")) or -1) < EDGE - 1e-9]
    L.append(fmt_roi("midpoint also shows 12+ points", roi_line(agree, results)))
    L.append(fmt_roi("only the last trade shows 12+", roi_line(only, results)))
    L.append("   If the 'only the last trade' group loses, switch the bot to the midpoint.")

    L.append("")
    L.append("8. FILLS: was the price really there for a $10 order?")
    need = [num(s["need"]) for s in big2 if num(s.get("need"))]
    d0 = [num(s["ask_size"]) for s in big2 if num(s.get("ask_size")) is not None]
    d1 = [num(s["depth_1c"]) for s in big2 if num(s.get("depth_1c")) is not None]
    d2 = [num(s["depth_2c"]) for s in big2 if num(s.get("depth_2c")) is not None]
    enough = sum(1 for s in big2 if (num(s.get("ask_size")) or 0) >= (num(s.get("need")) or 1e9))
    if need and d0:
        L.append(f"   contracts a $10 order needs: median {statistics.median(need):.0f}.  For sale at the ask: "
                 f"median {statistics.median(d0):.0f}; within 1c: {statistics.median(d1):.0f}; "
                 f"within 2c: {statistics.median(d2):.0f}")
        L.append(f"   signals with enough at the ask for the whole order: {100 * enough / len(big2):.0f}%")

    def survived(s, h):
        p = at_time(paths[s["id"]], h)
        a0 = num(s["ask"])
        if not p or p["ask"] is None or a0 is None or p["t"] < h - 0.3:
            return None
        if p["ask"] < a0 - 1e-9:
            return True
        return p["ask"] <= a0 + 1e-9 and (p["size"] or 0) >= (num(s["need"]) or 0)

    L.append("   Price still there (same or cheaper, with enough contracts) after:")
    L.append(roi_header())
    for h in (0.5, 1, 2):
        yes = [s for s in big2_set if survived(s, h) is True]
        no = [s for s in big2_set if survived(s, h) is False]
        L.append(fmt_roi(f"{h}s: still there", roi_line(yes, results)))
        L.append(fmt_roi(f"{h}s: gone", roi_line(no, results)))
    L.append("   Adverse selection: if the 'gone' signals made the money, a real bot would mostly get")
    L.append("   filled on the worse ones.")
    L.append("   Price still there after 1s, by gap size:")
    for label, lo, hi in (("12 to 15 points", 0.12, 0.15), ("15 to 20 points", 0.15, 0.20),
                          ("20+ points", 0.20, 9)):
        group = [s for s in big2 if lo - 1e-9 <= (num(s["edge"]) or 0) < hi]
        ok = [survived(s, 1) for s in group]
        ok = [x for x in ok if x is not None]
        if ok:
            L.append(f"   {label:<16} {100 * sum(ok) / len(ok):4.0f}% still there  ({len(ok)} signals)")
    L.append("   If the biggest gaps vanish fastest, faster bots are taking them.")
    L.append("")
    n = len(settled["edge12"])
    if n < 100:
        L.append(f"Early data: {n} settled edge12 trades. Treat every number above as a rough hint until 400+.")
    return "\n".join(L)


# ------------------------------ live line ------------------------------

class LiveConsole:
    """One status line at the bottom that redraws; normal prints wipe it first."""

    def __init__(self, stream):
        self.stream, self.shown = stream, False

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


def status_text(coins, now, n_signals):
    left_txt, parts = "", []
    for c in coins:
        got = model_now(c, now)
        if not got:
            parts.append(f"{c.name.upper()} ...")
            continue
        m, book, spot, left, p_yes = got
        left_txt = left_txt or f"{int(left) // 60}:{int(left) % 60:02d} left"
        ya, na = book.get("yes_ask"), book.get("no_ask")
        edge = max(((p_yes - ya) if ya else -1), (((1 - p_yes) - na) if na else -1))
        parts.append(f"{c.name.upper()} {edge * 100:+.0f}")
    return (f"{clock(now)}  {left_txt}  best gap (pts): " + "  ".join(parts)
            + f"  | signals {n_signals}")


def speed_line(coins):
    out = [f"[{clock()}] Speed check (median):"]
    for c in coins:
        k = statistics.median(c.kalshi.ms) if c.kalshi.ms else None
        b = statistics.median(c.coinbase.ms) if c.coinbase.ms else None
        g = statistics.median(c.book_gaps) if c.book_gaps else None
        out.append(f"   {c.name.upper():<5} Kalshi read {f'{k:.0f}ms' if k else '?'}, "
                   f"Coinbase read {f'{b:.0f}ms' if b else '?'}, order book changes every "
                   f"{f'{g:.1f}s' if g else '? (no changes yet)'}, checked every {c.every}s"
                   + ("" if c.sigma_live else ", volatility still loading"))
    return "\n".join(out)


# -------------------------------- main --------------------------------

def save_signal(sig):
    append_csv(SIGNALS_FILE, SIGNAL_COLUMNS, sig)
    append_rows(PATHS_FILE, PATH_COLUMNS, sig["path"])


def main():
    if len(sys.argv) > 1 and sys.argv[1].lower() == "report":
        print(report_text())
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    coins = [Coin(n) for n in WATCH]
    print("Speed test paper bot, version 2.1 (fake money only, never places real orders)")
    print(f"Watching {', '.join(c.name.upper() for c in coins)}. Main trade (edge12): the math says a "
          f"side is worth {EDGE * 100:.0f}+ points more than its ask, after minute {START_MIN}, "
          f"max {MAX_PRICE * 100:.0f}c. Gaps of {SMALL_EDGE * 100:.0f} to {EDGE * 100:.0f} points are "
          f"scored separately (edge8).")
    print(f"Each signal is followed for {PATH_SECONDS}s (price path every {PATH_EVERY}s) and rechecked "
          f"{', '.join(f'{d}s' for d in LATE)} later. Ctrl+C to stop.\n")

    old = all_signals()
    pending = {s["ticker"]: (s["coin"], int(s["close_ts"])) for s in old}
    for t in {r["ticker"] for r in read_csv(RESULTS_FILE)}:
        pending.pop(t, None)
    traded = {k: {s["ticker"] for s in old if s.get(k + "_trade") == "1"} for k in ("edge12", "edge8")}
    n_signals = len(old)

    for c in coins:
        threading.Thread(target=book_loop, args=(c,), daemon=True).start()
        threading.Thread(target=spot_loop, args=(c,), daemon=True).start()
    threading.Thread(target=settle_loop, args=(pending,), daemon=True).start()

    console = None
    if LIVE_TICKER and sys.stdout.isatty():
        if os.name == "nt":
            os.system("")
        console = LiveConsole(sys.stdout)
        sys.stdout = console

    live = []
    last_logged = {}
    next_speed, next_summary, next_draw = time.time() + 120, time.time() + SUMMARY_EVERY, 0.0
    by_name = {c.name: c for c in coins}
    try:
        while not STOP.is_set():
            now = time.time()
            with LOCK:
                for c in coins:
                    sig = find_signal(c, now)
                    if not sig:
                        continue
                    t = sig["ticker"]
                    sig["edge8_trade"] = int(t not in traded["edge8"])
                    sig["edge12_trade"] = int(sig["edge"] >= EDGE - 1e-9 and t not in traded["edge12"])
                    key = (c.name, sig["side"])
                    prev = last_logged.get(key)
                    if (prev and prev[0] == t and now - prev[1] < SIGNAL_GAP
                            and not (sig["edge8_trade"] or sig["edge12_trade"])):
                        continue
                    last_logged[key] = (t, now)
                    for k in ("edge12", "edge8"):
                        if sig[k + "_trade"]:
                            traded[k].add(t)
                    sig["todo"] = list(LATE)
                    sig["path"] = []
                    # price paths only for 12+ point signals (the only ones sections 4 to 8 use)
                    sig["next_path"] = now if sig["edge"] >= EDGE - 1e-9 else now + PATH_SECONDS + 1
                    live.append(sig)
                    n_signals += 1
                    pending[t] = (c.name, sig["close_ts"])
                    print(describe_signal(sig))
                for sig in live:
                    coin = by_name[sig["coin"]]
                    while sig["todo"] and now >= sig["t0"] + sig["todo"][0]:
                        follow_up(coin, sig, sig["todo"].pop(0), now)
                    while sig["next_path"] <= min(now, sig["t0"] + PATH_SECONDS + 1e-6):
                        path_sample(coin, sig, now)
                        sig["next_path"] += PATH_EVERY
            for sig in [s for s in live if not s["todo"] and s["next_path"] > s["t0"] + PATH_SECONDS]:
                save_signal(sig)
                print(describe_later(sig))
                live.remove(sig)
            if now >= next_speed:
                print(speed_line(coins))
                next_speed = now + 600
            if now >= next_summary:
                print("\n" + report_text(full=False) + "\n")
                next_summary = now + SUMMARY_EVERY
            if console and now >= next_draw:
                with LOCK:
                    console.ticker(status_text(coins, now, n_signals))
                next_draw = now + 1
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()
        for sig in live:
            save_signal(sig)
        if console:
            sys.stdout = console.stream
        print("\n\nStopped.\n")
        print(report_text())


if __name__ == "__main__":
    main()
