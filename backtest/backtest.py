#!/usr/bin/env python3
"""
Backtester for the Kalshi 15 min crypto paper bots: one command, one report

    py backtest.py              BTC: update 14 days of history, test everything, write the report
    py backtest.py 30           same with 30 days
    py backtest.py eth          another coin: btc, eth, sol, doge, xrp, hype
    py backtest.py 30 all       every coin, plus a side by side summary of all of them
    py backtest.py report eth   test again on history you already downloaded (no download)
    py backtest.py bots         test on the tick logs your bots saved (BTC)
(On a Mac or Linux server, use python3 instead of py.)

Files it writes next to this script (BTC has no suffix, other coins get _eth, _sol...):
    backtest_report.txt     everything below, ready to send to Claude
    backtest_trades.csv     every simulated trade with what the market looked like at entry
    backtest_summary.txt    only with "all": every coin side by side

What the report covers:
  1. Every strategy the bots run today (91% caps, 1 cent slippage), AUTO, and the old orig_80
  2. Where Kalshi's prices were wrong, by price range and minute of the window
  3. Each strategy broken down by entry price, entry minute, time of day and side
  4. A sweep of hundreds of settings: picked on the first 70% of days, checked on the last 30%
  5. Limit orders: what happens if you post a bid and wait instead of paying the ask
     (two fill rules, likely and strict: the truth is in between)

How to read it:
  ROI/trade   average profit per trade as a % of what it risked, with a +/- range.
              Whole range above 0 = probably real. Range crosses 0 = could be luck.
  Sharpe      daily Sharpe ratio (x sqrt(365)). Above 1 decent, above 2 very good.
  max DD      biggest drop from a high point, in dollars.

Uses only Python's standard library. Read only: it never places orders.
"""

import bisect
import csv
import glob
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

# ============================== SETTINGS ==============================
DEFAULT_DAYS = 14
DOLLARS_PER_TRADE = 10.00
BANKROLL = 1000.00             # used for the daily Sharpe ratio
FEE_RATE = 0.07                # Kalshi taker fee: round up(0.07 x C x P x (1 - P))
MAKER_FEE_RATE = 0.0175        # Kalshi maker fee where it applies (set 0 if a market has none)
SLIPPAGE = 0.01                # same as the bots: every taker fill 1 cent worse than quoted
TRAIN_FRACTION = 0.70          # sweep: share of the data used to pick settings
MIN_TRADES_TO_RANK = 20        # sweep: ignore settings with fewer trades than this
AUTO_MIN_TRADES = 30           # same as bot 2
AUTO_PRIOR_DOLLARS = 100       # same as bot 2
DEFAULT_VOL = 0.50             # yearly volatility guess when there isn't enough price data
BTC_REF_PRICE = 60000          # bot 3's dollar gaps are for BTC; other coins use the same %

# coin: (Kalshi 15 min series, Coinbase price feed)
COINS = {
    "btc":  ("KXBTC15M",  "BTC-USD"),
    "eth":  ("KXETH15M",  "ETH-USD"),
    "sol":  ("KXSOL15M",  "SOL-USD"),
    "doge": ("KXDOGE15M", "DOGE-USD"),
    "xrp":  ("KXXRP15M",  "XRP-USD"),
    "hype": ("KXHYPE15M", "HYPE-USD"),
}

# The strategies the bots run right now. "auto" marks the ones bot 2's AUTO can copy.
#   kind       rule (probability range), model (price vs target math), momentum (bot 3)
#   start_min / end_min   minutes into the window when buying is allowed
#   min_left   stop buying with this many seconds left
STRATEGIES = {
    "edge12 (speed bot)": {"kind": "model", "start_min": 5, "min_left": 60, "edge": 0.12,
                           "max_price": 0.80},
    "edge8 (speed bot)":  {"kind": "model", "start_min": 5, "min_left": 60, "edge": 0.08,
                           "max_price": 0.80},
    "orig_80 (bots 1+2)": {"kind": "rule", "start_min": 12, "trigger": 0.80, "max_prob": 0.91,
                           "auto": True},
    "cap_90":     {"kind": "rule", "start_min": 12, "trigger": 0.80, "max_prob": 0.91,
                   "max_price": 0.90, "auto": True},
    "stop_55":    {"kind": "rule", "start_min": 12, "trigger": 0.80, "max_prob": 0.91,
                   "stop": 0.55, "auto": True},
    "late_85":    {"kind": "rule", "start_min": 13, "trigger": 0.85, "max_prob": 0.91,
                   "auto": True},
    "fair_value": {"kind": "model", "start_min": 10, "min_left": 60, "edge": 0.05,
                   "max_price": 0.91, "auto": True},
    "bot3 main":  {"kind": "momentum", "start_min": 5, "end_min": 13, "gap": 22, "move": 0.0002,
                   "floor": 0.32, "ceiling": 0.80, "sit_out": 3},
    "bot3 early": {"kind": "momentum", "start_min": 2, "end_min": 7, "gap": 22, "move": 0.0002,
                   "floor": 0.32, "ceiling": 0.80, "sit_out": 3},
    "bot3 late":  {"kind": "momentum", "start_min": 10, "end_min": 13, "gap": 22, "move": 0.0002,
                   "floor": 0.32, "ceiling": 0.80, "sit_out": 3},
    "OLD orig_80 no cap": {"kind": "rule", "start_min": 12, "trigger": 0.80},
}
AUTO_WARMUP = "orig_80 (bots 1+2)"

# Limit order strategies: post a bid (no slippage, maker fee) and wait to be filled.
#   sides      "favorite" (the side above 50%) or "both" (bid on YES and NO, like a market maker)
#   lo / hi    only bid on a favorite priced in this range
#   start_min / end_min   when the bid may be posted (the first moment the rule fits)
#   offset     0 = join the best bid, 0.01 = bid 1 cent higher (never crossing the ask)
#   cancel_after   minutes before an unfilled bid is cancelled (None = leave it until the end)
MAKER_STRATEGIES = {
    "LIMIT fav 60-80% min 1-9":  {"sides": "favorite", "lo": 0.60, "hi": 0.80, "start_min": 1,
                                  "end_min": 10, "offset": 0, "cancel_after": 3},
    "LIMIT fav 80-96% min 1-9":  {"sides": "favorite", "lo": 0.80, "hi": 0.96, "start_min": 1,
                                  "end_min": 10, "offset": 0, "cancel_after": 3},
    "LIMIT fav 90-96% min 1-9":  {"sides": "favorite", "lo": 0.90, "hi": 0.96, "start_min": 1,
                                  "end_min": 10, "offset": 0, "cancel_after": 3},
    "LIMIT orig_80 min 12":      {"sides": "favorite", "lo": 0.80, "hi": 0.91, "start_min": 12,
                                  "end_min": 13, "offset": 0, "cancel_after": None},
    "LIMIT fav 90-95% min 12-13": {"sides": "favorite", "lo": 0.90, "hi": 0.95, "start_min": 12,
                                   "end_min": 14, "offset": 0, "cancel_after": None},
    "LIMIT both sides min 2":    {"sides": "both", "start_min": 2, "end_min": 3, "offset": 0,
                                  "cancel_after": 5},
}

API_HOSTS = [
    "https://api.elections.kalshi.com/trade-api/v2",
    "https://external-api.kalshi.com/trade-api/v2",
]
# ======================================================================

HERE = os.path.dirname(os.path.abspath(__file__))
BOT_DIRS = [os.path.join(HERE, "bot_data"), os.path.join(HERE, "bot3_data")]
WINDOW = 900
SECONDS_PER_YEAR = 365 * 24 * 3600
TRADE_KEYS = ["strategy", "copied_from", "ticker", "close_ts", "entered", "entry_minute", "secs_left",
              "side", "quoted_ask", "price", "prob", "contracts", "target", "spot", "spot_gap",
              "move_5m_pct", "result", "exit", "pnl", "risk", "fees"]

COIN = SERIES = SPOT_URL = HIST_DIR = REPORT_FILE = TRADES_FILE = None


def set_coin(coin):
    global COIN, SERIES, SPOT_URL, HIST_DIR, REPORT_FILE, TRADES_FILE
    COIN = coin
    SERIES, product = COINS[coin]
    SPOT_URL = f"https://api.exchange.coinbase.com/products/{product}/candles?granularity=60"
    suffix = "" if coin == "btc" else f"_{coin}"
    HIST_DIR = os.path.join(HERE, "history" + suffix)
    REPORT_FILE = os.path.join(HERE, f"backtest_report{suffix}.txt")
    TRADES_FILE = os.path.join(HERE, f"backtest_trades{suffix}.csv")


set_coin("btc")


# ============================== download ==============================

def fetch_json(url, timeout=15):
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "paper-backtest/3.0"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:        # rate limited: wait and retry
                time.sleep(2 * (attempt + 1))
                continue
            raise


def get_json(path, params=None):
    query = ("?" + urllib.parse.urlencode(params)) if params else ""
    last = None
    for host in API_HOSTS:
        try:
            return fetch_json(host + path + query)
        except urllib.error.HTTPError as e:
            last = e
            if 400 <= e.code < 500 and e.code != 429:
                raise                                 # a bad request won't work on the other host
        except urllib.error.URLError as e:
            last = e
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise SystemExit("SSL certificate error. On a Mac, run 'Install Certificates.command' "
                                 "in your Python folder, then try again.")
    raise RuntimeError(f"Could not reach Kalshi: {last}")


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def market_target(m):
    for k in ("floor_strike", "cap_strike"):
        v = m.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def page_markets(path, params, since, max_pages):
    out, cursor = [], None
    for _ in range(max_pages):
        p = dict(params)
        if cursor:
            p["cursor"] = cursor
        data = get_json(path, p)
        batch = data.get("markets") or []
        out.extend(m for m in batch if str(m.get("ticker", "")).startswith(SERIES))
        cursor = data.get("cursor")
        if not batch or not cursor:
            break
        closes = [parse_time(m["close_time"]) for m in batch if m.get("close_time")]
        if closes and min(closes) < since:
            break
        time.sleep(0.1)
    return out


def download(days):
    now = time.time()
    since = now - days * 86400
    print(f"[{COIN.upper()}] Listing settled {SERIES} markets from the last {days} days...")

    found = {}
    try:
        for m in page_markets("/markets", {"series_ticker": SERIES, "status": "settled",
                                           "min_settled_ts": int(since), "limit": 1000}, since, 200):
            found[m["ticker"]] = m
    except Exception as e:
        print(f"  Recent markets list failed: {e}")
    try:
        for m in page_markets("/historical/markets", {"series_ticker": SERIES, "limit": 1000}, since, 60):
            found.setdefault(m["ticker"], m)
    except Exception as e:
        print(f"  (Older markets list not available: {e})")

    markets = []
    for m in found.values():
        try:
            o, c = parse_time(m["open_time"]), parse_time(m["close_time"])
        except (KeyError, ValueError):
            continue
        result = (m.get("result") or "").lower()
        target = market_target(m)
        if c < since or c > now or result not in ("yes", "no") or target is None:
            continue
        markets.append({"ticker": m["ticker"], "open_ts": int(o), "close_ts": int(c),
                        "target": target, "result": result,
                        "above": int(m.get("strike_type") not in ("less", "less_or_equal"))})
    markets.sort(key=lambda m: m["close_ts"])
    if not markets:
        raise RuntimeError(f"No settled {SERIES} markets found. Kalshi may not run this coin, "
                           "or your internet connection dropped.")
    print(f"  {len(markets)} markets, {iso(markets[0]['open_ts'])} to {iso(markets[-1]['close_ts'])}")
    os.makedirs(HIST_DIR, exist_ok=True)
    write_csv(os.path.join(HIST_DIR, "markets.csv"), markets)

    # Kalshi 1 minute candles with the in-minute high and low, only for new markets
    cpath = os.path.join(HIST_DIR, "candles_v2.csv")
    have = set()
    if os.path.exists(cpath):
        with open(cpath) as f:
            have = {r["ticker"] for r in csv.DictReader(f)}
    todo = [m for m in markets if m["ticker"] not in have]
    if todo:
        print(f"Downloading 1 minute prices for {len(todo)} markets "
              f"(about {max(1, round(len(todo) * 0.15 / 60))} min)...")
    else:
        print("Market prices already up to date.")
    new_file = not os.path.exists(cpath)
    with open(cpath, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CANDLE_KEYS)
        if new_file:
            w.writeheader()
        empty = 0
        for i, m in enumerate(todo, 1):
            rows = candles_for(m)
            empty += not rows
            for r in rows:
                w.writerow(r)
            if i % 50 == 0 or i == len(todo):
                f.flush()
                print(f"  {i}/{len(todo)}")
            time.sleep(0.07)
    if todo and empty:
        print(f"  {empty} markets had no price data and will be skipped")

    # Coinbase 1 minute prices for the coin, only the missing stretch
    bpath = os.path.join(HIST_DIR, "spot.csv")
    old = os.path.join(HIST_DIR, "btc.csv")
    spot = {}
    for p in (bpath, old):
        if os.path.exists(p):
            with open(p) as f:
                spot.update({int(r["ts"]): float(r["price"]) for r in csv.DictReader(f)})
    start = int(markets[0]["open_ts"]) - 3 * 3600
    end = int(markets[-1]["close_ts"]) + 60
    ranges = [(start, end)]
    if spot:
        first, last = min(spot), max(spot)
        ranges = [(max(start, last - 3600), end)]
        if start < first - 60:
            ranges.append((start, first))
    print(f"Downloading Coinbase {COINS[COIN][1]} prices...")
    failed = 0
    for a, b in ranges:
        t = a
        while t < b:
            t2 = min(b, t + 300 * 60)
            try:
                for c in fetch_json(f"{SPOT_URL}&start={iso(t)}&end={iso(t2)}"):
                    spot[int(c[0]) + 60] = float(c[4])   # close of the minute ending at c[0]+60
            except Exception as e:
                failed += 1
                if failed <= 3:
                    print(f"  price chunk {iso(t)} failed: {e}")
            t = t2
            time.sleep(0.15)
    if spot:
        write_csv(bpath, [{"ts": k, "price": v} for k, v in sorted(spot.items())])
    else:
        print(f"  No Coinbase prices for {COIN.upper()}: fair_value and bot 3 can't be tested on it.")
    print(f"History saved in {HIST_DIR}")


CANDLE_KEYS = ["ticker", "ts", "yes_bid", "yes_ask", "yes_bid_low", "yes_bid_high",
               "yes_ask_low", "yes_ask_high", "volume"]


def candle_value(c, key, field):
    d = c.get(key) or {}
    v = d.get(field + "_dollars")
    if v not in (None, ""):
        return float(v)
    v = d.get(field)
    if v not in (None, ""):
        x = float(v)
        # Kalshi's newer feed gives whole cents (47), but its /historical feed gives
        # dollars (0.47) in the same field. Only divide when it really is cents.
        if x > 1 or isinstance(v, int) or (isinstance(v, str) and "." not in v):
            return x / 100
        return x
    return None


def candles_for(m):
    params = {"start_ts": m["open_ts"], "end_ts": m["close_ts"], "period_interval": 1}
    for path in (f"/series/{SERIES}/markets/{m['ticker']}/candlesticks",
                 f"/historical/markets/{m['ticker']}/candlesticks"):
        try:
            data = get_json(path, params)
        except Exception:
            continue
        rows = []
        for c in data.get("candlesticks") or []:
            yb, ya = candle_value(c, "yes_bid", "close"), candle_value(c, "yes_ask", "close")
            if yb is None and ya is None:
                continue
            rows.append({"ticker": m["ticker"], "ts": int(c["end_period_ts"]), "yes_bid": yb,
                         "yes_ask": ya,
                         "yes_bid_low": candle_value(c, "yes_bid", "low"),
                         "yes_bid_high": candle_value(c, "yes_bid", "high"),
                         "yes_ask_low": candle_value(c, "yes_ask", "low"),
                         "yes_ask_high": candle_value(c, "yes_ask", "high"),
                         "volume": c.get("volume_fp", c.get("volume", ""))})
        if rows:
            return rows
    return []


def write_csv(path, rows, keys=None):
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys or list(rows[0].keys()), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


# ============================== loading ==============================

def num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def load_history():
    mpath = os.path.join(HIST_DIR, "markets.csv")
    cpath = os.path.join(HIST_DIR, "candles_v2.csv")
    if not os.path.exists(cpath):
        cpath = os.path.join(HIST_DIR, "candles.csv")      # older download without high/low
    spath = os.path.join(HIST_DIR, "spot.csv")
    if not os.path.exists(spath):
        spath = os.path.join(HIST_DIR, "btc.csv")
    if not (os.path.exists(mpath) and os.path.exists(cpath)):
        raise RuntimeError(f"No {COIN.upper()} history yet. Run:  py backtest.py {COIN}")
    markets = {}
    with open(mpath) as f:
        for r in csv.DictReader(f):
            markets[r["ticker"]] = {"ticker": r["ticker"], "open_ts": int(r["open_ts"]),
                                    "close_ts": int(r["close_ts"]), "target": float(r["target"]),
                                    "result": r["result"], "above": r.get("above", "1") == "1",
                                    "snaps": []}
    has_range = False
    with open(cpath) as f:
        for r in csv.DictReader(f):
            m = markets.get(r["ticker"])
            if not m:
                continue
            ext = None
            if r.get("yes_bid_low") not in (None, ""):
                ext = (num(r["yes_bid_low"]), num(r["yes_bid_high"]),
                       num(r["yes_ask_low"]), num(r["yes_ask_high"]))
                has_range = True
            m["snaps"].append((int(r["ts"]), num(r["yes_bid"]), num(r["yes_ask"]), ext))
    fixed = repair_scale(markets)
    if fixed:
        print(f"  Fixed {fixed} {COIN.upper()} markets saved 100x too small (old download bug)")
    spot = []
    if os.path.exists(spath):
        with open(spath) as f:
            spot = sorted((int(r["ts"]), float(r["price"])) for r in csv.DictReader(f))
    source = f"Kalshi {COIN.upper()} history (1 minute prices"
    source += ", with in-minute high/low)" if has_range else ", closes only: limit order fills are rough)"
    return finish(markets), spot, source


def repair_scale(markets):
    """Older downloads saved Kalshi's /historical prices divided by 100 (47c became 0.47c).
    A real 15 min window always trades well above 1c at some point (it opens near 50c),
    so a window whose prices never go above 1c was saved 100x too small: scale it back."""
    fixed = 0
    for m in markets.values():
        vals = []
        for _, bid, ask, ext in m["snaps"]:
            vals += [v for v in (bid, ask) + tuple(ext or ()) if v is not None]
        if vals and max(vals) <= 0.0101:
            m["snaps"] = [(ts, None if b is None else b * 100, None if a is None else a * 100,
                           None if e is None else tuple(None if x is None else x * 100 for x in e))
                          for ts, b, a, e in m["snaps"]]
            fixed += 1
    return fixed


def local_ts(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()


def load_bot_logs():
    markets, results, spot = {}, {}, {}
    for d in BOT_DIRS:
        rpath = os.path.join(d, "results.csv")
        if os.path.exists(rpath):
            with open(rpath) as f:
                for r in csv.DictReader(f):
                    results[r["ticker"]] = r["result"].lower()
        for path in sorted(glob.glob(os.path.join(d, "ticks_*.csv"))):
            with open(path) as f:
                for r in csv.DictReader(f):
                    try:
                        ts = local_ts(r["time"])
                        close = round((ts + int(r["secs_left"])) / 60) * 60
                    except (KeyError, ValueError):
                        continue
                    m = markets.setdefault(r["ticker"], {
                        "ticker": r["ticker"], "open_ts": close - WINDOW, "close_ts": close,
                        "target": num(r.get("target")), "above": True, "snaps": {}})
                    m["snaps"][ts] = (ts, num(r.get("yes_bid")), num(r.get("yes_ask")), None)
                    p = num(r.get("btc_spot"))
                    if p:
                        spot[ts] = p
    out = {}
    for t, m in markets.items():
        if results.get(t) in ("yes", "no") and m["target"]:
            m["result"] = results[t]
            m["snaps"] = list(m["snaps"].values())
            out[t] = m
    if not out:
        raise RuntimeError("No finished windows in the bot logs yet. Put backtest.py in the same "
                           "folder as the bots' data folders and let them run for a while.")
    return finish(out), sorted(spot.items()), "your bots' own BTC logs (2 second prices)"


def finish(markets):
    out = []
    for m in markets.values():
        m["snaps"] = sorted((s for s in m["snaps"] if m["open_ts"] < s[0] < m["close_ts"]),
                            key=lambda s: s[0])
        if m["snaps"]:
            out.append(m)
    return sorted(out, key=lambda m: m["close_ts"])


# ============================== engine ==============================

class Spot:
    """The coin's own price on Coinbase."""

    def __init__(self, series):
        self.ts = [t for t, _ in series]
        self.px = [p for _, p in series]
        self.vol_cache = {}

    def at(self, t, max_age=120):
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0 or t - self.ts[i] > max_age:
            return None
        return self.px[i]

    def move(self, t):
        now, old = self.at(t), self.at(t - 300, max_age=90)
        return (now - old) / old if now and old else None

    def sigma(self, t):
        """Price movement per second, from 1 minute changes over the previous hour."""
        key = int(t // 60)
        if key not in self.vol_cache:
            prices = [self.at(t - 60 * k) for k in range(60, -1, -1)]
            rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a and b]
            if len(rets) >= 20:
                v = math.sqrt(sum(r * r for r in rets) / len(rets)) / math.sqrt(60)
            else:
                v = DEFAULT_VOL / math.sqrt(SECONDS_PER_YEAR)
            self.vol_cache[key] = v
        return self.vol_cache[key]


def side_quote(yb, ya, side):
    if side == "yes":
        bid, ask = yb, ya
    else:
        bid = 1 - ya if ya is not None else None
        ask = 1 - yb if yb is not None else None
    bid = bid if bid is not None and 0 < bid < 1 else None
    ask = ask if ask is not None and 0 < ask < 1 else None
    prob = (bid + ask) / 2 if (bid and ask) else (ask or bid)
    return bid, ask, prob


def fair_yes(price, target, secs_left, sigma, above):
    if not price or not target or not sigma or secs_left <= 0:
        return None
    d = math.log(price / target) / (sigma * math.sqrt(max(secs_left - 40, 1)))
    p = 0.5 * (1 + math.erf(d / math.sqrt(2)))
    return min(0.99, max(0.01, p if above else 1 - p))


def kalshi_fee(contracts, price, rate=None):
    rate = FEE_RATE if rate is None else rate
    return math.ceil(round(rate * contracts * price * (1 - price) * 100, 6)) / 100


def fill_price(ask):
    return min(0.99, round(ask + SLIPPAGE, 4))


def decide(cfg, m, ts, yb, ya, spot):
    """Which side to buy right now, or None. Returns (side, ask)."""
    kind = cfg["kind"]
    if kind == "rule":
        best = None
        for side in ("yes", "no"):
            _, ask, prob = side_quote(yb, ya, side)
            if (ask and prob and cfg["trigger"] < prob <= cfg.get("max_prob", 1.0)
                    and ask <= cfg.get("max_price", 0.99) and (best is None or prob > best[2])):
                best = (side, ask, prob)
        return best[:2] if best else None

    price = spot.at(ts)
    if price is None:
        return None
    if kind == "model":
        p_yes = fair_yes(price, m["target"], m["close_ts"] - ts, spot.sigma(ts), m["above"])
        best = None
        for side in ("yes", "no"):
            _, ask, _ = side_quote(yb, ya, side)
            if not ask or ask > cfg.get("max_price", 0.99) or p_yes is None:
                continue
            edge = (p_yes if side == "yes" else 1 - p_yes) - ask
            if edge >= cfg["edge"] and (best is None or edge > best[2]):
                best = (side, ask, edge)
        return best[:2] if best else None

    if kind == "momentum":
        move = spot.move(ts)
        if move is None:
            return None
        need = cfg["gap"] if COIN == "btc" else cfg["gap"] / BTC_REF_PRICE * m["target"]
        gap = price - m["target"]
        if gap >= need and move >= cfg["move"]:
            up = True
        elif gap <= -need and move <= -cfg["move"]:
            up = False
        else:
            return None
        side = "yes" if up == m["above"] else "no"
        _, ask, _ = side_quote(yb, ya, side)
        if ask and cfg["floor"] <= ask <= cfg["ceiling"]:
            return side, ask
    return None


def trade_row(**kw):
    row = {k: "" for k in TRADE_KEYS}
    row.update(kw)
    return row


def simulate(cfg, markets, spot, name=""):
    trades, sit_until = [], 0
    start, end = cfg.get("start_min", 0) * 60, cfg.get("end_min", 15) * 60
    for m in markets:
        if m["close_ts"] <= sit_until:
            continue
        entry = None
        for i, (ts, yb, ya, _) in enumerate(m["snaps"]):
            into, left = ts - m["open_ts"], m["close_ts"] - ts
            if into < start or into >= end or left <= cfg.get("min_left", 0):
                continue
            pick = decide(cfg, m, ts, yb, ya, spot)
            if pick:
                entry = (i, ts, yb, ya) + pick
                break
        if not entry:
            continue
        i, ts, yb, ya, side, ask = entry
        price = fill_price(ask)
        contracts = int(DOLLARS_PER_TRADE // price)
        if contracts < 1:
            continue
        cost, fee = contracts * price, kalshi_fee(contracts, price)
        won = m["result"] == side
        payout, exit_fee, how = (float(contracts) if won else 0.0), 0.0, "settled"
        if cfg.get("stop"):
            for ts2, yb2, ya2, _ in m["snaps"][i + 1:]:
                bid, _, prob = side_quote(yb2, ya2, side)
                if prob is not None and prob < cfg["stop"] and bid:
                    sell = max(0.01, round(bid - SLIPPAGE, 4))
                    payout, exit_fee, how = contracts * sell, kalshi_fee(contracts, sell), "stop"
                    break
        pnl = payout - exit_fee - cost - fee
        now_px = spot.at(ts)
        mv = spot.move(ts)
        trades.append(trade_row(
            strategy=name, ticker=m["ticker"], close_ts=m["close_ts"],
            entered=datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            entry_minute=round((ts - m["open_ts"]) / 60, 2), secs_left=int(m["close_ts"] - ts),
            side=side.upper(), quoted_ask=ask, price=price,
            prob=round(side_quote(yb, ya, side)[2] or 0, 4), contracts=contracts,
            target=m["target"], spot=now_px if now_px else "",
            spot_gap=round(now_px - m["target"], 6) if now_px else "",
            move_5m_pct=round(mv * 100, 4) if mv is not None else "",
            result=m["result"].upper(), exit=how, pnl=round(pnl, 4),
            risk=round(cost + fee, 4), fees=round(fee + exit_fee, 4)))
        if cfg.get("sit_out") and pnl < 0:
            sit_until = m["close_ts"] + cfg["sit_out"] * WINDOW + 1
    return trades


def simulate_auto(all_trades, markets):
    """Bot 2's AUTO: copy whichever strategy is doing best so far."""
    names = [n for n, c in STRATEGIES.items() if c.get("auto")]
    by_ticker = {n: {t["ticker"]: t for t in all_trades[n]} for n in names}
    closed = {n: sorted(all_trades[n], key=lambda t: t["close_ts"]) for n in names}
    ptr = {n: 0 for n in names}
    tally = {n: [0, 0.0, 0.0] for n in names}             # trades, pnl, risk
    out = []
    for m in markets:
        for n in names:
            lst = closed[n]
            while ptr[n] < len(lst) and lst[ptr[n]]["close_ts"] <= m["open_ts"]:
                t = lst[ptr[n]]
                tally[n][0] += 1
                tally[n][1] += t["pnl"]
                tally[n][2] += t["risk"]
                ptr[n] += 1
        ready = [n for n in names if tally[n][0] >= AUTO_MIN_TRADES]
        if not ready:
            leader = AUTO_WARMUP
        else:
            scores = {n: tally[n][1] / (tally[n][2] + AUTO_PRIOR_DOLLARS) for n in ready}
            leader = max(scores, key=scores.get) if max(scores.values()) > 0 else None
        if leader and m["ticker"] in by_ticker[leader]:
            t = dict(by_ticker[leader][m["ticker"]])
            t["strategy"], t["copied_from"] = "AUTO (bot 2)", leader
            out.append(t)
    return out


# ---------------------------- limit orders ----------------------------

def side_range(snap, side):
    """Lowest ask and lowest bid a side reached during this snapshot's minute."""
    _, yb, ya, ext = snap
    yb_lo, yb_hi, ya_lo, ya_hi = ext if ext else (yb, yb, ya, ya)
    if side == "yes":
        return ya_lo, yb_lo
    ask_low = 1 - yb_hi if yb_hi is not None else None
    bid_low = 1 - ya_hi if ya_hi is not None else None
    return ask_low, bid_low


def maker_orders(cfg, yb, ya):
    """Which side(s) to bid on and at what price."""
    if not (yb and ya and 0 < yb < ya < 1):
        return []
    mid = (yb + ya) / 2
    sides = ["yes", "no"] if cfg["sides"] == "both" else (["yes"] if mid >= 0.5 else ["no"])
    out = []
    for side in sides:
        bid, ask, prob = side_quote(yb, ya, side)
        if bid is None or ask is None:
            continue
        if cfg["sides"] != "both" and not (cfg["lo"] <= prob <= cfg["hi"]):
            continue
        limit = round(min(bid + cfg.get("offset", 0), ask - 0.01), 2)
        if 0 < limit < 1:
            out.append((side, limit, prob))
    return out


def simulate_maker(cfg, markets, name="", fill_rule="likely"):
    """Post a bid and wait. 'likely' = filled once the best bid drops below yours (your price
    level got used up). 'strict' = filled only once the price falls 2 cents past your bid
    (worst case: you only get filled when the price runs against you)."""
    trades, posted = [], 0
    start, end = cfg["start_min"] * 60, cfg.get("end_min", 15) * 60
    for m in markets:
        snaps = m["snaps"]
        post = None
        for i, s in enumerate(snaps):
            into = s[0] - m["open_ts"]
            if into < start or into >= end or m["close_ts"] - s[0] <= 30:
                continue
            orders = maker_orders(cfg, s[1], s[2])
            if orders:
                post = (i, orders)
                break
        if not post:
            continue
        i, orders = post
        t_post = snaps[i][0]
        expire = t_post + cfg["cancel_after"] * 60 if cfg.get("cancel_after") else m["close_ts"]
        for side, limit, prob in orders:
            posted += 1
            fill_ts = None
            for s in snaps[i + 1:]:
                if s[0] > expire:
                    break
                ask_low, bid_low = side_range(s, side)
                if bid_low is None:
                    continue
                if fill_rule == "strict":
                    hit = bid_low <= limit - 0.02 + 1e-9
                else:
                    hit = bid_low < limit - 1e-9
                if hit:
                    fill_ts = s[0]
                    break
            if fill_ts is None:
                continue
            contracts = int(DOLLARS_PER_TRADE // limit)
            if contracts < 1:
                continue
            cost, fee = contracts * limit, kalshi_fee(contracts, limit, MAKER_FEE_RATE)
            payout = float(contracts) if m["result"] == side else 0.0
            pnl = payout - cost - fee
            trades.append(trade_row(
                strategy=name, ticker=m["ticker"], close_ts=m["close_ts"],
                entered=datetime.fromtimestamp(fill_ts).strftime("%Y-%m-%d %H:%M:%S"),
                entry_minute=round((fill_ts - m["open_ts"]) / 60, 2),
                secs_left=int(m["close_ts"] - fill_ts), side=side.upper(), price=limit,
                prob=round(prob, 4), contracts=contracts, target=m["target"],
                result=m["result"].upper(), exit=f"limit ({fill_rule})", pnl=round(pnl, 4),
                risk=round(cost + fee, 4), fees=round(fee, 4)))
    return trades, posted


def stats(trades, markets):
    n = len(trades)
    out = {"trades": n}
    if not n:
        return out
    rets = [t["pnl"] / t["risk"] for t in trades]
    mean = sum(rets) / n
    se = statistics.stdev(rets) / math.sqrt(n) if n > 1 else float("inf")
    pnl = sum(t["pnl"] for t in trades)

    day = lambda ts: datetime.fromtimestamp(ts).date()
    daily = {day(m["close_ts"]): 0.0 for m in markets}
    for t in trades:
        daily[day(t["close_ts"])] = daily.get(day(t["close_ts"]), 0.0) + t["pnl"]
    dr = [v / BANKROLL for v in daily.values()]
    sharpe = (statistics.mean(dr) / statistics.stdev(dr) * math.sqrt(365)
              if len(dr) > 1 and statistics.stdev(dr) > 0 else None)

    peak = cum = dd = 0.0
    for t in sorted(trades, key=lambda t: t["close_ts"]):
        cum += t["pnl"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)

    if n < 30:
        verdict = "too few trades"
    elif mean - 2 * se > 0:
        verdict = "looks real"
    elif mean + 2 * se < 0:
        verdict = "loses money"
    else:
        verdict = "could be luck"
    out.update(win=sum(t["pnl"] > 0 for t in trades) / n,
               avg_price=sum(t["price"] for t in trades) / n,
               roi=mean, roi_pm=2 * se, pnl=pnl, sharpe=sharpe, max_dd=dd, verdict=verdict)
    return out


# ============================== report ==============================

class Report:
    def __init__(self):
        self.lines = []

    def __call__(self, text=""):
        print(text)
        self.lines.append(text)

    def save(self, path):
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.lines) + "\n")


def money(x):
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


def fmt_pm(s):
    return "inf" if math.isinf(s["roi_pm"]) else f"{s['roi_pm']:.1%}"


HEAD = (f"  {'strategy':<26}{'trades':>7}{'win':>6}{'price':>7}{'ROI/trade':>11}{'':9}"
        f"{'P&L':>10}{'1st half':>10}{'2nd half':>10}{'Sharpe':>8}{'max DD':>9}   verdict")


def summary_row(name, trades, markets):
    s = stats(trades, markets)
    if not s["trades"]:
        return f"  {name[:26]:<26}{0:>7}   no trades"
    mid = markets[len(markets) // 2]["close_ts"]
    h1 = sum(t["pnl"] for t in trades if t["close_ts"] <= mid)
    h2 = s["pnl"] - h1
    sh = f"{s['sharpe']:.2f}" if s["sharpe"] is not None else "n/a"
    return (f"  {name[:26]:<26}{s['trades']:>7}{s['win']:>6.0%}{s['avg_price']:>7.2f}"
            f"{s['roi']:>+11.1%} ±{fmt_pm(s):<7}{money(s['pnl']):>10}{money(h1):>10}{money(h2):>10}"
            f"{sh:>8}{money(s['max_dd']):>9}   {s['verdict']}")


def short_row(name, s):
    if not s["trades"]:
        return f"  {name[:44]:<44}{0:>7}   no trades"
    return (f"  {name[:44]:<44}{s['trades']:>7}{s['win']:>6.0%}{s['avg_price']:>7.2f}"
            f"{s['roi']:>+10.1%} ±{fmt_pm(s):<7}{money(s['pnl']):>10}   {s['verdict']}")


SHORT_HEAD = f"  {'setting':<44}{'trades':>7}{'win':>6}{'price':>7}{'ROI/trade':>10}{'':9}{'P&L':>10}   verdict"


def calibration(markets, out):
    """How often each side won vs what it cost, by price range and minute of the window."""
    minutes = (2, 5, 8, 10, 11, 12, 13, 14)
    buckets = [(0.01, 0.10), (0.10, 0.25), (0.25, 0.40), (0.40, 0.60), (0.60, 0.75),
               (0.75, 0.85), (0.85, 0.90), (0.90, 0.93), (0.93, 0.96), (0.96, 0.995)]
    cells = defaultdict(lambda: [0, 0, 0.0])            # n, wins, total cost per contract
    for m in markets:
        seen = set()
        for ts, yb, ya, _ in m["snaps"]:
            k = int((ts - m["open_ts"]) // 60)
            if k not in minutes or k in seen:
                continue
            seen.add(k)
            for side in ("yes", "no"):
                _, ask, _ = side_quote(yb, ya, side)
                if not ask:
                    continue
                bi = next((i for i, (lo, hi) in enumerate(buckets) if lo <= ask < hi), None)
                if bi is None:
                    continue
                price = fill_price(ask)
                c = max(1, int(DOLLARS_PER_TRADE // price))
                cell = cells[(bi, k)]
                cell[0] += 1
                cell[1] += m["result"] == side
                cell[2] += price + kalshi_fee(c, price) / c
    out("Profit per contract in cents if you bought EVERY time that side cost this much,")
    out("after 1c slippage and fees (count in brackets). * = bigger than luck would explain.")
    out("Positive = that side won more often than its price said. That is where an edge would be.\n")
    out(f"  {'side price':<12}" + "".join(f"{'min ' + str(k):>13}" for k in minutes))
    for bi, (lo, hi) in enumerate(buckets):
        row = f"  {f'{lo * 100:.0f} to {hi * 100:.0f}c':<12}"
        for k in minutes:
            n, w, cost = cells[(bi, k)]
            if n < 10:
                row += f"{'.':>13}"
                continue
            p = w / n
            edge = (p - cost / n) * 100
            se = math.sqrt(max(p * (1 - p), 0.25 / n) / n) * 100
            mark = "*" if abs(edge) > 2 * se else " "
            row += f"{edge:>+7.1f}{mark}({n:>3})" if n < 1000 else f"{edge:>+7.1f}{mark}({n // 1000}k)"
        out(row)


def breakdown(all_trades, out, title, key_fn, labels):
    out(f"{title}  (P&L / trades)")
    out(f"  {'strategy':<26}" + "".join(f"{l:>14}" for l in labels))
    for name, trades in all_trades.items():
        cols = defaultdict(lambda: [0.0, 0])
        for t in trades:
            k = key_fn(t)
            if k is not None:
                cols[k][0] += t["pnl"]
                cols[k][1] += 1
        row = f"  {name[:26]:<26}"
        for l in labels:
            p, n = cols.get(l, [0.0, 0])
            row += f"{(money(p) + '/' + str(n)) if n else '.':>14}"
        out(row)
    out()


def price_label(t):
    p = t["price"]
    for lo, hi, l in ((0, .5, "<50c"), (.5, .8, "50-80c"), (.8, .85, "80-85c"), (.85, .9, "85-90c"),
                      (.9, .93, "90-93c"), (.93, .96, "93-96c"), (.96, 1.01, "96c+")):
        if lo <= p < hi:
            return l


def minute_label(t):
    k = int(t["entry_minute"])
    return "0-4" if k < 5 else ("5-9" if k < 10 else f"min {k}")


def hour_label(t):
    h = datetime.strptime(t["entered"], "%Y-%m-%d %H:%M:%S").hour
    return f"{h // 4 * 4:02d}-{h // 4 * 4 + 4:02d}h"


def grid():
    """Every taker setting combination the sweep tries."""
    combos = []
    for start in (10, 11, 12, 13):
        for trig in (0.70, 0.75, 0.80, 0.85, 0.90):
            for cap in (0.91, 0.95, 0.99):
                if cap <= trig:
                    continue
                for stop in (None, 0.55):
                    name = f"rule min{start} {trig:.0%}-{cap:.0%}" + (" stop55" if stop else "")
                    combos.append((name, {"kind": "rule", "start_min": start, "trigger": trig,
                                          "max_prob": cap, "stop": stop}))
    for start in (5, 8, 10, 12):
        for edge in (0.03, 0.05, 0.08, 0.12):
            for maxp in (0.80, 0.91):
                combos.append((f"model min{start} edge{edge * 100:.0f} max{maxp * 100:.0f}c",
                               {"kind": "model", "start_min": start, "min_left": 60,
                                "edge": edge, "max_price": maxp}))
    for (s, e) in ((2, 7), (5, 13), (10, 13)):
        for gap in (10, 22, 40):
            for move in (0.0, 0.0002, 0.0005):
                for (lo, hi) in ((0.05, 0.95), (0.32, 0.80), (0.50, 0.90)):
                    for sit in (0, 3):
                        combos.append((f"momentum min{s}-{e} ${gap} {move:.2%} {lo * 100:.0f}-{hi * 100:.0f}c"
                                       + (" sit3" if sit else ""),
                                       {"kind": "momentum", "start_min": s, "end_min": e, "gap": gap,
                                        "move": move, "floor": lo, "ceiling": hi, "sit_out": sit}))
    return combos


def maker_grid():
    """Every limit order setting the limit order sweep tries."""
    combos = []
    for (s, e) in ((1, 5), (5, 10), (10, 13), (12, 14)):
        for (lo, hi) in ((0.55, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 0.96)):
            for off in (0, 0.01):
                for cancel in (2, 5, None):
                    combos.append((f"LIMIT fav {lo:.0%}-{hi:.0%} min{s}-{e}"
                                   + (" +1c" if off else "") + (f" cancel{cancel}m" if cancel else ""),
                                   {"sides": "favorite", "lo": lo, "hi": hi, "start_min": s,
                                    "end_min": e, "offset": off, "cancel_after": cancel}))
    for s in (1, 3, 5, 8):
        for cancel in (2, 5):
            for off in (0, 0.01):
                combos.append((f"LIMIT both sides min{s}" + (" +1c" if off else "") + f" cancel{cancel}m",
                               {"sides": "both", "start_min": s, "end_min": s + 1, "offset": off,
                                "cancel_after": cancel}))
    return combos


def sweep(markets, spot, out, combos, run):
    """Pick the best settings on the first 70% of days, then check them on the last 30%."""
    cut = int(len(markets) * TRAIN_FRACTION)
    train, test = markets[:cut], markets[cut:]
    if len(train) < 20 or len(test) < 10:
        out("  Not enough data to split into train and test yet. Use more days.")
        return None
    out(f"{len(combos)} settings.  TRAIN = {describe(train)}")
    out(f"{' ' * len(str(len(combos)))}            TEST  = {describe(test)}\n")
    scored = []
    for k, (name, cfg) in enumerate(combos, 1):
        s = stats(run(cfg, train), train)
        if s["trades"] >= MIN_TRADES_TO_RANK:
            scored.append((s["pnl"], name, cfg, s))
        if k % 50 == 0:
            print(f"    tested {k}/{len(combos)}...")
    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored:
        out("  No setting made enough trades on the training data.")
        return None

    out(f"Best 10 on TRAIN (how they were picked):\n{SHORT_HEAD}")
    for _, name, _, s in scored[:10]:
        out(short_row(name, s))
    out(f"\nSame 10 on TEST (days they never saw, the honest number):\n{SHORT_HEAD}")
    tested = []
    for _, name, cfg, _ in scored[:10]:
        s = stats(run(cfg, test), test)
        tested.append((name, cfg, s))
        out(short_row(name, s))
    held = sum(s["trades"] > 0 and s["pnl"] > 0 for _, _, s in tested)
    out(f"\n  {held} of 10 stayed profitable on TEST. If TEST is much worse than TRAIN, "
        "the 'best' settings were mostly luck.")
    return scored, test


def suggest(scored, test, run, out, kinds, kind_of):
    out("\nSuggested settings (best TRAIN result per type that also made money on TEST):")
    for kind in kinds:
        pick = None
        for _, name, cfg, _ in [x for x in scored if kind_of(x[2]) == kind][:25]:
            s = stats(run(cfg, test), test)
            if s["trades"] and s["pnl"] > 0:
                pick = (name, cfg, s)
                break
        if pick:
            name, cfg, s = pick
            clean = {k: v for k, v in cfg.items() if v is not None}
            out(f"  {kind:<9} {name}\n            TEST: {s['trades']} trades, {money(s['pnl'])}, "
                f"verdict: {s['verdict']}\n            {json.dumps(clean)}")
        else:
            out(f"  {kind:<9} nothing in the top 25 made money on TEST")


def describe(markets):
    a, b = markets[0]["open_ts"], markets[-1]["close_ts"]
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%b %d %H:%M")
    return f"{len(markets)} windows, {fmt(a)} to {fmt(b)}"


def full_report(markets, series, source):
    spot = Spot(series)
    out = Report()
    bar = "=" * 104
    spreads = [ya - yb for m in markets for _, yb, ya, _ in m["snaps"] if yb and ya and 0 < yb < ya < 1]
    med_spread = statistics.median(spreads) if spreads else None
    out(bar)
    out(f"KALSHI {COIN.upper()} 15 MIN BACKTEST   made {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    out(f"Data: {source}, {describe(markets)}")
    out(f"Rules: ${DOLLARS_PER_TRADE:.0f} per trade, {SLIPPAGE * 100:.0f}c slippage on market orders, "
        f"Kalshi fees, one trade per window per strategy")
    yes_share = sum(m["result"] == "yes" for m in markets) / len(markets)
    out(f"Windows that settled YES: {yes_share:.0%}.  Typical spread: "
        f"{med_spread * 100:.0f}c" if med_spread is not None else "")
    if COIN != "btc":
        out(f"Bot 3's dollar gaps are scaled to {COIN.upper()} as a % of price (BTC ${BTC_REF_PRICE:,} = $22).")
    if not series:
        out(f"No Coinbase prices for {COIN.upper()}: fair_value and bot 3 show no trades.")
    out(bar)

    print("\nTesting the bots' strategies...")
    all_trades = {name: simulate(cfg, markets, spot, name) for name, cfg in STRATEGIES.items()}
    all_trades["AUTO (bot 2)"] = simulate_auto(all_trades, markets)
    summary = {"windows": len(markets), "spread": med_spread, "strategies": {}}

    out("\n1. THE BOTS' STRATEGIES (market orders: pay the ask + 1c)\n")
    out(HEAD)
    for name, trades in all_trades.items():
        out(summary_row(name, trades, markets))
        summary["strategies"][name] = stats(trades, markets)
    out("\n  price = average price paid (after slippage).  1st/2nd half = P&L in each half of the")
    out("  period: a real edge should make money in both.")

    out(f"\n{bar}\n2. WHERE KALSHI'S PRICES WERE WRONG\n")
    calibration(markets, out)

    out(f"\n{bar}\n3. BREAKDOWNS\n")
    breakdown(all_trades, out, "By price paid", price_label,
              ["<50c", "50-80c", "80-85c", "85-90c", "90-93c", "93-96c", "96c+"])
    breakdown(all_trades, out, "By minute of the window", minute_label,
              ["0-4", "5-9", "min 10", "min 11", "min 12", "min 13", "min 14"])
    breakdown(all_trades, out, "By time of day (this computer's time zone)", hour_label,
              ["00-04h", "04-08h", "08-12h", "12-16h", "16-20h", "20-24h"])
    breakdown(all_trades, out, "By side", lambda t: t["side"], ["YES", "NO"])

    out(f"{bar}\n4. SETTINGS SWEEP (market orders)\n")
    print("Running the sweep (a minute or two)...")
    run_taker = lambda cfg, mk: simulate(cfg, mk, spot)
    res = sweep(markets, spot, out, grid(), run_taker)
    if res:
        suggest(res[0], res[1], run_taker, out, ("rule", "model", "momentum"), lambda c: c["kind"])

    out(f"\n{bar}\n5. LIMIT ORDERS (post a bid and wait: no slippage, {MAKER_FEE_RATE} maker fee)\n")
    out("Two fill rules, because you can't see your place in the line of bids:")
    out("  likely = filled once the best bid drops below yours (your price level got used up)")
    out("  strict = filled only once the price falls 2c past your bid (worst case)")
    out("The truth is somewhere in between. Columns below use the likely rule unless marked strict.\n")
    out(f"  {'strategy':<28}{'posted':>7}{'filled':>8}{'fill %':>8}{'win':>6}{'price':>7}"
        f"{'ROI/trade':>11}{'':9}{'P&L':>11}   {'verdict':<15}{'strict P&L':>12}   strict verdict")
    maker_trades = {}
    for name, cfg in MAKER_STRATEGIES.items():
        tr, posted = simulate_maker(cfg, markets, name, "likely")
        strict, _ = simulate_maker(cfg, markets, name, "strict")
        maker_trades[name] = tr
        s, h = stats(tr, markets), stats(strict, markets)
        summary["strategies"][name] = s
        summary["strategies"][name + " STRICT"] = h
        if not s["trades"]:
            out(f"  {name[:28]:<28}{posted:>7}{0:>8}{'0%':>8}   no fills")
            continue
        strict_txt = (f"{money(h['pnl']):>12}   {h['verdict']} ({h['trades']} fills)" if h["trades"]
                      else f"{'no fills':>12}")
        out(f"  {name[:28]:<28}{posted:>7}{s['trades']:>8}{s['trades'] / max(1, posted):>8.0%}"
            f"{s['win']:>6.0%}{s['avg_price']:>7.2f}{s['roi']:>+11.1%} ±{fmt_pm(s):<7}"
            f"{money(s['pnl']):>11}   {s['verdict']:<15}{strict_txt}")

    out("\nLimit order sweep (likely fill rule)\n")
    print("Running the limit order sweep...")
    run_maker = lambda cfg, mk: simulate_maker(cfg, mk)[0]
    res = sweep(markets, spot, out, maker_grid(), run_maker)
    if res:
        suggest(res[0], res[1], run_maker, out, ("favorite", "both"), lambda c: c["sides"])

    out(f"\n{bar}")
    out("Send this report (and the trades .csv for deeper digging) to Claude.")
    out.save(REPORT_FILE)

    rows = [t for trades in list(all_trades.values()) + list(maker_trades.values()) for t in trades]
    if rows:
        write_csv(TRADES_FILE, rows, [k for k in TRADE_KEYS if k != "close_ts"])
    print(f"\nSaved {REPORT_FILE}\nSaved {TRADES_FILE}")
    return summary


def write_summary(results, days):
    """Every coin side by side."""
    path = os.path.join(HERE, "backtest_summary.txt")
    coins = [c for c in results if results[c]]
    out = Report()
    out("=" * 104)
    out(f"ALL COINS SIDE BY SIDE   made {datetime.now().strftime('%Y-%m-%d %H:%M')}   ({days} days asked for)")
    out("Each cell: P&L / trades, then the verdict: real = looks real, luck = could be luck,")
    out("loses = loses money, few = too few trades. LIMIT rows: likely fill rule, then STRICT rows.")
    out("=" * 104)
    out(f"  {'':<28}" + "".join(f"{c.upper():>19}" for c in coins))
    out(f"  {'windows':<28}" + "".join(f"{results[c]['windows']:>19}" for c in coins))
    out(f"  {'typical spread':<28}" + "".join(
        f"{(str(round(results[c]['spread'] * 100)) + 'c') if results[c]['spread'] else 'n/a':>19}"
        for c in coins))
    short = {"looks real": "real", "could be luck": "luck", "loses money": "loses",
             "too few trades": "few"}
    names = (list(STRATEGIES) + ["AUTO (bot 2)"] + list(MAKER_STRATEGIES)
             + [n + " STRICT" for n in MAKER_STRATEGIES])
    for name in names:
        label = (name[:-7][:21] + " strict") if name.endswith(" STRICT") else name[:28]
        row = f"  {label:<28}"
        for c in coins:
            s = results[c]["strategies"].get(name, {"trades": 0})
            cell = (f"{money(s['pnl'])}/{s['trades']} {short[s['verdict']]}" if s["trades"] else "no trades")
            row += f"{cell:>19}"
        out(row)
    skipped = [c.upper() for c, r in results.items() if not r]
    if skipped:
        out(f"\n  Skipped (no Kalshi data): {', '.join(skipped)}")
    out.save(path)
    print(f"Saved {path}")


# =============================== main ===============================

def main(argv):
    args = [a.lower() for a in argv[1:]]
    if args and args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    days = next((int(a) for a in args if a.isdigit()), DEFAULT_DAYS)
    coins = [a for a in args if a in COINS]
    if "all" in args:
        coins = list(COINS)
    coins = coins or ["btc"]

    if "bots" in args:
        set_coin("btc")
        full_report(*load_bot_logs())
        return
    if "download" in args:
        for c in coins:
            set_coin(c)
            download(days)
        return

    results = {}
    for c in coins:
        set_coin(c)
        try:
            if "report" not in args:
                download(days)
            results[c] = full_report(*load_history())
        except RuntimeError as e:
            print(f"\n[{c.upper()}] skipped: {e}\n")
            results[c] = None
    if len(coins) > 1:
        write_summary(results, days)


if __name__ == "__main__":
    main(sys.argv)
