# The full story

How this project went, in order, including the dead ends and the moments it looked like it worked.
All trading was paper (fake money). Dollar figures assume $10 per trade, 1¢ slippage and Kalshi's fees.

---

## 1. The starting idea

Kalshi runs a market every 15 minutes for each coin: will the price be above a target when the window
closes? The first idea was simple:

> After 12 minutes, if one side is priced above 80%, buy it.

**Bot 1** did exactly that. Two early fixes came from watching it run:

- **A 91% cap.** It once bought NO at 99¢, which risks $9.90 to win 10¢. A 91% cap keeps the payout
  worth the risk. The break even math: buying at 92¢ needs about a 92%+ win rate after fees.
- **Real prices.** Kalshi's market list updated only about every 30 seconds, while the order book
  updated about every 3 seconds. The bots switched to the order book and added 1¢ of slippage to every
  fill so results wouldn't be too optimistic.

**Result after two nights:** very high win rates, but break even or losing. Wins paid 1 to 10¢; losses
cost $9 to $10. This became the theme of the whole project: **win rate means nothing without price.**

## 2. More strategies, more bots

**Bot 2** ran five strategies side by side and an AUTO mode that copied whichever was winning
(see [STRATEGIES.md](STRATEGIES.md) for each one). **Bot 3** tested a momentum idea from r/algotrading.
None of them made money. The stop loss made things worse, because prices jumped right past it.

## 3. The backtester

Instead of waiting days per test, `backtest.py` downloads Kalshi's one minute price history and
Coinbase prices and replays every strategy. It splits the data into a **train** period (to pick settings)
and a **test** period the settings never saw, because the best of 300 settings will always look good on
the data it was picked from.

**14 and 30 day backtests on BTC:** every strategy that buys at the asking price lost.

| Strategy (BTC, 30 days) | Trades | Profit |
|---|---|---|
| orig_80 (the starting idea) | 817 | −$242 |
| late_85 | 292 | −$42 |
| fair_value | 1,238 | −$1,679 |
| Momentum (bot 3) | 549 to 1,348 | −$375 to −$677 |

A calibration table (how often each price actually won) showed **no price range where Kalshi was
reliably wrong.** Costs were about 2 to 3¢ per contract, more than any edge. A 52 test pattern search
found nothing reliable. Limit orders on 90 to 96% favorites came out about break even.

## 4. False hope #1: DOGE and HYPE

Running all six coins for 30 days, the model strategy (fair_value) showed **+$993 on DOGE and +$1,151 on
HYPE.** It looked like thinner coins had an edge. Digging in:

- The win rate matched the price almost exactly (34% wins at about 33¢), so there was no real edge.
- The top 10 trades made all the profit; the other 1,800 lost.
- Across all six coins, the same strategy lost $4,537.
- The best HYPE settings: 10 of 10 profitable in training, 0 of 10 in testing.

**It was luck.** Two winners out of six is what noise looks like.

Other ideas that didn't hold up:
- **Skip 4 to 8 AM.** Looked consistently bad on 30 days; on 5 fresh months it wasn't.
- **Take the opposite trade.** The bots weren't picking the wrong side; they were paying fees. Flipping
  just pays the fees on the other side.

Outside research agreed: a bot developer's test of 6,298 BTC windows found the taker fee was larger
than any edge, and academic work on Kalshi found makers (who post prices) earn more than takers.

## 5. The $3 million bug

The six month backtest showed **+$2,945,294** for one strategy. The cause: Kalshi's older history gives
prices in dollars (0.47) while newer data uses cents (47), and the downloader divided the old prices
by 100 again. A 31¢ contract looked like 0.31¢, so $10 "bought" 3,000 contracts. The backtester now
repairs this automatically. Lesson: when a number looks too good, check the data first.

## 6. False hope #2: edge12 in the backtest

With the data fixed, one setting from the sweep stood out: **"model min5 edge12 max80c"**, renamed
**edge12**. Compare the model's chance with Kalshi's price; if the model is 12+ points higher, buy.

| Six months (Jun 16 to Dec 13) | DOGE | HYPE |
|---|---|---|
| Trades | 7,810 | 6,289 |
| ROI per trade | +12.9% ± 4.7% | +18.0% ± 5.2% |
| Profit | +$10,429 | +$11,681 |
| Max drawdown | $438 | $524 |
| Test months (never used for tuning) | +13.6% | +14.9% |

It made money in 13 of 14 coin months, survived extra slippage, and the top 20 trades weren't carrying
it. The one warning sign: **bought one minute late, it lost** (DOGE −9.9%, HYPE −6.9%). So the theory
became: Kalshi's thin markets lag behind Coinbase, and a fast bot can buy before Kalshi catches up.

## 7. The live speed test

The backtest only had one minute snapshots, so it couldn't tell whether the cheap price lasted 1 second
or 50. `speed_bot.py` ran on an Oracle Cloud server, checked the live order book every 0.5 to 1.5
seconds, made paper trades, and rechecked the price 1 to 30 seconds later.

## 8. False hope #3: the first two days

| When | Trades | Result |
|---|---|---|
| First 2 hours | 25 | +$49 (+19%), and still profitable bought 1 to 2 s late |
| First night | 231 | +$36 (+1.5%) |
| After 27 hours | 437 | **+$337 (+7.5%)** |
| The 12 hours on Dec 14 | 204 | **+15.4%** |

It looked like it was working. But every one of those numbers had an uncertainty range that included
losing money (after 27 hours: −9% to +24%), and one number was a warning from the very first night:
**the model said 48% when reality was 34%.** Kalshi's price (32%) was much closer to the truth.

Two fixes were tried and failed:
- **Blend the model with Kalshi's price.** Worked in the backtest, lost live.
- **Wait for the gap to last 2 seconds.** Lost 33% the first night, made 29.5% the next day. Noise.

## 9. The critique and version 2

An outside review raised three points: a visible price doesn't mean you'd get filled; one minute
snapshots are a strange way to test a seconds long effect; and the gap might come from Coinbase making a
temporary move that the model overreacted to, not from Kalshi being slow. **Version 2** recorded the
price path after every signal to find out why each gap closed. (Version 2.1 fixed a memory problem that
would have crashed the small server.)

## 10. The answer

After 9 days and 3,755 trades:

| Bought | Profit | ROI per trade | 95% range |
|---|---|---|---|
| Right away | −$2,812 | −7.3% | −13.0% to −1.6% |
| 1 s late | −$3,649 | −9.5% | −14.9% to −4.2% |
| 5 s late | −$3,856 | −10.0% | −15.6% to −4.6% |

- **Kalshi's price was exactly right.** Over 13,833 signals: model 48.7%, Kalshi 30.5%, reality 30.5%.
- **Gaps closed because the coin moved back** (about 6 to 7.5 points), not because Kalshi caught up
  (0.2 points in 10 seconds, then it moved away).
- Only 3 of 11 days were positive, including the first two. With a true average of −7% and daily swings
  of about ±10%, that's what chance looks like.
- No coin, time of day or variant (edge8 lost 8.4%) rescued it.

See the next section for why the backtest said the opposite.

## 11. Why the backtest made money and live trading didn't

The same rule, on the same coins, made +13% to +18% per trade in the backtest and lost 7% live. Here is
what the evidence points to, from strongest to weakest.

**1. The backtest compared two prices taken at different moments.** It only had one snapshot per minute:
Kalshi's asking price at the end of the minute and Coinbase's closing price for that minute. Those are not
recorded at the exact same instant. When the coin moved in the last few seconds of a minute, the backtest
could pair a fresh coin price with a Kalshi price from slightly earlier, and see a "cheap" contract that
no live bot could actually have bought. Live, the bot read both prices at the same moment, so those fake
gaps disappeared.

**2. The backtest itself hinted at this.** Buying one minute late turned +13% into −10%. A real, slow
Kalshi would still be somewhat slow a minute later, so the profit should have shrunk gradually. Instead it
flipped to a loss, which is what you'd expect if the edge only existed in the snapshot.

**3. The gaps that do happen live are the model being wrong, not Kalshi.** Live, 12+ point gaps still
showed up 13,833 times. In those cases the model said 48.7%, Kalshi said 30.5%, and the side won 30.5%.
When the gap closed, it was the coin moving back (about 6 to 7.5 points), not Kalshi catching up (0.2
points). The model treats every quick move as permanent. Kalshi's traders seem to know that many quick
moves reverse. Two likely reasons the model overreacts:
- It uses Coinbase alone, but Kalshi settles on the CF Benchmarks index, which blends several exchanges
  and averages the last 60 seconds. A spike on one exchange moves the index much less.
- It measures how jumpy the coin is from the last hour, which can underestimate how far it can snap back
  in a few seconds.

**4. Why the train/test split didn't catch it.** Splitting data protects against picking settings that
only fit the past. It can't protect against a flaw in the data itself. The test months used the same one
minute snapshots, so the same fake gaps showed up there too, and the strategy "passed".

**5. Smaller factors.** The 12 point gap was chosen after looking at results, which inflates any backtest
a little. The backtest also assumed every order filled at the asking price, while live order books were
sometimes thin. Neither explains a swing this big on its own.

**And why the first days looked good:** pure chance. With a true average of about −7% and daily swings of
about ±10%, a couple of good days in a row is normal. The uncertainty ranges said so at the time; they
always included losing money.

**The takeaway:** a backtest is only as good as its data. If an effect lasts seconds, it can't be tested
on minute data, and it has to be tested live.

## 12. What I'd tell someone trying this

1. Fees and slippage are the real opponent. Check that an edge is bigger than about 2 to 3¢ per contract.
2. Split data into train and test, and trust the test.
3. A result isn't real until its whole uncertainty range is above zero.
4. Paper test live before trusting any backtest, and run it long enough.
5. If a number looks too good, it's probably a bug.
