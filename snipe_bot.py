"""
Sniper: about once a minute, checks the live price of a few items that are often listed well
under their normal price, and buys at once when one is. Otherwise it waits.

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
    left = BUDGET - spent()
    qty = min(w["max_qty"], left // max(1, price))
    say(f"DEAL {w['name']}: {vis.money_str(price)} vs normal {ts.money(w['fair'])}; budget left {ts.money(left)}")
    if qty < 1:
        say("   budget used up for this price")
        return 0
    human.click(centre)
    time.sleep(human.lognormal(1.0, 0.25, 0.7, 1.8))
    win.read()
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


# ---------------------------------------------------------------- main
def main():
    global live
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    live = ap.parse_args().live
    say(f"Sniper, {'LIVE' if live else 'PRACTICE (no Buy click)'}; budget {ts.money(BUDGET)}, "
        f"already spent {ts.money(spent())}")
    watch, t = watch_list()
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
                say(f"new price data: watching {len(watch)} items")
            start = time.time()
            if not win.locate():
                say("auction house window not on screen; waiting")
                while not win.locate():
                    wait(5)
            for _ in range(CHECKS_PER_MINUTE):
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
