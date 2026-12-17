"""
Buy-and-hold bot: finds items that have dipped well below their normal price, buys them in
the auction house and records them in trades.json. It does not sell or fetch mail: purchases
wait in your mailbox, and you collect and list them yourself (trade_script.py shows each
trade's resell price; test_once.py --sell-only style listing can be added later).

  .venv\\Scripts\\python.exe hold_bot.py           practice: does everything except the Buy click
  .venv\\Scripts\\python.exe hold_bot.py --live    really buys

Open the auction house (Buy tab), click into the game, press F6. F6 again stops at once.

What to buy comes from trade_script.scan_flips (hourly tk.gg prices): busy items 20c-50s that
dropped 10%+ under their normal price, with a resell target, a "pay at most" price and a
quantity limited by your gold, the item's daily sales and the cheap stock.
Before buying, the bot re-checks the live price in game and the Total on the buy screen.

Pacing, so it looks like a person and not a script:
  - items in a round are bought in a shuffled order, with a few seconds of "reading" between
  - between rounds it waits for new price data (about 17 min past each hour) plus a random delay
  - while waiting it sometimes browses a category or searches something it is not buying,
    at random intervals of a few minutes, and otherwise leaves the mouse alone
  - every so often it takes a longer break (a few minutes) and it stops after MAX_HOURS
"""

import argparse
import random
import re
import sys
import time

import mss

import ah_bot as bot
import ah_ui
import ah_vision as vis
import human
import trade_script as ts

MAX_BUYS_PER_ROUND = 4
MAX_SPEND = 50 * 100           # HARD RULE: never pay more than 50 silver in one purchase (copper)
MAX_HOURS = 3.0                # stop after this long, like a person ending a session
BROWSE_EVERY = (150, 420)      # seconds between idle looks at the auction house while waiting
DATA_MINUTE = 17               # new price data appears about this many minutes past the hour
CATEGORIES = ["Trade Goods", "Consumables", "Recipes", "Miscellaneous", "Ammo", "Containers"]
LOOK_AROUND = ["Linen Cloth", "Copper Ore", "Silk Cloth", "Light Leather", "Peacebloom",
               "Wool Cloth", "Iron Ore", "Mageroyal", "Medium Leather", "Briarthorn"]

live = False


def say(text):
    print(time.strftime("%H:%M:%S ") + text, flush=True)


def wait(seconds):
    """Sleep in small steps (F6 still stops at once: it exits the process)."""
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(min(1.0, end - time.time()))


def reading_pause():
    """The few seconds a person spends looking at a result list or a price."""
    wait(human.lognormal(2.2, 0.45, 0.8, 7.0))


def wait_for_results(win, lay, name, old, timeout=15):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        time.sleep(0.8)
        rows = win.results(lay)
        names = [r[1] for r in rows]
        if any("search" in n.lower() for n in names):
            continue
        if bot.best_row(rows, name):
            return rows
        if names and names != old and names == last:
            return rows
        last = names
    return win.results(lay)


def scroll(pos, ticks):
    human.move_to(pos)
    for _ in range(abs(ticks)):
        human.mouse.scroll(0, -1 if ticks > 0 else 1)
        time.sleep(human.lognormal(0.12, 0.4, 0.05, 0.4))


# ---------------------------------------------------------------- screens
def to_browse(win):
    """Make sure the Buy tab's result list is showing (Back out of an item, click the Buy tab)."""
    win.read()
    lay = win.browse_layout()
    if lay:
        return lay
    back = win.find(r"^Back$", above=win.bottom_tabs_y)
    if back:
        human.click((back.cx, back.cy))
        time.sleep(0.8)
        win.read()
        lay = win.browse_layout()
        if lay:
            return lay
    tab = win.tab("Buy")
    s = win.scale
    human.click((tab.cx, tab.cy) if tab else (win.tx - int(608 * s), win.ty + int(550 * s)))
    time.sleep(0.9)
    win.read()
    return win.browse_layout()


def search(win, lay, name):
    old = [r[1] for r in win.results(lay)]
    human.type_into(lay["search_box"], name)
    human.click(lay["search_button"])
    return wait_for_results(win, lay, name, old)


# ---------------------------------------------------------------- buying
def buy_one(sct, win, p):
    """Search for one pick and buy up to its quantity if the live price is still good. Returns copper spent."""
    name, most, qty = p["name"], min(p["most"], MAX_SPEND), p["qty"]
    qty = min(qty, MAX_SPEND // max(1, most))
    if qty < 1:
        say(f"   {name}: one costs over the 50s limit; skipping")
        return 0
    s = win.scale
    lay = to_browse(win)
    if not lay:
        say("   cannot find the Buy tab's search box; skipping")
        return 0
    say(f"Search {name} (want {qty}, pay at most {ts.money(most)} each, resell ~{ts.money(p['target'])})")
    rows = search(win, lay, name)
    reading_pause()
    row = bot.best_row(rows, name)
    if not row:
        say(f"   {name} not in the results")
        return 0
    _, read_name, price, centre, _ = row
    if price is None or price > most:
        say(f"   live price {vis.money_str(price)} is over {ts.money(most)}: the dip is gone, skipping")
        return 0
    human.click(centre)
    time.sleep(human.lognormal(1.2, 0.25, 0.8, 2.2))
    win.read()
    qbox = win.find(r"^Quantity", above=win.bottom_tabs_y)
    if qbox:
        human.type_into((qbox.x2 + int(84 * s), qbox.cy), qty, clear=6)
        time.sleep(human.lognormal(0.9, 0.3, 0.5, 1.8))
        win.read()
    else:
        qty = 1
    total_lbl = win.find(r"^Total", above=win.bottom_tabs_y)
    total = vis.read_money(ah_ui.grab(sct, total_lbl.x2 + 4, total_lbl.cy - int(10 * s), int(220 * s), int(20 * s))) \
        if total_lbl else None
    btn = win.find(r"^(Buy( ?Now| ?out| ?It)?|Purchase)$", above=win.bottom_tabs_y - int(10 * s), pick="last")
    if total is None or not btn:
        say(f"   cannot read the Total or find the Buy button; not buying blind")
        win.dump("hold_no_total")
        return 0
    if total > MAX_SPEND:
        say(f"   total {vis.money_str(total)} is over the 50s hard limit; not buying")
        return 0
    if total > qty * most:
        say(f"   total {vis.money_str(total)} for {qty} is over {ts.money(qty * most)}; not buying")
        return 0
    reading_pause()
    if not live:
        say(f"   PRACTICE: would buy {qty} x {read_name} for {vis.money_str(total)} now")
        return 0
    before_gold = win.wallet()
    bot.countdown(f"BUY {qty} x {read_name} for {vis.money_str(total)}")
    human.click((btn.cx, btn.cy))
    time.sleep(human.lognormal(1.2, 0.2, 0.9, 2.0))
    seen = {t.text for t in win.texts}
    win.read()
    confirm = win.find(r"^(Confirm|Accept|Yes|Okay|OK|Buy Now|Purchase)$")
    if confirm and confirm.text not in seen:
        human.click((confirm.cx, confirm.cy))
        time.sleep(human.lognormal(1.3, 0.2, 0.9, 2.2))
    win.read()
    after_gold = win.wallet()
    paid = (before_gold - after_gold) if before_gold is not None and after_gold is not None else None
    if paid is not None and paid <= 0:
        say(f"   gold did not go down ({ts.money(before_gold)}): the buy did not go through")
        win.dump("hold_buy_failed")
        return 0
    paid = paid if paid is not None else total
    ts.bought(name, qty, paid, target=p["target"], expected=p["est"])
    say(f"   BOUGHT {qty} x {name} for {ts.money(paid)} (in your mailbox)")
    return paid


# ---------------------------------------------------------------- idle
def look_around(win):
    """Something a person does while waiting: browse a category or check a price, then leave it."""
    lay = to_browse(win)
    if not lay:
        return
    if random.random() < 0.5:
        cat = win.find("^" + random.choice(CATEGORIES) + "$", left_of=lay["search_box"][0])
        if cat:
            say(f"(looking at {cat.text})")
            human.click((cat.cx, cat.cy))
            reading_pause()
            if random.random() < 0.6:
                scroll((lay["name_x"][0] + random.randint(40, 200), lay["row1_y"] + random.randint(60, 220)),
                       random.randint(2, 6))
                reading_pause()
            return
    name = random.choice(LOOK_AROUND)
    say(f"(checking the price of {name})")
    search(win, lay, name)
    reading_pause()


def wait_for_data(win, until):
    """Wait until `until`, with occasional looks at the auction house."""
    next_look = time.time() + random.uniform(*BROWSE_EVERY)
    while time.time() < until:
        if time.time() >= next_look and until - time.time() > 60:
            look_around(win)
            next_look = time.time() + random.uniform(*BROWSE_EVERY)
        wait(min(5, until - time.time()))


def next_data_time():
    """A random moment a little after the next hourly price update."""
    now = time.time()
    lt = time.localtime(now)
    t = now - lt.tm_min * 60 - lt.tm_sec + DATA_MINUTE * 60
    if t <= now + 120:
        t += 3600
    return t + random.uniform(60, 600)


# ---------------------------------------------------------------- main
def main():
    global live
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="really click Buy (default: practice)")
    ap.add_argument("--hours", type=float, default=MAX_HOURS)
    a = ap.parse_args()
    live = a.live
    say(f"Buy-and-hold bot, {'LIVE: really buys' if live else 'PRACTICE: everything except the Buy click'}; "
        f"stops after {a.hours:g} h")
    bot.arm_hotkey()
    bot.wait_for_start("start")
    stop_at = time.time() + a.hours * 3600
    with mss.mss() as sct:
        win = ah_ui.AHWindow(sct)
        fresh = True
        while time.time() < stop_at:
            if not win.locate():
                say("auction house window not on screen; waiting for it to be opened")
                while not win.locate():
                    wait(5)
            win.read()
            gold = win.wallet()
            if not gold:
                say("cannot read your gold at the bottom of the window; trying again in a minute")
                wait(60)
                continue
            picks = ts.scan_flips(gold, MAX_BUYS_PER_ROUND, fresh=fresh)
            fresh = True
            random.shuffle(picks)
            spent = 0
            for p in picks:
                if time.time() >= stop_at:
                    break
                spent += buy_one(sct, win, p)
                wait(human.lognormal(4.0, 0.5, 1.5, 15))
            if picks:
                say(f"round done: spent {ts.money(spent)}")
            if random.random() < 0.2:
                brk = random.uniform(180, 600)
                say(f"taking a {brk / 60:.0f} min break")
                wait(brk)
            until = min(stop_at, next_data_time())
            say(f"next price check at {time.strftime('%H:%M', time.localtime(until))}")
            wait_for_data(win, until)
    say("session over")


if __name__ == "__main__":
    main()
