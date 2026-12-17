"""
One-off end-to-end test of the auction house bot, with almost no gold at risk.

  1. Pull the latest price data and pick a busy item that costs 1-2 copper.
  2. In game: search it, check the live price is still 1-2 copper, buy ONE.
  3. Check the gold display went down by what was paid.
  4. List that one item again at the same unit price (8 Hours).
  5. Stop and print a pass/fail report (also saved to test_once_result.json).

Run:  python test_once.py
First time it runs calibration (hover each button, press F8). Then open the auction house
and your bags, and press F10 to start. Esc stops at any point.
"""

import json
import sys
import time

import keyboard
import mss

import ah_bot as bot
import ah_vision as vis
import trade_script as ts

MAX_PRICE = 2                  # copper: the most this test will pay for one item
CANDIDATES = 5                 # cheap items to try, in order, until one is really 1-2c in game
RESULT = bot.HERE / "test_once_result.json"

steps = []


def log(step, ok, detail):
    steps.append({"step": step, "ok": ok, "detail": detail})
    print(f"[{'OK' if ok else 'FAIL'}] {step}: {detail}")


def finish():
    passed = all(s["ok"] for s in steps)
    RESULT.write_text(json.dumps({"passed": passed, "time": time.ctime(), "steps": steps}, indent=2),
                      encoding="utf-8")
    print("\n" + ("TEST PASSED" if passed else "TEST FAILED") + f"  (saved to {RESULT.name})")
    sys.exit(0 if passed else 1)


def cheap_items():
    """Busy, non-gear items whose cheapest price in the latest data is 1-2 copper."""
    items, t = ts.load_market(fresh=True)
    age = (time.time() - t) / 60
    picks = [i for i in items.values()
             if not i["gear"] and i["ask"] and 1 <= i["ask"] <= MAX_PRICE
             and sum(v or 0 for v in i["sold24"]) >= 100]
    picks.sort(key=lambda i: -sum(v or 0 for v in i["sold24"]))
    return picks[:CANDIDATES], age, len(items)


def wait_for_start():
    print(f"\nOpen the auction house (Buy tab) and your bags, click into the game, then press F10. Esc quits.")
    while True:
        ev = keyboard.read_event()
        if ev.event_type == "down" and ev.name == "f10":
            return
        if ev.event_type == "down" and ev.name == "esc":
            sys.exit("Stopped before starting. Nothing bought.")


def main():
    if not bot.LAYOUT.exists():
        print("No calibration yet, doing it now.")
        bot.calibrate()
    lay = bot.load_layout()

    # 1. data
    try:
        picks, age, n = cheap_items()
    except SystemExit as e:
        log("pull price data", False, str(e))
        finish()
    log("pull price data", age <= ts.MAX_SNAPSHOT_AGE_H * 60,
        f"{n} items, data is {age:.0f} min old; {len(picks)} busy items at 1-2c: "
        + ", ".join(f"{p['name']} ({ts.money(p['ask'])})" for p in picks))
    if not picks:
        finish()

    wait_for_start()
    keyboard.add_hotkey("esc", bot.quit_bot)
    bot.running = True

    with mss.mss() as sct:
        if not lay.locate(sct):
            log("find auction house window", False, "not on screen; open it and run again")
            finish()
        log("find auction house window", True, f"moved {lay.dx:+d},{lay.dy:+d} px since calibration")
        gold_before = bot.wallet(sct, lay)
        log("read gold", gold_before is not None, ts.money(gold_before or 0))

        # 2. search and buy one
        bought = None
        for p in picks:
            if bot.stopped():
                break
            name = p["name"]
            rows = bot.search(sct, lay, name)
            row = bot.best_row(rows, name)
            if not row:
                print(f"   {name}: not found in results (read {[r[1] for r in rows[:5]]})")
                continue
            _, read_name, price, centre, icon = row
            bot.save_icon(name, icon)
            if price is None or price > MAX_PRICE:
                print(f"   {name}: live price {vis.money_str(price)} is over {MAX_PRICE}c, next one")
                continue
            log("search and read live price", True, f"'{read_name}' cheapest {vis.money_str(price)}")
            bot.click(centre)
            time.sleep(1.2)
            bot.type_into(lay.pt("buy_qty_box"), 1)
            time.sleep(0.8)
            total = vis.read_money(lay.line(sct, "buy_total_left", "buy_total_right"))
            if total is None or total > MAX_PRICE:
                log("read total before buying", False, f"read {vis.money_str(total)}; not buying")
                finish()
            log("read total before buying", True, vis.money_str(total))
            bot.click(lay.pt("buy_button"))
            time.sleep(1.0)
            if lay.has("buy_confirm"):
                bot.click(lay.pt("buy_confirm"))
            time.sleep(2.0)
            bought = (name, total)
            break
        if not bought:
            log("buy one cheap item", False, "none of the candidates was 1-2c in game (or Esc pressed)")
            finish()
        name, paid = bought

        # 3. gold went down?
        gold_after = bot.wallet(sct, lay)
        if gold_before is not None and gold_after is not None:
            diff = gold_before - gold_after
            log("buy one cheap item", 0 < diff <= MAX_PRICE,
                f"{name}: gold {ts.money(gold_before)} -> {ts.money(gold_after)} (paid {ts.money(diff)})")
        else:
            log("buy one cheap item", False, f"clicked Buy for {name}, but could not read gold to confirm")
        if lay.has("buy_back"):
            bot.click(lay.pt("buy_back"))

        # 4. list it again at the same price
        spot = bot.find_in_bags(sct, lay, name)
        if not spot:
            print(f"\n{name} is not in your bags (it may be in the mailbox).")
            print("Collect it, come back to the auction house with bags open, and press F10 (Esc gives up).")
            bot.running = False
            wait_for_start()
            bot.running = True
            if not lay.locate(sct):
                log("list it again", False, "auction house window not found after the mailbox trip")
                finish()
            spot = bot.find_in_bags(sct, lay, name)
        if not spot:
            log("find item in bags", False, f"{name} not found in the bag area")
            finish()
        log("find item in bags", True, f"at {spot}")
        bot.click(lay.pt("sell_tab"))
        time.sleep(0.6)
        bot.drag(spot, lay.pt("sell_slot"))
        time.sleep(1.5)
        sx, sy = lay.pt("sell_slot")
        shown = vis.read_name(bot.grab(sct, sx + 30, sy - 14, 280, 28))
        if not vis.name_matches(shown, name):
            log("put item in the Sell slot", False, f"slot shows '{shown}'")
            finish()
        log("put item in the Sell slot", True, shown)
        unit = max(1, paid)
        bot.type_into(lay.pt("sell_qty_box"), 1)
        bot.type_into(lay.pt("sell_gold"), unit // 10000)
        bot.type_into(lay.pt("sell_silver"), unit // 100 % 100)
        bot.type_into(lay.pt("sell_copper"), unit % 100)
        before_list = bot.wallet(sct, lay)
        bot.click(lay.pt("sell_create"))
        time.sleep(2.0)
        after_list = bot.wallet(sct, lay)
        gone = bot.find_in_bags(sct, lay, name) is None
        deposit = (before_list - after_list) if before_list is not None and after_list is not None else None
        log("list it again", gone or (deposit is not None and deposit > 0),
            f"1 x {name} at {ts.money(unit)}; deposit {ts.money(deposit) if deposit is not None else '?'}; "
            f"{'gone from bags' if gone else 'still seen in bags'}")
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
