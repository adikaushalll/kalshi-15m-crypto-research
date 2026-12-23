# Every strategy tested

All results are paper trades at $10 each with 1¢ slippage and Kalshi's fees.
"Buys at the ask" means a market order: you pay the current asking price plus slippage.

## Rule strategies (buy the favorite late in the window)

| Strategy | What it does | Result |
|---|---|---|
| **orig_80** | After minute 12, buy the side priced 80 to 91% | Lost: BTC −$242 in 30 days; six months DOGE −$1,353, HYPE −$1,296 |
| **cap_90** | Same, never pay above 90¢ | Lost: six months DOGE −$1,068, HYPE −$1,030 |
| **stop_55** | Same, sell if the side drops below 55% | Lost more: prices jumped past the stop. Six months DOGE −$1,520, HYPE −$1,291 |
| **late_85** | After minute 13, buy the side priced 85 to 91% | Lost: six months DOGE −$590, HYPE −$491 |
| **OLD orig_80** | The original rule with no 91% cap | Lost: six months DOGE −$2,182, HYPE −$2,019 |

**Why they lose:** they win 85 to 93% of the time, but that matches the price they pay. A win earns
about 10¢, a loss costs the whole stake, and fees plus slippage tip it negative.

## Model strategies (compare a price model with Kalshi's price)

The model estimates the chance YES wins from the coin's live price, the target, the time left and how
much the coin has been moving (see the formula in the README).

| Strategy | What it does | Result |
|---|---|---|
| **fair_value** | From minute 10, buy when the model is 5+ points above the price | Lost: BTC −$1,679 in 30 days; six months DOGE −$3,689, HYPE +$3,264 (luck) |
| **edge12** | From minute 5, buy when the model is 12+ points above the price, max 80¢ | Backtest: +$10,429 DOGE, +$11,681 HYPE. **Live: −7.3% over 3,755 trades** |
| **edge8** | Same with an 8 point gap | Backtest DOGE +3.6%. Live: −8.4% over 4,659 trades |
| **Blend** | Mix the model's chance with Kalshi's price first | Better in the backtest, worse live |
| **Wait 2 s** | Only buy if the gap is still there 2 seconds later | Flipped between −33% and +29.5% on different days: noise |

## Momentum (bot 3)

From an r/algotrading post: if BTC is $22+ past the target and moved at least 0.02% in the last 5
minutes, buy that side at 32 to 80¢, and sit out 3 windows after a loss. The dollar gap scales by price
for other coins.

| Version | When | Result |
|---|---|---|
| bot3 main | Minutes 5 to 13 | Lost: BTC −$605 in 30 days; six months DOGE −$2,181, HYPE −$1,620 |
| bot3 early | Minutes 2 to 7 | Lost: BTC −$677; six months DOGE −$1,699, HYPE −$2,939 |
| bot3 late | Minutes 10 to 13 | Mixed: BTC −$375; six months DOGE −$27, HYPE +$272 |

## AUTO (bot 2)

Copies whichever bot 2 strategy has done best so far. Since every underlying strategy lost, it just
chased whichever one had been lucky lately. BTC 30 days: −$508.

## Limit orders (post a bid and wait)

Instead of paying the ask, post a bid and wait for someone to sell to you. No slippage and a lower fee,
but you can't see your place in line, so the backtest uses two fill rules ("likely" and "strict").

| Strategy | Result (30 days, all six coins) |
|---|---|
| Favorites 90 to 95%, minutes 12 to 13 | −$94 (about break even) |
| orig_80 as a limit order | +$6 (break even) |
| Favorites 60 to 80%, minutes 1 to 9 | Lost heavily |
| Both sides (market making) | Lost under the strict rule |

Live tests elsewhere found resting orders get filled mostly when the price is about to move against
you, so these backtest numbers are likely optimistic.

## Ideas tested and dropped

| Idea | Why it failed |
|---|---|
| Trade only DOGE and HYPE | Their 30 day profits were luck; the top 10 trades made all of it |
| Skip 4 to 8 AM Pacific | Bad on 30 days, normal on 5 fresh months |
| Take the opposite of each losing bot | Both sides pay fees; flipping lost more |
| Trade only daytime | Live: day −6.9%, night −7.6% |
| Pick the best coins live | No coin reliably positive over 9 days |

## How edge12 was found

The settings sweep tried every combination of minimum gap (3, 5, 8, 12 points), start minute (5, 8, 10,
12) and price cap (80¢, 91¢). Gaps of 12+ starting at minute 5 kept staying positive on test data
across coins. Smaller gaps were mostly model error. Note that 12 was chosen after looking at results,
which is one more reason the live test mattered.
