"""
One-off end-to-end test of the auction house bot, with almost no gold at risk. No calibration:
it finds the auction house window and its buttons on screen by itself.

  1. Pull the latest price data and pick the busiest item that costs 1-2 copper.
  2. In game: Buy tab, type its name in the Search box, click Search, wait for the results,
     check the live price is still 1-2 copper, select it, buy ONE. Only this one item is tried.
  3. Check the gold display went down by what was paid.
  4. Sell tab: put that item in the slot, list ONE at the same unit price.
  5. Stop and print a pass/fail report (also saved to test_once_result.json).

Run:  .venv\\Scripts\\python.exe test_once.py              (buy one, then sell it)
      .venv\\Scripts\\python.exe test_once.py --sell-only  (only sell one you already have)
Open the auction house and your bags, click into the game, press F6 to start.
Press F6 again at any time to stop. 5 second countdown before Buy and before Create Auction.
"""

import json
import re
import sys
import time

import cv2

import mss

import ah_bot as bot
import ah_ui
import ah_vision as vis
import trade_script as ts

MAX_PRICE = 2                  # copper: the most this test will pay for one item
CANDIDATES = 5
RESULT = bot.HERE / "test_once_result.json"
ICONS = bot.HERE / "icons"
bot.COUNTDOWN = 5
SELL_ONLY = "--sell-only" in sys.argv
SELL_NAME = "Crafted Heavy Shot" if SELL_ONLY else None   # what the earlier test runs bought    # skip buying: list one you already bought (e.g. after the mailbox)

steps = []


def log(step, ok, detail):
    steps.append({"step": step, "ok": ok, "detail": detail})
    print(f"[{'OK' if ok else 'FAIL'}] {step}: {detail}", flush=True)


def save():
    RESULT.write_text(json.dumps({"passed": bool(steps) and all(s["ok"] for s in steps), "time": time.ctime(),
                                  "steps": steps}, indent=2), encoding="utf-8")


def finish():
    save()
    passed = all(s["ok"] for s in steps)
    print("\n" + ("TEST PASSED" if passed else "TEST FAILED") + f"  (saved to {RESULT.name})", flush=True)
    sys.exit(0 if passed else 1)


def fail(step, detail, win=None, shot=None):
    if win is not None:
        path = win.dump(shot or step.replace(" ", "_"))
        detail += f" | screenshot {path.name} | text seen: {win.texts_str()}"
    log(step, False, detail)
    finish()


def cheap_items():
    items, t = ts.load_market(fresh=True)
    age = (time.time() - t) / 60
    picks = [i for i in items.values()
             if not i["gear"] and i["ask"] and 1 <= i["ask"] <= MAX_PRICE
             and sum(v or 0 for v in i["sold24"]) >= 100]
    picks.sort(key=lambda i: -sum(v or 0 for v in i["sold24"]))
    return picks[:CANDIDATES], age, len(items)


def wait_for_results(win, lay, name, old, timeout=15):
    """After clicking Search: wait until the list shows the new results (not 'Searching...' or the old list)."""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        time.sleep(0.8)
        rows = win.results(lay)
        names = [r[1] for r in rows]
        if any("search" in n.lower() for n in names):
            continue                                  # still 'Searching...'
        if bot.best_row(rows, name):
            return rows
        if names and names != old and names == last:
            return rows                               # new list, stable for two reads, but no match
        last = names
    return win.results(lay)


def act(text, pos):
    print(f"   -> {text} at {pos}", flush=True)
    bot.click(pos)


def screen_texts(sct, mon, mask_rect=None):
    """Text on the whole game screen (auction house window blanked out): [(text, x1, y1, x2, y2)]."""
    shot = ah_ui.grab(sct, mon["left"], mon["top"], mon["width"], mon["height"])
    if mask_rect:
        l, t, w, h = mask_rect
        shot[max(0, t - mon["top"]):t - mon["top"] + h, max(0, l - mon["left"]):l - mon["left"] + w] = 0
    res, _ = vis.ocr()(shot)
    out = []
    for box, txt, sc in res or []:
        if float(sc) >= 0.5:
            xs, ys = [q[0] for q in box], [q[1] for q in box]
            out.append((str(txt), mon["left"] + min(xs), mon["top"] + min(ys), mon["left"] + max(xs), mon["top"] + max(ys)))
    return shot, out


def find_in_bags(sct, win, icon, name):
    """
    Find the item in the open bags, never anywhere else:
      1. read the screen and find the bag window by its title (e.g. 'Combined Backpack'),
      2. inside it, list the slots that look like the item's icon,
      3. hover each; only a NEW tooltip line (not text that was already on screen) with the
         item's name counts. Nothing is clicked here.
    """
    mon = win.mon
    shot, base = screen_texts(sct, mon, win.rect())
    title = next((t for t in base if re.search(r"backpack|^bags?$|inventory", t[0], re.I)), None)
    if not title:
        print("   no bag window on screen (looked for a title like 'Backpack'). Open your bags.", flush=True)
        return None
    _, x1, y1, x2, y2 = title
    bx1, bx2 = max(mon["left"], int(x1) - 190), min(mon["left"] + mon["width"], int(x2) + 190)
    by1, by2 = int(y2) + 4, min(mon["top"] + mon["height"], int(y2) + 420)
    area = shot[by1 - mon["top"]:by2 - mon["top"], bx1 - mon["left"]:bx2 - mon["left"]]
    seen = {vis.normalise_name(t[0]) for t in base}
    for (x, y), score in vis.icon_candidates(area, icon, n=6, min_score=0.72):
        sx, sy = bx1 + x, by1 + y
        bot.move_to((sx, sy))
        time.sleep(0.8)
        rx1, ry1 = max(mon["left"], sx - 560), max(mon["top"], sy - 460)
        rx2, ry2 = min(mon["left"] + mon["width"], sx + 480), min(mon["top"] + mon["height"], sy + 300)
        crop = ah_ui.grab(sct, rx1, ry1, rx2 - rx1, ry2 - ry1)
        l, t, w, h = win.rect()                                  # never read the auction house list as a tooltip
        crop[max(0, t - ry1):max(0, t - ry1 + h), max(0, l - rx1):max(0, l - rx1 + w)] = 0
        res, _ = vis.ocr()(crop)
        new = [str(r[1]) for r in res or [] if float(r[2]) >= 0.5 and vis.normalise_name(str(r[1])) not in seen]
        hit = next((tx for tx in new if vis.name_matches(tx, name)), None)
        print(f"   hover bag slot ({sx},{sy}) look-alike {score:.2f}: " + (f"tooltip says '{hit}'" if hit else "not it"),
              flush=True)
        if hit:
            return sx, sy
    return None


def load_icon(name):
    return cv2.imread(str(ICONS / (vis.normalise_name(name).replace(" ", "_") + ".png")))


def save_detail_icon(sct, win, name):
    """On the buy screen the item's big round icon sits left of its name: keep the middle of it."""
    t = win.find(re.escape(name.split(" (")[0]), above=win.bottom_tabs_y)
    if not t:
        return
    s = win.scale
    cx, cy = t.x1 - int(41 * s), t.cy
    img = ah_ui.grab(sct, cx - int(16 * s), cy - int(16 * s), int(32 * s), int(32 * s))
    ICONS.mkdir(exist_ok=True)
    cv2.imwrite(str(ICONS / (vis.normalise_name(name).replace(" ", "_") + ".png")), img)


def main():
    # 1. data
    try:
        picks, age, n = cheap_items()
    except SystemExit as e:
        fail("pull price data", str(e))
    log("pull price data", age <= ts.MAX_SNAPSHOT_AGE_H * 60,
        f"{n} items, {age:.0f} min old; 1-2c items: " + ", ".join(f"{p['name']} ({ts.money(p['ask'])})" for p in picks))
    if not picks:
        finish()

    bot.arm_hotkey(on_stop=lambda: (log("run", False, "stopped with F6"), save()))
    bot.wait_for_start("start the test")

    with mss.mss() as sct:
        win = ah_ui.AHWindow(sct)
        if not win.locate():
            fail("find auction house window", "not on screen (looked for the red 'Scan AH' button)")
        log("find auction house window", True, f"'Scan AH' at ({win.tx},{win.ty}), scale {win.scale}")
        s = win.scale

        # 2. Buy tab, search, buy one
        win.read()
        tab = win.tab("Sell" if SELL_ONLY else "Buy")
        act("click Sell tab" if SELL_ONLY else "click Buy tab", (tab.cx, tab.cy) if tab else
            (win.tx - int((535 if SELL_ONLY else 608) * s), win.ty + int(550 * s)))
        time.sleep(0.8)
        win.read()
        lay = win.browse_layout()
        if not lay and not SELL_ONLY:
            fail("find Search box and result list", "labels Price/Name/Available/Search not found", win)
        gold_before = win.wallet()
        log("read gold", gold_before is not None, ts.money(gold_before or 0))

        if SELL_ONLY:
            name = SELL_NAME or picks[0]["name"]
            print(f"\n--sell-only: not searching or buying; listing one {name} you already have", flush=True)
            bought = (name, picks[0]["ask"] if not SELL_NAME else 2, None)
        else:
            p = picks[0]
            name = p["name"]
            print(f"\n========== BUY: {name} (price data says {ts.money(p['ask'])}) ==========", flush=True)
            print(f"[Buy 1/5] Type '{name}' into the Search box", flush=True)
            old = [r[1] for r in win.results(lay)]
            bot.type_into(lay["search_box"], name)
            print("[Buy 2/5] Click the Search button and wait for the results", flush=True)
            act("click Search", lay["search_button"])
            rows = wait_for_results(win, lay, name, old)
            print("   results: " + ("; ".join(f"{r[1]} = {vis.money_str(r[2])}" for r in rows[:8]) or "(none)"), flush=True)
            row = bot.best_row(rows, name)
            if not row:
                fail("search", f"'{name}' is not in the results", win, "not_in_results")
            _, read_name, price, centre, icon = row
            if price is None or price > MAX_PRICE:
                fail("search", f"'{read_name}' costs {vis.money_str(price)} now, over the {MAX_PRICE}c test limit", win)
            log("search", True, f"found '{read_name}', cheapest {vis.money_str(price)}")

            if SELL_ONLY:
                print("   --sell-only: not buying; selling one you already have", flush=True)
                bought = (name, price, icon)
            else:
                print(f"[Buy 3/5] Click '{read_name}' in the results", flush=True)
                act(f"select '{read_name}'", centre)
                time.sleep(1.5)
                win.read()
                win.dump("after_selecting_item")
                print("   screen now shows: " + win.texts_str(), flush=True)

                print("[Buy 4/5] Set quantity 1 and read the total", flush=True)
                qty = win.find(r"^Quantity", above=win.bottom_tabs_y)
                if qty:
                    bot.type_into((qty.x2 + int(84 * s), qty.cy), 1, clear=6)
                    time.sleep(0.8)
                    win.read()
                else:
                    print("   no Quantity box on this screen; buying the default amount", flush=True)
                total_lbl = win.find(r"^Total", above=win.bottom_tabs_y)
                total = None
                if total_lbl:
                    total = vis.read_money(ah_ui.grab(sct, total_lbl.x2 + 4, total_lbl.cy - int(10 * s), int(220 * s), int(20 * s)))
                buy_btn = win.find(r"^(Buy( ?Now| ?out| ?It)?|Purchase)$", above=win.bottom_tabs_y - int(10 * s), pick="last")
                if not buy_btn:
                    fail("buy", "no Buy / Buy Now button after selecting the item", win, "no_buy_button")
                if total is None:
                    fail("buy", "no readable Total price on the buy screen; not buying blind", win, "no_total")
                if total > MAX_PRICE:
                    fail("buy", f"total {vis.money_str(total)} is over {MAX_PRICE}c; not buying", win)

                print(f"[Buy 5/5] Press '{buy_btn.text}' (total {vis.money_str(total)})", flush=True)
                bot.countdown(f"BUYING 1 x {read_name} for {vis.money_str(total)}")
                act(f"click '{buy_btn.text}'", (buy_btn.cx, buy_btn.cy))
                time.sleep(1.5)
                before = {t.text for t in win.texts}
                win.read()
                confirm = win.find(r"^(Confirm|Accept|Yes|Okay|OK|Buy Now|Purchase)$")
                if confirm and confirm.text not in before:
                    act(f"click '{confirm.text}' to confirm", (confirm.cx, confirm.cy))
                    time.sleep(1.5)
                win.read()
                win.dump("after_buying")
                bought = (name, total, icon)
        name, paid, icon = bought

        # 3. gold went down?
        gold_after = win.wallet()
        if SELL_ONLY:
            pass
        elif gold_before is not None and gold_after is not None:
            diff = gold_before - gold_after
            log("buy one cheap item", 0 < diff <= MAX_PRICE,
                f"{name}: gold {ts.money(gold_before)} -> {ts.money(gold_after)} (paid {ts.money(diff)})")
        else:
            log("buy one cheap item", False, f"clicked Buy for {name}, could not read gold to confirm")

        # 4. list it again at the same price
        print(f"\n========== SELL: {name} at {ts.money(max(1, paid))} ==========", flush=True)
        icon = load_icon(name)
        if icon is None:
            fail("find item in bags", f"no saved picture of {name} (icons folder); buy one with the full test first")
        spot = find_in_bags(sct, win, icon, name)
        if not spot:
            print(f"\n{name} is not in your bags: auction house purchases go to the MAILBOX.", flush=True)
            print("Walk to a mailbox, take it, come back and open the auction house again with your bags open.", flush=True)
            print("The test waits for that (up to 15 min) and does not touch the mouse meanwhile. F6 stops.", flush=True)
            give_up = time.time() + 900
            while win.locate() and time.time() < give_up:          # wait for the auction house to close
                time.sleep(2)
            while not win.locate() and time.time() < give_up:      # ...and to open again
                time.sleep(2)
            time.sleep(2.0)
            if time.time() < give_up:
                spot = find_in_bags(sct, win, icon, name)
        if not spot:
            fail("find item in bags", f"{name} not found in the bags (checked each look-alike's tooltip)")
        log("find item in bags", True, f"at {spot}")
        win.read()
        tab = win.tab("Sell")
        act("click Sell tab", (tab.cx, tab.cy) if tab else (win.tx - int(535 * s), win.ty + int(548 * s)))
        time.sleep(1.0)
        win.read()
        slot = win.sell_slot()
        if not slot:
            fail("find the Sell slot", "could not find the item slot on the Sell tab", win)
        mid = win.tx - int(330 * s)

        def item_in_slot():
            win.read()
            hit = [t.text for t in win.texts if t.cx < mid and vis.name_matches(t.text, name)]
            return hit[0] if hit else None

        print(f"[Sell 1/3] Right-click {name} in the bags ({spot}) to put it in the Sell slot", flush=True)
        bot.click(spot, bot.Button.right)
        time.sleep(1.2)
        shown = item_in_slot()
        if not shown:
            print(f"   right-click did not place it; dragging it onto the slot at {slot} instead", flush=True)
            bot.drag(spot, slot)
            time.sleep(1.2)
            shown = item_in_slot()
        if not shown:
            fail("put item in the Sell slot", f"{name} did not appear in the Sell slot", win, "slot_empty")
        sl = win.sell_layout()
        if not sl:
            fail("find Sell tab boxes", "Quantity / Unit Price / Create Auction not found after placing the item", win)
        log("put item in the Sell slot", True, shown)
        unit = max(1, paid)
        print(f"[Sell 2/3] Quantity 1, unit price {ts.money(unit)}", flush=True)
        bot.type_into(sl["qty_box"], 1, clear=6)
        bot.type_into(sl["gold"], unit // 10000, clear=6)
        bot.type_into(sl["silver"], unit // 100 % 100, clear=6)
        bot.type_into(sl["copper"], unit % 100, clear=6)
        before_list = win.wallet()
        print("[Sell 3/3] Press Create Auction", flush=True)
        bot.countdown(f"LISTING 1 x {name} at {ts.money(unit)}")
        act("click Create Auction", sl["create"])
        time.sleep(2.0)
        after_list = win.wallet()
        win.read()
        win.dump("after_listing")
        deposit = before_list - after_list if before_list is not None and after_list is not None else None
        listed = not any(vis.name_matches(t.text, name) for t in win.texts if t.cx < mid)
        log("list it again", (deposit is not None and deposit > 0) or listed,
            f"1 x {name} at {ts.money(unit)}; deposit {ts.money(deposit) if deposit is not None else '?'}; "
            f"{'slot is empty again' if listed else 'item still in the slot'}")
    finish()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        main()
    except KeyboardInterrupt:
        log("run", False, "stopped with Ctrl+C")
        finish()
