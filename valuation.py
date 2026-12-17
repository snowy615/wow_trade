"""
What an item is really worth to us, from what it actually SOLD for (not what people ask).

Price data per item (tk.gg, hourly): units sold and copper traded each hour (so the average sale
price that hour), units that sold for sure vs listings that expired, how many are listed, and
the current order book.

The value of one unit if we buy it now and list it again:

  1. Sale price: the 30th percentile of hourly average sale prices over the last 48 hours,
     weighted by units sold. A price the item reliably sells at, not a lucky high.
  2. Trend: if the last 24 hours sold lower (unit-weighted median) than the 48 hours before, assume it keeps falling
     (scale down by that ratio). Rises are ignored (never count on them).
  3. Supply: if much more is listed now than usual, more sellers will undercut: -5%.
  4. Competition: if the cheaper listings already on the market would take more than 8 hours of
     normal sales to clear, our listing has to go below them: use that price instead.
  5. Sell-through: share of listings that sell instead of expiring (at least 50% assumed for a
     listing at the bottom of the market). Each expiry costs a deposit, so the expected deposit
     cost is deposit / sell-through. Flips only for items selling 200+ a day.
  6. Expected value = undercut sale price x 95% (AH cut) - expected deposit cost,
     and never less than the vendor price (we can always sell it to a vendor).

Buy limit (flip): pay at most min(value - 5c, value / 1.2), i.e. at least 5 copper AND 20%
profit per unit. A purchase must be expected to make at least 10 copper in total.
Vendor rule: anything listed below the vendor sell price is profit with no fees and no risk.
"""

import statistics

AH_CUT = 0.05
DEPOSIT_SHARE = 0.15          # an 8 hour listing costs about 15% of the vendor price
MIN_UNIT_PROFIT = 5           # copper
MIN_PROFIT_SHARE = 0.20
MIN_PURCHASE_PROFIT = 10      # copper
MIN_SELL_THROUGH = 0.5       # assumed floor for a listing priced at the bottom of the market
MIN_PER_DAY = 200            # flips only for items that sell at least this many a day
MIN_THROUGH_GATE = 0.45      # ...and whose listings sell at least this often (backtested)
SALE_PCT = 0.30              # which percentile of recent sale prices we count on
COMPETITION_HOURS = 8
VENDOR_MIN_UNIT = 1           # copper per unit below the vendor price
VENDOR_MIN_TOTAL = 5


def wpercentile(values, weights, q):
    pairs = sorted(zip(values, weights))
    total = sum(w for _, w in pairs)
    if not total:
        return None
    acc = 0
    for v, w in pairs:
        acc += w
        if acc >= q * total:
            return v
    return pairs[-1][0]


def value(series, vendor, book=None, upto=None):
    """Value of one unit from hourly series (oldest first). upto: only use hours before this index
    (for backtesting). Returns dict(value, sell, sell_through, max_buy, why) or None if unknown."""
    n = len(series["t"]) if upto is None else upto
    sold = [series["sold"][h] or 0 for h in range(n)]
    val = [series["value"][h] or 0 for h in range(n)]
    hours = [h for h in range(max(0, n - 72), n) if sold[h] > 0]
    recent = [h for h in hours if h >= n - 48]
    if len(recent) < 30:
        return None                                         # trades too rarely to judge
    vwap = {h: val[h] / sold[h] for h in hours}
    base = wpercentile([vwap[h] for h in recent], [sold[h] for h in recent], SALE_PCT)
    why = [f"sells ~{base:.0f}c (48h, 30th pct)"]
    last24 = [h for h in hours if h >= n - 24]
    before = [h for h in hours if h < n - 24]
    if len(last24) >= 12 and len(before) >= 12:
        trend = (wpercentile([vwap[h] for h in last24], [sold[h] for h in last24], 0.5)
                 / wpercentile([vwap[h] for h in before], [sold[h] for h in before], 0.5))
        if trend < 0.97:
            base *= trend
            why.append(f"falling {1 - trend:.0%}")
    listed = [series["listed"][h] or 0 for h in range(max(0, n - 72), n)]
    if listed and listed[-1] > 1.3 * statistics.median(listed):
        base *= 0.95
        why.append("supply up")
    per_hour = sum(sold[h] for h in recent) / 48
    if book and per_hour:
        acc = 0
        for price, units, *_ in book:
            if price >= base:
                break
            acc += units
            if acc > COMPETITION_HOURS * per_hour:
                base = price
                why.append(f"cheaper stock to clear: sell at {price}c")
                break
    sure = sum(series["sure"][h] or 0 for h in range(max(0, n - 48), n))
    expired = sum(series["expired"][h] or 0 for h in range(max(0, n - 48), n))
    through = sure / (sure + expired) if sure + expired else 0
    sell = max(1, int(base * 0.99))
    deposit = max(0.5, DEPOSIT_SHARE * vendor)
    # 'through' counts every listing, overpriced ones too; ours sits at the market floor, so it
    # sells at least half the time. Used only to price in lost deposits.
    ev = sell * (1 - AH_CUT) - deposit / max(through, MIN_SELL_THROUGH)
    ev = max(ev, vendor)
    liquid = per_hour * 24 >= MIN_PER_DAY and through >= MIN_THROUGH_GATE
    max_buy = min(ev - MIN_UNIT_PROFIT, ev / (1 + MIN_PROFIT_SHARE)) if liquid else vendor - VENDOR_MIN_UNIT
    why.append(f"{through:.0%} sell-through")
    return dict(value=ev, sell=sell, sell_through=through, max_buy=int(max_buy), per_day=per_hour * 24,
                why=", ".join(why))


def vendor_deal(price, vendor):
    """Copper profit per unit from reselling to a vendor, or 0."""
    return vendor - price if vendor and vendor - price >= VENDOR_MIN_UNIT else 0
