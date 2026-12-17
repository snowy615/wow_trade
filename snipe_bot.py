"""
Sniper: clicks Search (every item, cheapest first) and keeps scrolling the list: down in short
bursts of 1-2 s with 0.5-3 s pauses to read each page; at the end of the list (or past 50s) back
up to the top, then Search again for fresh prices. Buys two kinds of deal on the way:

  VENDOR  listed below what a vendor pays for it: buy every unit below the vendor price
          (within the budget) and sell them to any vendor. No fees, no risk.
  FLIP    listed well below what it really sells for (valuation.py: real sale prices over the
          last 48 h, trend, supply, competition, sell-through). Needs at least 5c AND 20% profit
          per unit after the 5% cut and deposits, and 10c per purchase.

How much: the buy screen's order book (price and quantity per row) is read, and only the units
priced within the limit are bought. Flips: also at most 2% of what the item sells in a day.
The Total on the buy screen must match what the order book says before Buy is clicked.

  .venv\\Scripts\\python.exe snipe_bot.py           practice: everything except the Buy click
  .venv\\Scripts\\python.exe snipe_bot.py --live    really buys

Open the auction house (Buy tab), click into the game, press F6. F6 again stops at once.
BUDGET: 50 silver in total across all runs (snipes.json keeps what was spent; delete it to reset).
Purchases go to your mailbox; each is logged in snipes.json with why it was bought.
"""

import argparse
import difflib
import json
import random
import re
import time

import mss

import ah_bot as bot
import ah_ui
import ah_vision as vis
import hold_bot as hb
import human
import trade_script as ts
import valuation as V
from hold_bot import say, wait

BUDGET = 50 * 100            # copper, total
MAX_SPEND = hb.MAX_SPEND     # hard rule: 50s per purchase
FLIP_DAY_SHARE = 0.02        # flips: at most 2% of a day's sales
PRESCREEN = 0.80             # only look closer at rows at most 80% of the 24h average sale price
LOG = bot.HERE / "snipes.json"

live = False
IDX = {}                     # name key -> market row (None if two items share the name)


# ---------------------------------------------------------------- budget / log
def read_log():
    return json.loads(LOG.read_text(encoding="utf-8")) if LOG.exists() else []


def spent():
    return sum(r["paid"] for r in read_log() if r.get("live"))


def record(entry):
    log = read_log()
    log.append(entry)
    LOG.write_text(json.dumps(log, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- names
def name_key(name):
    name = re.sub(r"\(\s*\d+\s*\)\s*$", "", name)          # pack size shown in the list, e.g. 'Heavy Shot (10)'
    return vis._letters(name) + "".join(re.findall(r"\d+", name))


def build_index():
    """Every market item by name key, so an OCR'd name is matched against ALL items
    ('Raw Rainbow Fin Albacore' must not pass for 'Rainbow Fin Albacore')."""
    items, t = ts.load_market()
    idx, dup = {}, set()
    for i in items.values():
        k = name_key(i["name"])
        if k in idx:
            dup.add(k)
        idx[k] = i
    for k in dup:
        idx[k] = None
    return idx, t


def resolve(idx, read):
    """The market name key an OCR'd name stands for, or None if unsure."""
    k = name_key(read)
    if not k:
        return None
    if k in idx:
        return k
    digits = "".join(re.findall(r"\d+", k))
    scored = sorted(((difflib.SequenceMatcher(None, k, c).ratio(), c) for c in idx
                     if "".join(re.findall(r"\d+", c)) == digits and abs(len(c) - len(k)) <= 4), reverse=True)
    if scored and scored[0][0] >= 0.9 and (len(scored) == 1 or scored[1][0] < scored[0][0] - 0.05):
        return scored[0][1]
    return None


def lookup(idx, read):
    k = resolve(idx, read)
    return idx.get(k) if k else None


# ---------------------------------------------------------------- deciding
def judge(item, price):
    """None, or dict(kind, max_unit, unit_value, why, per_day) for a row at this price."""
    vendor = item["vendor"] or 0
    vol = item.get("vol24") or 0
    avg = (item.get("value24") or 0) / vol if vol else 0
    flip_maybe = not item["gear"] and vol >= 200 and avg and price <= PRESCREEN * avg
    if flip_maybe:
        d = ts.load_history(item["id"], 96, 1.0)            # cached for an hour
        v = V.value(d["series"], vendor, d.get("book"))
        if v and price <= v["max_buy"] and v["max_buy"] > vendor:
            return dict(kind="FLIP", max_unit=v["max_buy"], unit_value=v["value"], why=v["why"],
                        per_day=v["per_day"], sell=v["sell"])
    if V.vendor_deal(price, vendor):
        below = sum(1 for a in item["asks24"] if a and a < vendor - V.VENDOR_MIN_UNIT)
        if below >= 12:
            # under the vendor price for most of the day and nobody took it: the vendor price in
            # the data is probably wrong (the item may not sell to vendors at that price)
            return None
        return dict(kind="VENDOR", max_unit=vendor - V.VENDOR_MIN_UNIT, unit_value=vendor,
                    why=f"vendor pays {vendor}c", per_day=None, sell=vendor)
    return None


# ---------------------------------------------------------------- buy screen
def buy_screen_shows(win, name, idx):
    """True if the item name is on the buy screen. Long names wrap onto two lines, so pairs of
    lines one above the other are joined too. The name must resolve to exactly this item."""
    qty = win.find(r"^Quantity", above=win.bottom_tabs_y)
    top = [t for t in win.texts if t.cy < (qty.cy if qty else win.bottom_tabs_y)]
    lines = [t.text for t in top]
    for a in top:
        for b in top:
            if 0 < b.cy - a.cy < 30 * win.scale and abs(b.x1 - a.x1) < 15 * win.scale:
                lines.append(a.text + " " + b.text)
    want = name_key(name)
    return any(resolve(idx, l) == want for l in lines)


def tooltip_sell_price(sct, win):
    """Hover the item icon on the buy screen and read 'Sell Price' from its tooltip (what a vendor
    really pays). Returns copper, or None if the tooltip has no sell price or cannot be read."""
    s = win.scale
    qty = win.find(r"^Quantity", above=win.bottom_tabs_y)
    if not qty:
        return None
    icon = (qty.cx - int(28 * s), qty.cy - int(77 * s))      # the round item icon left of the name
    human.move_to((icon[0] + random.randint(-4, 4), icon[1] + random.randint(-4, 4)))
    time.sleep(human.lognormal(0.9, 0.2, 0.6, 1.4))           # let the tooltip appear
    mon = win.mon
    x0, y0 = max(mon["left"], icon[0] - 80), max(mon["top"], icon[1] - 320)
    w = min(mon["left"] + mon["width"], icon[0] + 620) - x0
    h = min(mon["top"] + mon["height"], icon[1] + 360) - y0
    shot = ah_ui.grab(sct, x0, y0, w, h)
    res, _ = vis.ocr()(shot)
    price = None
    for box, txt, sc in res or []:
        if re.search(r"sell\s*price", str(txt), re.I):
            bx1 = int(min(p[0] for p in box))
            by1, by2 = int(min(p[1] for p in box)), int(max(p[1] for p in box))
            price = vis.read_money(shot[max(0, by1 - 3):by2 + 3, bx1:bx1 + int(180 * s)])
            break
    human.move_to((icon[0] + random.randint(150, 260), icon[1] + random.randint(60, 140)))   # move off it
    return price


def read_book(sct, win):
    """The order book on the right of the buy screen: [(unit_price, units)], cheapest first."""
    av = win.find(r"Available$", above=win.bottom_tabs_y)
    if not av:
        return []
    s = win.scale
    out = []
    for k in range(20):
        y = int(av.cy + 38 * s + k * 19.8 * s)
        if y > win.bottom_tabs_y - 45 * s:
            break
        p = vis.read_money(ah_ui.grab(sct, int(av.x2 - 205 * s), y - int(9 * s), int(70 * s), int(18 * s)))
        q = re.sub(r"\D", "", str(vis.read_text(ah_ui.grab(sct, int(av.x2 - 90 * s), y - int(9 * s), int(95 * s), int(18 * s)), 3) or ""))
        if p is None or not q:
            break
        out.append((p, int(q)))
    return out


def plan_qty(book, max_unit, cap_units, cap_copper):
    """Units to buy (cheapest first, each within max_unit) and what the order book says they cost."""
    qty = cost = 0
    for price, units in book:
        if price > max_unit:
            break
        n = min(units, cap_units - qty, (cap_copper - cost) // max(1, price))
        if n <= 0:
            break
        qty, cost = qty + n, cost + n * price
    return qty, cost


def buy_row(sct, win, item, deal, read_name, price, centre):
    """Click a deal row, size the purchase from the order book, buy. Returns copper spent."""
    s = win.scale
    name = item["name"]
    left = min(BUDGET - spent(), MAX_SPEND)
    if left < price:
        say("   budget used up")
        return 0
    human.click(centre)
    time.sleep(human.lognormal(1.0, 0.25, 0.7, 1.8))
    win.read()
    if not buy_screen_shows(win, name, IDX):
        say(f"   the buy screen does not show {name}; not buying")
        win.dump("snipe_wrong_item")
        return 0
    if deal["kind"] == "VENDOR":
        real = tooltip_sell_price(sct, win)
        if real is None:
            say("   could not read a Sell Price on the item's tooltip; not buying a vendor deal blind")
            win.dump("snipe_no_sell_price")
            return 0
        if real != deal["unit_value"]:
            say(f"   tooltip says a vendor pays {ts.money(real)}, the data said {ts.money(deal['unit_value'])}: "
                f"using the tooltip")
            deal = dict(deal, unit_value=real, max_unit=real - V.VENDOR_MIN_UNIT, sell=real,
                        why=f"tooltip Sell Price {real}c")
        else:
            say(f"   tooltip confirms a vendor pays {ts.money(real)}")
        if price > deal["max_unit"]:
            say("   not under the real sell price; not buying")
            return 0
    book = read_book(sct, win)
    if not book:
        say("   cannot read the order book; not buying")
        win.dump("snipe_no_book")
        return 0
    cap_units = 10 ** 6 if deal["kind"] == "VENDOR" else max(1, int(deal["per_day"] * FLIP_DAY_SHARE))
    qty, cost = plan_qty(book, deal["max_unit"], cap_units, left)
    profit = qty * deal["unit_value"] - cost if deal["kind"] == "FLIP" else qty * (deal["unit_value"]) - cost
    need = V.MIN_PURCHASE_PROFIT if deal["kind"] == "FLIP" else V.VENDOR_MIN_TOTAL
    say(f"   order book: {', '.join(f'{u}@{p}c' for p, u in book[:5])}; plan {qty} for {ts.money(cost)}, "
        f"expected profit {ts.money(profit)}")
    if qty < 1 or profit < need:
        say(f"   not enough profit (need {need}c); not buying")
        return 0
    qbox = win.find(r"^Quantity", above=win.bottom_tabs_y)
    if not qbox:
        say("   no Quantity box; not buying")
        return 0
    human.type_into((qbox.x2 + int(84 * s), qbox.cy), qty, clear=8)
    time.sleep(human.lognormal(0.8, 0.3, 0.5, 1.5))
    win.read()
    lbl = win.find(r"^Total", above=win.bottom_tabs_y)
    total = vis.read_money(ah_ui.grab(sct, lbl.x2 + 4, lbl.cy - int(10 * s), int(220 * s), int(20 * s))) if lbl else None
    btn = win.find(r"^(Buy( ?Now| ?out| ?It)?|Purchase)$", above=win.bottom_tabs_y - int(10 * s), pick="last")
    if total is None or not btn:
        say("   cannot read the Total or find Buy; not buying")
        return 0
    if abs(total - cost) > max(2, cost * 0.02) or total > left:
        say(f"   Total {vis.money_str(total)} does not match the order book ({ts.money(cost)} for {qty}); not buying")
        win.dump("snipe_total_mismatch")
        return 0
    entry = dict(t=time.time(), kind=deal["kind"], item=name, qty=qty, paid=total, unit=round(total / qty, 1),
                 expected_unit_value=round(deal["unit_value"], 1), sell_at=deal["sell"],
                 expected_profit=round(qty * deal["unit_value"] - total), why=deal["why"], live=live)
    if not live:
        say(f"   PRACTICE: would buy {qty} x {name} for {vis.money_str(total)}")
        record(entry)
        return 0
    before = win.wallet()
    human.click((btn.cx, btn.cy))
    time.sleep(human.lognormal(1.1, 0.2, 0.8, 1.8))
    seen = {t.text for t in win.texts}
    win.read()
    confirm = win.find(r"^(Confirm|Accept|Yes|Okay|OK|Buy Now|Purchase)$")
    if confirm and confirm.text not in seen:
        human.click((confirm.cx, confirm.cy))
        time.sleep(human.lognormal(1.2, 0.2, 0.8, 2.0))
    win.read()
    after = win.wallet()
    if before is not None and after is not None:
        if after >= before:
            say("   gold did not go down: the buy did not go through")
            win.dump("snipe_failed")
            return 0
        entry["paid"] = before - after
    record(entry)
    say(f"   BOUGHT {qty} x {name} for {ts.money(entry['paid'])} ({deal['kind']}: "
        f"{'sell to a vendor' if deal['kind'] == 'VENDOR' else 'list at ' + ts.money(deal['sell'])})")
    return entry["paid"]


# ---------------------------------------------------------------- whole-list scan
MAX_PRICE_SEEN = BUDGET      # past this price nothing in the list can be bought
COOLDOWN = 10 * 60           # do not try the same item again for this long


def key(r):
    return (r[1], r[2])


def shift(prev, cur, down):
    """How many rows the list moved between two reads, or None if no row is shared."""
    p = [key(r) for r in prev]
    if not cur:
        return None
    anchor = key(cur[0]) if down else key(cur[-1])
    if anchor not in p:
        return None
    k = p.index(anchor)
    return k if down else len(p) - 1 - k


class ListScan:
    """Click Search once (every item, cheapest first) and keep scrolling: down in short bursts
    with reading pauses, buying deals on the way; at the end of the list (or past 50s) back up
    to the top, then Search again for fresh prices and go down again."""

    def __init__(self):
        self.down = True
        self.rows_per_tick = 3.0          # learned from how far the rows move
        self.lay = None
        self.tried = {}                   # item -> time of the last buy attempt
        self.need_search = True

    def search(self, win):
        lay = hb.to_browse(win)
        if not lay:
            return None
        s = win.scale
        typed = [t for t in win.texts if abs(t.cy - lay["search_box"][1]) < 10 * s
                 and win.tx - 470 * s < t.cx < win.tx - 200 * s and not re.fullmatch(r"(?i)search", t.text)]
        if typed:                                          # something is in the box: clear it first
            human.type_into(lay["search_box"], "", clear=40)
        old = win.results(lay)
        human.click(lay["search_button"])
        rows = ListScan.wait_list(win, lay, old)
        self.lay, self.down, self.need_search = lay, True, False
        say(f"Search: list loaded ({len(rows)} rows visible), scrolling down")
        return rows

    def burst(self, pos):
        """Scroll for about 1-2 s with uneven ticks, but never further than about one page."""
        n_rows = self.lay["rows"]
        cap = max(1, int((n_rows - 3) / self.rows_per_tick))
        dur = random.uniform(1.0, 2.0)
        human.move_to((pos[0] + random.randint(-15, 15), pos[1] + random.randint(-10, 10)), speed=1.5)
        ticks, end = 0, time.time() + dur
        while ticks < cap and time.time() < end:
            human.mouse.scroll(0, -1 if self.down else 1)
            ticks += 1
            time.sleep(random.uniform(0.06, 0.3))
        return ticks

    def run(self, sct, win, idx, seconds):
        """Scan for `seconds`, then return (the caller refreshes data / checks the budget)."""
        stop = time.time() + seconds
        rows = self.search(win) if self.need_search or not self.lay else win.results(self.lay)
        if not rows:
            self.need_search = True
            wait(5)
            return
        lay = self.lay
        pos = (lay["name_x"][0] + random.randint(60, 260), lay["row1_y"] + random.randint(80, 240))
        while time.time() < stop and spent() < BUDGET:
            # look at this page
            for _, name, price, centre, _ in rows:
                if price is None:
                    continue
                item = lookup(idx, name)
                if not item or price > MAX_SPEND or time.time() - self.tried.get(item["name"], 0) < COOLDOWN:
                    continue
                deal = judge(item, price)
                if not deal:
                    continue
                self.tried[item["name"]] = time.time()
                say(f"{deal['kind']} DEAL {item['name']} at {vis.money_str(price)}: pay up to {deal['max_unit']}c "
                    f"({deal['why']})")
                buy_row(sct, win, item, deal, name, price, centre)
                if not hb.to_browse(win):                    # Back to the list and carry on
                    self.need_search = True
                    return
                rows = win.results(lay)
                break
            if self.down and any(r[2] and r[2] > MAX_PRICE_SEEN for r in rows):
                say(f"past {ts.money(MAX_PRICE_SEEN)}: scrolling back up")
                self.down = False
            # scroll a burst, then pause (reading happens in the pause)
            prev = rows
            ticks = self.burst(pos)
            pause_end = time.time() + random.uniform(0.5, 3.0)
            time.sleep(0.25)
            rows = win.results(lay)
            moved = shift(prev, rows, self.down)
            if moved == 0 or [key(r) for r in rows] == [key(r) for r in prev]:
                if self.down:
                    say("end of the list: scrolling back up")
                    self.down = False
                else:
                    say("back at the top: Search again for fresh prices")
                    wait(human.lognormal(1.5, 0.4, 0.5, 4))
                    rows = self.search(win)
                    if not rows:
                        self.need_search = True
                        return
                continue
            if moved is None:
                self.rows_per_tick *= 1.4                    # rows were skipped: smaller bursts
            elif ticks:
                self.rows_per_tick = 0.6 * self.rows_per_tick + 0.4 * (moved / ticks)
            wait(max(0, pause_end - time.time()))
            if random.random() < 0.03:
                wait(random.uniform(5, 20))                  # looks away for a moment

    @staticmethod
    def wait_list(win, lay, old, timeout=15):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            time.sleep(0.8)
            rows = win.results(lay)
            names = [r[1] for r in rows]
            if any("search" in n.lower() for n in names):
                continue
            fresh = [key(r) for r in rows] != [key(r) for r in old] or time.time() > end - timeout + 3
            if rows and fresh and last is not None and [key(r) for r in rows] == [key(r) for r in last]:
                return rows
            last = rows
        return win.results(lay)


# ---------------------------------------------------------------- main
def main():
    global live
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    live = ap.parse_args().live
    say(f"Sniper, {'LIVE' if live else 'PRACTICE (no Buy click)'}; budget {ts.money(BUDGET)}, "
        f"already spent {ts.money(spent())}")
    idx, t = build_index()
    IDX.update(idx)
    say(f"{len(idx)} item names indexed (prices {(time.time() - t) / 60:.0f} min old)")
    scan = ListScan()
    bot.arm_hotkey()
    bot.wait_for_start("start")
    with mss.mss() as sct:
        win = ah_ui.AHWindow(sct)
        while True:
            if spent() >= BUDGET:
                say("budget of 50s is used up; stopping")
                break
            if time.time() - t > 70 * 60:
                idx, t = build_index()
                IDX.clear()
                IDX.update(idx)
                say("new price data loaded")
            if not win.locate():
                say("auction house window not on screen; waiting")
                while not win.locate():
                    wait(5)
                scan.need_search = True
            scan.run(sct, win, idx, 120)
            if random.random() < 0.05:
                brk = random.uniform(60, 180)
                say(f"short break ({brk:.0f}s)")
                wait(brk)


if __name__ == "__main__":
    main()
