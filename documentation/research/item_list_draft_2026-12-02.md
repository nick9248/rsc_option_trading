# Item list for the long call / long put search (DRAFT for review, 2026-12-02)

Nothing here has been tested. Purpose: agree on WHAT is measured and HOW, before any run. An **item** is one measurable thing known at the entry time t. At t,
only data from before t may be used.

## 0. How an item becomes a test
1. Compute the item at each entry time, per currency.
2. Turn it into states with thresholds set only on the TRAIN period (point in time, expanding window): **low** (bottom third), **mid**, **high** (top third). Signs
   (above/below zero) where a sign is natural. So one continuous item gives 2 tests: "low vs the rest" and "high vs the rest".
3. For each trade type (section 1) the test asks: is the result better on entries where the item is in that state than on all other entries?
4. Singles first, then pairs, then triples (only items from different groups, each state holding at least 30 entries and 12 different expiries).

## 1. Trade types (the grid)
- Type: long call, long put. Delta at entry (nearest listed): 0.05, 0.10, 0.15, 0.25, 0.35, 0.50. Expiry: nearest to 1, 3, 7, 14, 30, 60 days.
- Entry: 09:00 UTC each day (one per day; hourly entries overlap too much).
- Exit ("offset"): sell after 1 h, 4 h, 24 h, 3 days, or hold to expiry; also "sell at +100% or after 24 h, whichever first" and "at -50%".
- Result: net profit divided by the premium paid (return on premium), after spread and fees. Also reported: win share, and log growth at 5% risk.
- Short history (March 2026 on): prices are the real bid and ask (buy at the ask, sell at the bid). Long history (2019 on): there are no quotes, only trades;
  entry and exit use the trade-based mark price plus a spread taken from the real 8 months (measured by delta and expiry). This is an approximation and is flagged in every result.

## 2. Group A, long history (2019 to now, from trades, candles, funding): the main search
| ID | Item | Exact definition at time t | Sign convention |
|---|---|---|---|
| A1 | Return 1 h / 4 h / 24 h | index price change, in % | + = rise |
| A2 | Return 3 d / 7 d / 30 d | same | + = rise |
| A3 | Sharp-move flag | |return| over 4 h or 24 h above its own 90th percentile (train) | direction = sign of the move |
| A4 | Distance from the 30-day high / low | (price - high) / price, (price - low) / price | |
| A5 | Realised volatility 1 d / 7 d / 30 d | stdev of hourly log returns, annualised | high = busy market |
| A6 | Volatility ratio | RV 1 d / RV 30 d | >1 = expanding |
| A7 | Range expansion | last 24 h high-low / average of the last 20 days | >1 = expanding |
| A8 | DVOL level and percentile | DVOL, and its rank within the last 365 days | high = expensive options |
| A9 | DVOL change 1 d / 7 d | difference, vol points | + = rising |
| A10 | Implied minus realised | DVOL - RV 30 d, vol points | + = options dearer than movement |
| A11 | ATM implied volatility of the traded expiry | mean implied vol of trades within 5% of the forward in the last 24 h for that expiry | |
| A12 | Term structure slope | ATM IV near expiry minus ATM IV far expiry (7 d vs 30 d) | + = inverted |
| A13 | Skew (from trades) | mean IV of put trades at about delta 0.25 minus call trades at about 0.25, last 24 h | + = puts dearer |
| A14 | Wing price (butterfly) | mean IV of both 0.10-delta wings minus ATM IV | + = wings dear |
| A15 | Net taker premium | sum of (buyer-initiated minus seller-initiated) premium in USD, last 1 h / 24 h | + = net buying |
| A16 | Call vs put taker volume | (call buy - call sell) minus (put buy - put sell), contracts, last 24 h | + = call-led |
| A17 | Delta-weighted flow (HIRO-style) | sum of signed delta x amount x index price, last 1 h / 24 h | + = net upside demand |
| A18 | Put/call volume ratio | put volume / call volume, last 24 h, and its percentile | high = put-heavy |
| A19 | Large trades | net direction of trades above the 95th percentile of notional, last 24 h | + = upside |
| A20 | Block / combo share | share of volume in block or combo trades, last 24 h | |
| A21 | Activity | option volume last 24 h / average of the last 30 d | >1 = busy |
| A22 | Buyer aggression | mean of (trade IV minus mark IV) for buyer-initiated trades, last 24 h | + = paying up |
| A23 | Funding rate | latest 8 h funding, and its 7-day change | + = longs pay |
| A24 | Funding extreme | funding above its 90th / below its 10th percentile (train) | |
| A25 | Calendar | hour of day, weekday, weekend flag | |
| A26 | Expiry context | days to expiry (a grid dimension), monthly / quarterly expiry flag, hours since the last settlement | |
| A27 | Other coin | return of the other coin over 24 h; ETH/BTC ratio change 7 d; the other coin's DVOL percentile | |

## 3. Group B, short history only (15 March 2026 on; 8 months): tested separately and honestly labelled weaker
These need open interest or the stored order book, which Deribit does not keep for the past.
| ID | Item | Definition | History |
|---|---|---|---|
| B1 | Total net GEX | stored assumed-dealer gamma, USD; state = sign and percentile | March on (stored value unreliable before about July; recompute) |
| B2 | Net GEX at spot / zero-gamma distance | distance of spot from the zero gamma level, % | March on |
| B3 | HVL distance | (HVL - spot) / spot | March on |
| B4 | Call resistance distance | (strike - spot) / spot | March on |
| B5 | Put support distance | (spot - strike) / spot | March on |
| B6 | Level touch | price within 0.5% of B4 or B5 now, and which side it comes from | March on |
| B7 | Max pain distance | (max pain - spot) / spot | March on |
| B8 | Put/call ratio, open interest | by expiry and total | March on |
| B9 | Open-interest change | change over 24 h at the strike nearest the target | August on |
| B10 | Net DEX | holder delta sum, percentile | March on |
| B11 | Vanna, charm | holder-side sums (charm direction label under review) | July on |
| B12 | Gamma roll-off | share of gamma expiring within 7 d | August on |
| B13 | Full-chain skew and butterfly | 25-delta risk reversal and butterfly | 25 Aug on |
| B14 | Stored HIRO and taker flow | stored delta flow; Binance perpetual taker buy/sell | 25 Aug / 14 Oct on |
| B15 | Futures basis | annualised dated-futures premium | 12 Oct on |

## 4. Group C, per-contract "is it cheap, and what does it pay" (long history, computed for the exact contract bought)
Black-Scholes in closed form is enough: the options are European, so Monte Carlo gives the same number more slowly. (Monte Carlo would only matter for
path-dependent exits; the "sell at +100%" exits are priced by re-pricing the contract along the real price path instead.)
| ID | Item | Definition |
|---|---|---|
| C1 | IV against forecast | the contract's own implied volatility divided by the HAR volatility forecast for its remaining life (below 1 = cheap if the forecast is right) |
| C2 | IV against recent movement | same, divided by realised volatility 7 d and 30 d |
| C3 | Required move | (breakeven - spot) / (spot x ATM IV x sqrt(years to expiry)): how many standard deviations the price must move |
| C4 | Market odds of profit | probability of finishing beyond the breakeven under the market's own distribution (the best calibrated model we found) |
| C5 | Payout multiple (R/R) | contract value at expiry if price moves +1 and +2 standard deviations, divided by the premium |
| C6 | Premium against history | premium as % of spot, divided by its median for the same delta and expiry over the last 30 days |
| C7 | Cost of entry | half-spread plus fees as % of the premium |
| C8 | Theta burden | one day's time decay as % of the premium |
Caution from our own test: a one-volatility model fed with one volatility invents gains from skew. So C1 to C5 are items to test against results, not proof that an option is cheap.

## 5. Events: a separate study, not items in the search
Scheduled events (Fed decisions, CPI, jobs report, option expiries) affect every item at once, so they are not independent of the other items. They get
their own event study: for each event, measure the move and the implied-volatility change in the windows before and after, and the result of buying
far-OTM options before and after it, against ordinary days. Dates are public in advance, so using them is not look-ahead. Fed meeting dates 2021 to 2026 are
on federalreserve.gov (2019 and 2020 on its historical pages); CPI and jobs dates come from the US Bureau of Labor Statistics. Not stored in our database yet.

## 6. Left out on purpose
Liquidation heatmap: removed from the project on 2026-11-20 (PR 34) after it failed its forward test. News and sentiment: not stored, no free history; add only if the owner names a source.
Levels, GEX and macro are NOT used to filter entries in the owner's own trading; they stay in Group B for testing, nothing more.

## 7. Size of the search (so the correction is honest)
Groups A and C: about 55 continuous variants, 2 states each, about 110 conditions, times 12 trade-type families and 36 delta-expiry cells.
Pairs from different groups add about 3,000 combinations. Every combination tried is counted; the pass bar is set with that count (shuffle test and held-out period).
