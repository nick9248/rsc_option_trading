# Search specification (DRAFT for the owner's approval; nothing here has been run)

Companion to `protocol_2026-12-02.md` (data, pricing, costs, metric, pass bar) and `item_list_draft_2026-12-02.md` (item ideas). This file fixes WHAT is searched, so the number of tests is known before any result.
The code that builds the grid writes the exact count into the result file; if the count differs from section 6, the run stops.

## 1. Two universes, both run
- **U1, every day.** One entry per coin per day at 09:00 UTC (2019-03 or the coin's first month with trades, to 2023-12 for selection; 2024-01 on sealed). "A sharp move happened" is just one item family among the others. This is the CONFIRMATORY search: it has the pass bar and the final list.
- **U2, sharp-move events only.** Entry at the confirmation hour of every confirmed sharp move (sizes 10, 15, 20%; window 48, 72, 120 hours; confirmation 12, 24, 48 hours; rises and falls). About 150 events per setting. This is an EXPLORATORY scan: the owner asked for it "to see and not miss anything". It has no pass bar and no claim; pairs and triples are listed with their sample sizes and flagged "too thin" below 30 entries / 12 expiries. Anything it likes is re-tested as an ordinary item state inside U1 before it can enter the final list.

## 2. Trade grid (the same in both universes)
- Type: long call, long put. In U2 also labelled "with the move" or "against the move" (the owner's fade is a call after a fall or a put after a rise).
- Delta at entry, nearest listed: 0.05, 0.10, 0.15, 0.25, 0.35, 0.50 (6).
- Expiry, nearest listed to: 1, 3, 7, 14, 30, 60 days (6). Cells that did not exist then (daily expiries early on) are missing, never filled.
- Exit: sell after 1 day, 3 days, 7 days, 14 days, or hold to expiry; a hold longer than the contract's life ends at expiry (5).
- Cells: 2 x 6 x 6 x 5 = 360 per entry. Result per trade: net profit / premium after spread and fees (protocol section 3 and 4); judged metric: expected log growth at 5% risk (protocol section 5).

## 3. Item families (every parameter value is listed; each yields states)
A state is a yes/no on the entry: continuous items give "bottom third" and "top third" of the TRAIN distribution, thresholds fixed from the train years with an expanding window (point in time); signs and flags give themselves.
| Family | Items and parameter grid |
|---|---|
| F1 Price change | return over 1, 4, 24 hours, 3, 7, 30 days |
| F2 Sharp move | size 10/15/20%, window 48/72/120 h, confirmation 12/24/48 h, direction rise/fall; "days since the confirmation" 0, 1, 2, 3, 5, 7 |
| F3 Pause | band 3/5/8% (original price), pause length at least 1, 2, 3, 5, 7, 14 days after a sharp move |
| F4 Retrace and legs | zigzag threshold 3/5/8%; pullback depth bins by Fibonacci levels (0.236, 0.382, 0.5, 0.618, 0.786); leg count so far (2, 3, 5); second leg made or not |
| F5 RSI | length 7, 14, 21, 50, 100, 200 days; stretched (70/30) and trailing-365-day top/bottom decile |
| F6 Taker flow (Binance) | 24 h and 72 h buy share, its percentile, slope against the prior 72 h, a crossing of 50%, cumulative delta sign |
| F7 Funding | rate, 90th/10th percentile, 7 day change |
| F8 Volatility | realised 1/7/30 days, ratios, range expansion; implied-vol index built from trades (level, percentile, 1/7 day change); implied minus realised |
| F9 Option market (from trades) | ATM IV of the traded expiry, term slope, skew, wing price, net taker premium, call/put volume, delta-weighted flow, put/call ratio, large trades, block share, activity, buyer aggression |
| F10 Regime and cycle | price against the 50/100/200 day average and the slope of each, distance from the 30/90/365 day high and low |
| F11 Structure methods (all by the F4 zigzag, point in time, no repainting) | break of structure; market structure shift; Wyckoff upthrust and spring; supply/demand base retest; fair value gap; order block; breaker; liquidity sweep of the prior swing; premium/discount of the current range. Time-of-day "killzones" are skipped (daily entries) |
| F12 Volume | volume exhaustion (spike then decay), activity against the 30 day average |
| F13 Calendar and other coin | weekday, weekend; other coin's 24 h return and DVOL percentile |
Group B items (GEX, levels, open interest, max pain; 8 months only) are NOT in this search: they get a separate low-power report after it.
Events (Fed, CPI, jobs, expiries) are a separate event study.

## 4. How combinations are searched
1. **Singles:** every state, all 360 cells.
2. **Item correlation first.** On U1, compute the overlap of every pair of states (share of days both are true, Jaccard) and the rank correlation of the continuous items. Items with overlap or correlation of 0.7 or more form one cluster; two states of the same cluster are never paired (they say the same thing). Correlation is used ONLY to skip redundant pairs and to read the result, not to loosen the bar: the chance test below already accounts for it because it reruns on the same correlated data.
3. **Pairs:** states from different clusters, both of which had a positive train result alone or a trend toward it (kept loose: top 40% by the train statistic). A state must hold at least 30 entries and 12 different expiries.
4. **Triples:** only built from pairs that passed step 3's train screen. The number of pairs and triples actually tried is counted and written to the result.

## 5. Choosing the result, and the chance test
- Train statistic per rule and cell: expected log growth at 5% risk (protocol section 5), cluster bootstrap over coin, expiry and week.
- **Plateau, not peak:** a rule counts only if the neighbouring cells (the next delta, the next expiry, the next exit) are also positive and the median of the neighbours is at least half the best cell. The best cell of a plateau is the rule's reported cell.
- **Chance test:** shift the whole signal table by a random whole number of days (circular, at least the longest hold), rerun the ENTIRE pipeline (singles, correlation clusters, pair and triple selection, plateau rule), keep the best statistic; repeat 1,000 times. A real result must beat the 95th percentile of those maxima. The selection steps are inside the repeated pipeline, which is what makes the test honest.
- Then protocol section 7 (beats other days, beats not trading, both coins, both halves of train) and, only for rules that pass all of it, the one-time test on 2024 onward.

## 6. Size of the search (to be confirmed by the code; the run stops if it differs)
Roughly 400 item variants, 2 states each: about 800 single states. 360 trade cells. About 290,000 single tests before the plateau rule; pairs and triples are limited by section 4 and counted exactly. The count of tests already looked at in the discovery step (several hundred price cells, 2026-12-02) is added to the total.

## 7. What is delivered
`documentation/research/final_list_<date>.md`, committed (the commit hash is the pre-registration) together with a test script that refuses to run twice:
1. The count of tests run, per stage.
2. Table of rules that passed section 5 and 7 on train, ranked, each with its contract (type, delta, expiry, exit), sample size, interval, and result in both coins and both train halves.
3. The single best rule and the best pair or triple, if any passed. **If nothing passes, the file says "nothing passed", lists the top candidates marked NOT SIGNIFICANT, and the best combination is not named.** The bar is not lowered to produce a name.
4. The U2 exploratory table, clearly separate.
5. Then I stop. You start the test run.

## 8. Order of work (each its own reviewed PR; reports at: this spec, the pricing check, the final list)
1. Data gaps: funding history, an implied-volatility index from trades.
2. Option pricing from trades and its check against the 8 real-quote months (forward estimated per expiry, the 0.05 to 0.15 delta bucket checked on its own; a failure here is reported and stops option claims on the long history).
3. Option backtest and the no-signal baseline for every cell (far-OTM long options should lose on average; a positive baseline means the engine is wrong).
4. Feature matrix for all items, point in time, cached; tests for every item.
5. Search and chance test; final list; freeze.
