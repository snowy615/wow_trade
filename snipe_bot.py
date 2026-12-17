"""
Sniper: clicks Search (every item, cheapest first) and keeps scrolling the list: down in short
bursts of 1-2 s with 0.5-3 s pauses to read each page. When a row is well under its normal price
it clicks it, buys 1-3, clicks Back and carries on. At the end of the list (or past 50s) it
scrolls back up to the top, clicks Search again for fresh prices, and starts down again.
(--search: the older mode that searches a few items by name, about once a minute.)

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
IDX = {}                     # name index, set in main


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
    """Normal-price info by name key; names shared by two different items are dropped (ambiguous).
    Every item name in the market is indexed too (as None), so an OCR'd name is matched against ALL
    items, not only watched ones: 'Raw Rainbow Fin Albacore' must not pass for 'Rainbow Fin Albacore'."""
    idx, dup = {}, set()
    items, _ = ts.load_market()
    for i in items.values():
        idx.setdefault(name_key(i["name"]), None)
    for w in watch:
        k = name_key(w["name"])
        if idx.get(k) is not None:
            dup.add(k)
        idx[k] = w
    for k in dup:
        idx.pop(k)
    return idx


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
    """The watched item an OCR'd row name stands for (None if unsure or not watched)."""
    k = resolve(idx, read)
    return idx[k] if k else None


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


def buy_screen_shows(win, name, idx):
    """True if the item name is on the buy screen. Long names wrap onto two lines, so pairs of
    lines one above the other are joined too. The name must match exactly as a whole."""
    qty = win.find(r"^Quantity", above=win.bottom_tabs_y)
    top = [t for t in win.texts if t.cy < (qty.cy if qty else win.bottom_tabs_y)]
    lines = [t.text for t in top]
    for a in top:
        for b in top:
            if 0 < b.cy - a.cy < 30 * win.scale and abs(b.x1 - a.x1) < 15 * win.scale:
                lines.append(a.text + " " + b.text)
    want = name_key(name)
    return any(resolve(idx, l) == want for l in lines)


def buy_row(sct, win, w, read_name, price, centre):
    """Click a deal row in the result list and buy as many as are still a deal. Returns copper spent."""
    s = win.scale
    left = BUDGET - spent()
    qty = min(random.randint(1, 3), w["max_qty"], left // max(1, price))
    say(f"DEAL {w['name']}: {vis.money_str(price)} vs normal {ts.money(w['fair'])}; budget left {ts.money(left)}")
    if qty < 1:
        say("   budget used up for this price")
        return 0
    human.click(centre)
    time.sleep(human.lognormal(1.0, 0.25, 0.7, 1.8))
    win.read()
    if not buy_screen_shows(win, w["name"], IDX):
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
                w = lookup(idx, name)
                if not w or price > w["limit"] or time.time() - self.tried.get(w["name"], 0) < COOLDOWN:
                    continue
                self.tried[w["name"]] = time.time()
                say(f"DEAL {w['name']} at {vis.money_str(price)} (normal {ts.money(w['fair'])})")
                buy_row(sct, win, w, name, price, centre)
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
    ap.add_argument("--search", action="store_true", help="old mode: search a few watched items by name")
    args = ap.parse_args()
    live = args.live
    say(f"Sniper, {'LIVE' if live else 'PRACTICE (no Buy click)'}; budget {ts.money(BUDGET)}, "
        f"already spent {ts.money(spent())}")
    watch, t = watch_list()
    idx = build_index(watch)
    IDX.update(idx)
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
                IDX.clear(); IDX.update(idx)
                say(f"new price data: watching {len(watch)} items")
            if not win.locate():
                say("auction house window not on screen; waiting")
                while not win.locate():
                    wait(5)
                scan.need_search = True
            if not args.search:
                scan.run(sct, win, idx, 120)
                if random.random() < 0.05:
                    brk = random.uniform(60, 180)
                    say(f"short break ({brk:.0f}s)")
                    wait(brk)
                continue
            start = time.time()
            for _ in range(CHECKS_PER_MINUTE):
                w = pick(watch, recent)
                recent = (recent + [w["name"]])[-15:]
                check(sct, win, w)
                wait(human.lognormal(2.5, 0.4, 1.0, 6.0))
            wait(max(5, human.lognormal(60, 0.15, 42, 85) - (time.time() - start)))

if __name__ == "__main__":
    main()
