# wow_trade

Tools for making gold in the auction house: price analysis from hourly market data, and a bot
that reads the in-game auction house window on screen and buys underpriced listings.

| File | What it does |
|---|---|
| `snipe_bot.py` | **The sniper (main bot).** Scans the whole auction house list and buys deals. |
| `valuation.py` | The decision model: what one unit of an item is really worth to us. |
| `backtest_snipe.py` | Tests the decision model on the last ~4 days of prices. |
| `trade_script.py` | Downloads the hourly price data (tk.gg) and has a manual trade finder. |
| `ah_ui.py`, `ah_vision.py` | Find the auction house window, its buttons, rows and prices by text recognition. |
| `human.py` | Human-like mouse paths, clicks, pauses and typing. |
| `hold_bot.py`, `test_once.py`, `ah_bot.py` | Older bots and the one-off buy/sell test. |

Run the sniper (open the auction house on the Buy tab, click into the game, press F6; F6 again stops):

```powershell
.venv\Scripts\python.exe snipe_bot.py          # practice: does everything except click Buy
.venv\Scripts\python.exe snipe_bot.py --live   # really buys
```

Purchases go to the **mailbox**. The bot does not collect mail or sell: every purchase is logged
in `snipes.json` with the price to list it at (`sell_at`) or the note to sell it to a vendor.

---

## How it plans to make money

Two kinds of deal, both bought from listings that are cheaper than they should be:

1. **VENDOR deals (no risk).** An item listed below the price an NPC vendor pays for it. Buy every
   unit under that price and sell them to any vendor. No auction house cut, no deposit, no waiting.
   These are rare (other players take them fast) and usually worth a few coppers to a few dozen.
2. **FLIP deals (low risk).** An item listed well below what it actually sells for. Buy the cheap
   units, list them again just under the market, and keep the difference after the 5% cut.

It does not try to predict rises. It only buys things that are already cheap compared to what
they have reliably sold for, and assumes prices that are falling will keep falling.

## Hard rules

- **Budget: 50 silver in total** (across runs; `snipes.json` keeps the total, delete it to reset).
- **Never more than 50 silver in one purchase.**
- Flip: at least **5 copper AND 20% profit per unit**, and at least **10 copper per purchase**,
  after the auction house cut and the expected deposit losses.
- Flip: at most **2% of what the item sells in a day** (so we can sell it again quickly).
- Vendor: at least 1 copper under the vendor price per unit, at least 5 copper per purchase.

## The decision model (`valuation.py`)

Why not "buy when it's under the median price"? We tried that first: it treats asking prices as
value, so it bought things that were cheap only because the price was dropping (in the backtest
it lost 25 silver on one item that kept falling) and things like Rough Stone at 4c whose cheapest
listing swings between 3c and 9c every day anyway. The model now uses what items actually **sold**
for. For each item, from the last 48-72 hours of hourly data:

1. **Sale price.** The 30th percentile of hourly average sale prices, weighted by units sold: a
   price the item reliably sells at, not a lucky high.
2. **Trend.** If the last 24 hours sold lower than the 48 hours before, assume it keeps falling and
   scale the price down by that ratio. Rises are ignored.
3. **Supply.** If much more is listed now than usual (30%+), more sellers will undercut: -5%.
4. **Competition.** If the listings already cheaper than our sale price would take more than 8
   hours of normal sales to clear, we would have to list below them, so that lower price is used.
5. **Lost deposits.** Some listings expire unsold and lose their deposit (about 15% of the vendor
   price). The expected deposit cost is deposit / sell-through, where sell-through is the share of
   listings that sell rather than expire (at least 50% assumed for a listing at the market floor).
6. **Value** = sale price x 0.99 (undercut) x 0.95 (auction house cut) - expected deposit cost,
   and never less than the vendor price.
7. **Most we pay** = min(value - 5c, value / 1.2). Flips only for items selling 200+ a day whose
   listings sell at least 45% of the time.

The vendor price is the **Sell Price** line on an item's tooltip (what an NPC merchant pays).
Because the price data can be wrong for some items, a vendor deal is double-checked in game:

- Skipped if the item has been listed under its vendor price for 12+ of the last 24 hours: when
  nobody takes free money for that long, the vendor price in the data is probably wrong.
- On the buy screen the bot hovers the item's icon and reads **Sell Price** from the real tooltip.
  No readable Sell Price (some items cannot be sold to vendors): no purchase. If the tooltip
  differs from the data, the tooltip wins and the deal is re-checked at that price.

## How a purchase happens

1. Click Search with an empty box: every item, cheapest first. Scroll down in 1-2 second bursts
   (never more than about a page), pausing 0.5-3 seconds to read each page. At the end of the list,
   or once prices pass 50 silver, scroll back up; at the top, Search again for fresh prices.
2. Each row's name is matched against every item on the market (so "Raw Rainbow Fin Albacore" is
   never mistaken for "Rainbow Fin Albacore"), then judged by the model above. Rows that are not
   at least 20% under the 24 h average sale price are skipped without fetching history.
3. For a deal: click the row, check the buy screen shows exactly that item (for a vendor deal, also
   hover the icon and confirm the tooltip's Sell Price), read the **order book**
   (price and quantity of every price level), and buy only the units within the price limit, the
   budget and the 2%-of-daily-sales cap.
4. Type the quantity, read the Total. If the Total does not match the order book, do not buy.
5. Click Buy (and Confirm if asked), check the gold went down, log it, click Back, carry on.
   The same item is not tried again for 10 minutes.

## Backtest

`backtest_snipe.py`: 150 random busy items (300+ sold a day, under 50 silver), last ~4 days of
hourly data. A buy signal is an hour whose cheapest listing is within the rule; the result is the
median sale price over the following 24 hours (after the cut and a deposit), minus what was paid.

| Rule | Buy signals | Profitable | Average return | Worst result |
|---|---|---|---|---|
| Old: under 70% of the median asking price | 185 | 65% | lost 36c per unit on average | -25 s |
| New: `valuation.py` | 29 | **97%** | **+24%** | -2 c |

Caveats: the thresholds (sale-price percentile, the 45% sell-through gate) were chosen on this same
data, so expect live results to be somewhat worse. The backtest only sees the cheapest listing
once an hour; live, the bot can catch listings that appear and vanish between snapshots, but also
competes with other buyers for them.

## Prediction

What the numbers suggest for the 50 silver budget:

- **How many deals.** The backtest found 29 flip signals in 23 hours across 150 items. The bot
  watches about 700 busy items under 50 silver, so roughly **100+ flip signals a day** exist. A full
  pass down and up the list takes about 15-25 minutes, and other players snipe too, so assume it
  catches **a third to a half**. Vendor deals with 5c+ margin showed up in about 1,900 item-hours
  over the last day, mostly cheap gear worth a few coppers each.
- **How much per deal.** Flips average about +24% on the money spent. Purchases are small: limited
  by the order book, 2% of daily sales and the budget.
- **Money per day.** The budget is the bottleneck, not the number of deals. 50 silver at about
  +20% per turnover is about **10 silver profit each time the money goes round**. The money only
  comes back after you collect the mail and list (or vendor) the items, and listings take up to a
  day to sell. Realistic: **about 5-15 silver a day**, if you collect and list once or twice a day.
  Spending the whole budget fast and then waiting days to sell would mean less.
- **Risks.** A price can fall further while we hold the item (the model assumes falls continue,
  which limits but does not remove this). Text recognition can misread a price; the order book and
  Total checks stop a misread from turning into a bad purchase. The price data is up to ~1 hour
  old. And automating the game breaks Blizzard's terms of service, so the account is at risk.

To grow it: raise the budget once the logged trades in `snipes.json` show real profit after you
sell them, and add automatic listing so the money goes round faster.
