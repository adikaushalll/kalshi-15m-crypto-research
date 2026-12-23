# Can a home bot beat Kalshi's 15 minute crypto markets?

A research project testing trading strategies on Kalshi's 15 minute crypto prediction markets
(BTC, ETH, SOL, DOGE, XRP, HYPE), using paper trading only. No real money was ever used.

**Result: no.** A strategy that made +13% to +18% per trade in a six month backtest lost
**7.3% per trade** over 3,755 live paper trades in 9 days. Kalshi's prices turned out to be
accurate; the edge in the backtest came from how the historical data was sampled.

![Live paper profit over 9 days](results/live_cumulative_pnl.png)

**Read more:**
- [The full story](docs/STORY.md): how it started, every backtest, the false starts and how it ended
- [Every strategy tested](docs/STRATEGIES.md): what each one did and how it performed
- [The edge12 report from Dec 13](docs/edge12_report_dec13_before_live_test.pdf): written when the
  backtest looked great and before the live test proved it wrong. Kept as a record of the "before" view.

## The markets

Every 15 minutes Kalshi opens a market per coin: *will the price be above a target when the window
closes?* YES and NO each trade between 1¢ and 99¢ and the winning side pays $1. Kalshi settles on the
CF Benchmarks index averaged over the last 60 seconds. Taker fee: `ceil(0.07 × contracts × price × (1 − price))`.

## What I tested

### 1. Simple rule bots (lost to fees)
The starting idea: after minute 12, buy whichever side is priced at 80%+. It won 86% of the time but
still lost money: wins paid 10 to 13¢, losses cost the whole stake, and fees plus slippage took the rest.
Variations (price caps, stop losses, later entries, a momentum bot, a "copy the leader" bot) all lost too.

### 2. A backtester
`backtest/backtest.py` downloads Kalshi's one minute price history and Coinbase prices, then tests every
strategy with fees and 1¢ slippage. It includes:
- a train/test split (settings picked on the first 70% of days, checked on the last 30%)
- a sweep of 300+ settings and 100+ limit order settings
- a calibration table showing where Kalshi's prices were wrong
- two fill rules for limit orders

One bug worth noting: older Kalshi history returns prices in dollars while newer data uses cents. The
first six month run divided old prices by 100 again and showed **$3 million** in profit. The backtester
now detects and repairs this.

### 3. The "edge12" strategy (looked great in the backtest)
Estimate the chance YES wins from the coin's live price, using a random walk model:

```
σ   = typical one minute move over the last hour
t   = (seconds left − 40) / 60        (Kalshi averages the last 60 s)
d   = ln(price / target) ÷ (σ × √t)
P(YES) = Φ(d)                         (bell curve)
buy a side if  P(side) − Kalshi price ≥ 0.12  and  price ≤ 80¢   (after minute 5, one trade per window)
```

Six month backtest (Jun 16 to Dec 13, 2026), $10 per trade:

| Coin | Trades | ROI per trade | Profit |
|---|---|---|---|
| DOGE | 7,810 | +12.9% ± 4.7% | +$10,429 |
| HYPE | 6,289 | +18.0% ± 5.2% | +$11,681 |

It was profitable on test months it was never tuned on, in nearly every month, and with extra slippage.
But buying **one minute late** turned it into a loss (DOGE −9.9%, HYPE −6.9%), so any edge depended on speed.

### 4. A live speed test (where it fell apart)
`speed_test/speed_bot.py` ran on an Oracle Cloud server for 9 days (Dec 13 to Dec 23, 2026), reading the
live Kalshi order book and Coinbase prices every 0.5 to 1.5 seconds. For every signal it made a paper
trade and rechecked the price 1 to 60 seconds later. Version 2 also recorded the half second price path
after each signal to work out *why* each gap closed.

## Results

**edge12, live paper trades** (903 windows, 6 coins):

| Bought | Trades | Profit | ROI per trade | 95% range |
|---|---|---|---|---|
| Right away | 3,755 | −$2,812 | −7.3% | −13.0% to −1.6% |
| 1 second late | 3,755 | −$3,649 | −9.5% | −14.9% to −4.2% |
| 5 seconds late | 3,753 | −$3,856 | −10.0% | −15.6% to −4.6% |

The looser 8 point version lost too (−8.4% over 4,659 trades). No coin was reliably positive, and day
and night lost about the same. Only 3 of 11 days were positive, including the first two, which made the
early results look promising.

**Why it lost: Kalshi's price was right and the model was not.** Across 13,833 signals with a 12+ point
gap, the model said 48.7%, Kalshi's price said 30.5%, and the side actually won **30.5%** of the time.

![Model vs Kalshi vs reality](results/live_calibration.png)

**Why the gaps closed:** splitting each gap's change into causes shows the coin moving back closed
about 6 to 7.5 points on average, while Kalshi's price moved toward the model by only 0.2 points in the
first 10 seconds and then moved away. The model was overreacting to short Coinbase moves that reversed,
not spotting a slow Kalshi.

**Why the backtest said the opposite:** it only had one price snapshot per minute, and Kalshi's and
Coinbase's snapshots weren't taken at the same instant. That created "cheap" prices no live bot could
buy. The clue was already there: buying one minute late flipped the backtest to a loss. The train/test
split didn't catch it because the test months had the same flawed data. Full explanation in
[the story, section 11](docs/STORY.md#11-why-the-backtest-made-money-and-live-trading-didnt).

## Lessons
- **Backtests can lie in subtle ways.** Comparing Kalshi's last quote of each minute with Coinbase's last
  trade of that minute created gaps a live bot never sees.
- **Short live samples are noise.** After 27 hours the strategy was at +7.5% with a range of −9% to +24%.
  Only after a week did the range narrow, and it landed below zero.
- **Win rate means nothing without price.** An 86% win rate lost money; a 37% win rate looked profitable.
- **Check the data.** A $3 million result was a unit bug.

## Repo layout

```
bots/         the first three paper bots: kalshi_paper_bot.py (80% rule), _v2 (five strategies), _3 (momentum)
backtest/     backtest.py: download history, test every strategy, write a report
speed_test/   speed_bot.py: live paper speed test (version 2.1)
docs/         the full story, every strategy explained, and the Dec 13 report (before the live test)
results/      final live results: by day, by delay, by coin, calibration, charts
results/backtest/   backtest reports: BTC 30 days, all coins 30 days, DOGE and HYPE 6 months
```

## Running it
Python 3, standard library only. Paper only: nothing here places real orders or needs an account.

```
python backtest/backtest.py 30 all        # 30 days, every coin, plus a summary
python backtest/backtest.py report doge   # rerun on history already downloaded
python speed_test/speed_bot.py            # live paper speed test
python speed_test/speed_bot.py report     # results so far
```

Raw data (about 180 MB of signals and price paths) is not included. The scripts download fresh data.

## Disclaimer
Research and education only. Paper trading, not financial advice. Built with help from an AI assistant
(Claude) for the code and analysis.
