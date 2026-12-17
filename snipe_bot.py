"""
Sniper: about once a minute, presses Search with an empty box (every item, cheapest first), reads
the list page by page while scrolling, and buys at once when a row is well under its normal price.
Otherwise it waits. (--search: the older mode that searches a few items by name.)

  .venv\\Scripts\\python.exe snipe_bot.py           practice: everything except the Buy click
  .venv\\Scripts\\python.exe snipe_bot.py --live    really buys

Open the auction house (Buy tab), click into the game, press F6. F6 again stops at once.

Rules
  - BUDGET: 50 silver in total across all runs (spent so far is kept in snipes.json; delete
    that file to start a new budget). Nothing is bought that would go over it.
  - A deal: the live cheapest price is at most DEAL_SHARE (70%) of the item's normal price
    (median of the cheapest price in each of the last 24 hours) AND reselling just under normal
    would still profit after the 5% cut and a deposit.
  - Quantity: no more than 5% of what the item sells in a day, and the average price on the
    buy screen must still be a deal (it halves the quantity until it is).
  - Watch list: busy items (300+ sold a day, sold in 18+ of the last 24 hours) up to 50s,
    favouring ones that were underpriced often in the last 24 hours and copper-priced ones.
    Rebuilt whenever the hourly price data updates.
Purchases go to your mailbox; each one is logged in snipes.json with its resell price.
"""

import argparse
import difflib
import re
import json
import math
import random
import statistics
import time

import mss

import ah_bot as bot
import ah_ui
import ah_vision as vis
import hold_bot as hb
import human
import trade_script as ts
from hold_bot import say, wait, reading_pause

BUDGET = 50 * 100            # copper, total
DEAL_SHARE = 0.70            # buy when live price <= 70% of normal
MIN_EDGE = 0.15              # resale profit must be at least 15% of what we pay
CHECKS_PER_MINUTE = 2
LOG = bot.HERE / "snipes.json"

live = False


# ---------------------------------------------------------------- budget / log
def read_log():
    return json.loads(LOG.read_text(encoding="utf-8")) if LOG.exists() else []


def spent():
    return sum(r["paid"] for r in read_log() if r.get("live"))


def record(entry):
    log = read_log()
    log.append(entry)
    LOG.write_text(json.dumps(log, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- watch list
def watch_list():
    items, t = ts.load_market()
    out = []
    for i in items.values():
        a = [x for x in i["asks24"] if x]
        sold = sum(v or 0 for v in i["sold24"])
        if i["gear"] or not i["ask"] or len(a) < 20 or sold < 300 or sum(1 for v in i["sold24"] if v) < 18:
            continue
        fair = statistics.median(a)
        if not 4 <= fair <= BUDGET:
            continue
        limit = fair * DEAL_SHARE
        resale = fair * 0.99 * (1 - ts.AH_CUT) - 0.15 * i["vendor"]
        if resale - limit < max(1, MIN_EDGE * limit):
            continue
        dips = sum(1 for x in a if x <= limit)
        weight = (1 + dips) * (2.0 if fair < 100 else 1.0) * math.log10(sold)
        out.append(dict(name=i["name"], fair=fair, limit=int(limit), resale=int(resale),
                        max_qty=max(1, int(sold * 0.05)), vendor=i["vendor"], weight=weight))
    return out, t


def name_key(name):
    name = re.sub(r"\(\s*\d+\s*\)\s*$", "", name)          # pack size shown in the list, e.g. 'Heavy Shot (10)'
    return vis._letters(name) + "".join(re.findall(r"\d+", name))


def build_index(watch):
    """Normal-price info by name key; names shared by two different items are dropped (ambiguous)."""
    idx, dup = {}, set()
    for w in watch:
        k = name_key(w["name"])
        if k in idx:
            dup.add(k)
        idx[k] = w
    for k in dup:
        idx.pop(k)
    return idx


def lookup(idx, read):
    """The watched item an OCR'd row name stands for, or None if unsure."""
    k = name_key(read)
    if not k:
        return None
    if k in idx:
        return idx[k]
    digits = "".join(re.findall(r"\d+", k))
    scored = sorted(((difflib.SequenceMatcher(None, k, c).ratio(), c) for c in idx
                     if "".join(re.findall(r"\d+", c)) == digits and abs(len(c) - len(k)) <= 4), reverse=True)
    if scored and scored[0][0] >= 0.9 and (len(scored) == 1 or scored[1][0] < scored[0][0] - 0.05):
        return idx[scored[0][1]]
    return None


def pick(watch, recent):
    pool = [w for w in watch if w["name"] not in recent]
    return random.choices(pool, weights=[w["weight"] for w in pool])[0]


# ---------------------------------------------------------------- one check
def check(sct, win, w):
    """Search one item; buy if the live price is a deal. Returns copper spent."""
    s = win.scale
    lay = hb.to_browse(win)
    if not lay:
        say("   cannot find the search box; skipping")
        return 0
    rows = hb.search(win, lay, w["name"])
    row = bot.best_row(rows, w["name"])
    if not row:
        say(f"{w['name']}: not found in the results")
        return 0
    _, read_name, price, centre, _ = row
    if price is None or price > w["limit"]:
        say(f"{w['name']}: {vis.money_str(price)} (normal {ts.money(w['fair'])}, deal at {ts.money(w['limit'])} or less)")
        return 0
    return buy_row(sct, win, w, read_name, price, centre)


def buy_row(sct, win, w, read_name, price, centre):
    """Click a deal row in the result list and buy as many as are still a deal. Returns copper spent."""
    s = win.scale
    left = BUDGET - spent()
    qty = min(w["max_qty"], left // max(1, price))
    say(f"DEAL {w['name']}: {vis.money_str(price)} vs normal {ts.money(w['fair'])}; budget left {ts.money(left)}")
    if qty < 1:
        say("   budget used up for this price")
        return 0
    human.click(centre)
    time.sleep(human.lognormal(1.0, 0.25, 0.7, 1.8))
    win.read()
    if not any(vis.name_score(t.text, w["name"]) >= 0.85 for t in win.texts if t.cy < win.bottom_tabs_y):
        say(f"   the buy screen does not show {w['name']}; not buying")
        win.dump("snipe_wrong_item")
        return 0
    qbox = win.find(r"^Quantity", above=win.bottom_tabs_y)
    total = None
    for _ in range(5):
        if qbox:
            human.type_into((qbox.x2 + int(84 * s), qbox.cy), qty, clear=6)
            time.sleep(human.lognormal(0.8, 0.3, 0.5, 1.5))
            win.read()
        else:
            qty = 1
        lbl = win.find(r"^Total", above=win.bottom_tabs_y)
        total = vis.read_money(ah_ui.grab(sct, lbl.x2 + 4, lbl.cy - int(10 * s), int(220 * s), int(20 * s))) if lbl else None
        if total is None:
            break
        if total <= qty * w["limit"] and total <= BUDGET - spent() and total <= hb.MAX_SPEND:
            break
        if qty == 1 or not qbox:
            total = None
            break
        qty = max(1, qty // 2)          # the cheap listings ran out: buy fewer
    btn = win.find(r"^(Buy( ?Now| ?out| ?It)?|Purchase)$", above=win.bottom_tabs_y - int(10 * s), pick="last")
    if total is None or not btn:
        say("   no affordable deal on the buy screen (or Total / Buy button not readable); not buying")
        return 0
    entry = dict(t=time.time(), item=w["name"], qty=qty, paid=total, unit=round(total / qty, 1),
                 normal=round(w["fair"]), resell_at=w["resale"], live=live)
    if not live:
        say(f"   PRACTICE: would buy {qty} x {read_name} for {vis.money_str(total)}")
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
    say(f"   BOUGHT {qty} x {w['name']} for {ts.money(entry['paid'])}; resell near {ts.money(w['resale'])} each")
    return entry["paid"]


# ---------------------------------------------------------------- whole-list scan
SCAN_SECONDS = 40            # reading time per cycle; the rest of the minute is idle
MAX_PRICE_SEEN = BUDGET      # past this price nothing in the list can be bought


def same_page(a, b):
    return [(r[1], r[2]) for r in a] == [(r[1], r[2]) for r in b]


def overlap(prev, cur):
    seen = {(r[1], r[2]) for r in prev}
    return sum(1 for r in cur if (r[1], r[2]) in seen)


class ListScan:
    """Empty search = every item, cheapest first. Each cycle searches again (fresh prices), jumps back
    to where the last cycle stopped, and reads page after page until its time is up."""

    def __init__(self):
        self.depth = 0            # wheel ticks from the top where the next cycle starts reading
        self.ticks = 3            # ticks per page, tuned from how much the rows move

    def cycle(self, sct, win, idx):
        lay = hb.to_browse(win)
        if not lay:
            say("cannot find the search box; skipping this minute")
            return
        old = win.results(lay)
        human.type_into(lay["search_box"], "", clear=40)        # empty box: list everything
        human.click(lay["search_button"])
        rows = self.wait_list(win, lay, old)
        if not rows:
            say("the list did not load")
            return
        list_pos = (lay["name_x"][0] + random.randint(60, 260), lay["row1_y"] + random.randint(80, 240))
        if self.depth:
            human.move_to(list_pos)
            done = 0
            while done < self.depth:                     # flick the wheel in bursts, like a person
                burst = min(self.depth - done, random.randint(4, 9))
                for _ in range(burst):
                    human.mouse.scroll(0, -1)
                    time.sleep(random.uniform(0.02, 0.06))
                done += burst
                time.sleep(human.lognormal(0.15, 0.4, 0.05, 0.4))
            time.sleep(0.4)
            rows = win.results(lay)
        end = time.time() + SCAN_SECONDS
        pages = checked = 0
        lo = hi = None
        while time.time() < end:
            pages += 1
            for _, name, price, centre, _ in rows:
                if price is None:
                    continue
                lo = price if lo is None else lo
                hi = price
                w = lookup(idx, name)
                if not w:
                    continue
                checked += 1
                if price <= w["limit"] and spent() < BUDGET:
                    say(f"DEAL {w['name']} at {vis.money_str(price)} (normal {ts.money(w['fair'])})")
                    buy_row(sct, win, w, name, price, centre)
                    return                                # the screen changed: start fresh next minute
            if hi is not None and hi > MAX_PRICE_SEEN:
                say(f"reached items over {ts.money(MAX_PRICE_SEEN)}: back to the top next time")
                self.depth = 0
                break
            prev = rows
            hb.scroll(list_pos, self.ticks)
            time.sleep(human.lognormal(0.35, 0.3, 0.2, 0.8))
            rows = win.results(lay)
            if same_page(prev, rows):
                say("end of the list: back to the top next time")
                self.depth = 0
                break
            self.depth += self.ticks
            ov = overlap(prev, rows)
            if ov == 0 and self.ticks > 1:
                self.ticks -= 1                           # may have skipped rows: smaller steps
            elif ov > len(rows) // 3:
                self.ticks += 1
        say(f"read {pages} pages, prices {vis.money_str(lo)} to {vis.money_str(hi)}, "
            f"{checked} rows with a known normal price, no deal")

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
            fresh = not same_page(rows, old) or time.time() > end - timeout + 3
            if rows and fresh and last is not None and same_page(rows, last):
                return rows
            last = rows
        return win.results(lay)


# ---------------------------------------------------------------- main
def main():
    global live
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--search", action="store_true", help="old mode: search a few watched items by name")
    args = ap.parse_args()
    live = args.live
    say(f"Sniper, {'LIVE' if live else 'PRACTICE (no Buy click)'}; budget {ts.money(BUDGET)}, "
        f"already spent {ts.money(spent())}")
    watch, t = watch_list()
    idx = build_index(watch)
    scan = ListScan()
    say(f"watching {len(watch)} items (prices {(time.time() - t) / 60:.0f} min old)")
    bot.arm_hotkey()
    bot.wait_for_start("start")
    recent = []
    with mss.mss() as sct:
        win = ah_ui.AHWindow(sct)
        while True:
            if spent() >= BUDGET:
                say("budget of 50s is used up; stopping")
                break
            if time.time() - t > 70 * 60:
                watch, t = watch_list()
                idx = build_index(watch)
                say(f"new price data: watching {len(watch)} items")
            start = time.time()
            if not win.locate():
                say("auction house window not on screen; waiting")
                while not win.locate():
                    wait(5)
            if not args.search:
                scan.cycle(sct, win, idx)
            for _ in range(0 if not args.search else CHECKS_PER_MINUTE):
                w = pick(watch, recent)
                recent = (recent + [w["name"]])[-15:]
                check(sct, win, w)
                wait(human.lognormal(2.5, 0.4, 1.0, 6.0))
            gap = human.lognormal(60, 0.15, 42, 85) - (time.time() - start)
            if random.random() < 0.04:
                gap += random.uniform(90, 240)          # now and then a longer pause
            wait(max(5, gap))


if __name__ == "__main__":
    main()
