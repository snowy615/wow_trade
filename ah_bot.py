"""
Auction house bot: clicks the in-game auction house to buy dipped items and list them again.

It uses trade_script.py to decide WHAT to trade (buy-and-resell picks from hourly price data,
its money rules and its trades.json record). This file does the clicking, typing and reading.

  python ah_bot.py calibrate     once: show the bot where each button is (hover + F8)
  python ah_bot.py check         read the open AH window and print what it sees (no clicks)
  python ah_bot.py run           loop: F6 starts, F6 again stops. Practice mode: does everything
                                 except the final Buy / Create Auction clicks
  python ah_bot.py run --live    the same, but really buys and lists

Needs: pip install -r requirements.txt   (opencv-python, numpy, mss, pynput, keyboard, rapidocr_onnxruntime)
"""

import argparse
import ctypes
import json
import random
import os
import sys
import threading
import time
from pathlib import Path

try:                                   # real pixels, so mouse and screenshots agree on scaled screens
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

import cv2
import keyboard
import mss
import numpy as np
from pynput.mouse import Button, Controller

import ah_vision as vis
import trade_script as ts

HERE = Path(__file__).resolve().parent
LAYOUT = HERE / "ah_layout.json"
ANCHOR = HERE / "ah_anchor.png"
ICONS = HERE / "icons"

HOTKEY = "f6"                 # press once to start, again to stop (not bound in WoW by default)
COUNTDOWN = 5                 # seconds of warning before every Buy and Create Auction click
SCAN_EVERY = 60 * 60          # new price data appears hourly
IDLE_SLEEP = 30               # seconds between rounds
RELIST_AFTER = 8 * 3600       # an 8 Hours listing comes back unsold after this
MAX_BUYS_PER_SCAN = 5

# (key, what to hover over, required)
STEPS = [
    ("anchor", "the red 'Scan AH' button at the top right of the window (used to follow the window if it moves)", True),
    ("buy_tab", "the 'Buy' tab at the bottom of the window", True),
    ("sell_tab", "the 'Sell' tab at the bottom of the window", True),
    ("search_box", "the Search box (Buy tab)", True),
    ("search_button", "the red 'Search' button (Buy tab)", True),
    ("row1_price_left", "FIRST result row: the LEFT end of the Price column", True),
    ("row1_name_left", "FIRST result row: the line between Price and Name columns", True),
    ("row1_name_right", "FIRST result row: the RIGHT end of the Name column", True),
    ("row2", "anywhere on the SECOND result row", True),
    ("row_last", "anywhere on the LAST fully visible result row", True),
    ("buy_qty_box", "after clicking a result: the quantity box for buying", True),
    ("buy_total_left", "after clicking a result: LEFT end of the TOTAL price shown before buying", True),
    ("buy_total_right", "after clicking a result: RIGHT end of that total price", True),
    ("buy_button", "after clicking a result: the Buy / Buy Now button", True),
    ("buy_confirm", "the confirm button that pops up after Buy (press F9 if there is none)", False),
    ("buy_back", "the button that goes back to the result list (press F9 if there is none)", False),
    ("sell_slot", "Sell tab: the empty item slot (top left)", True),
    ("sell_qty_box", "Sell tab: the Quantity box", True),
    ("sell_gold", "Sell tab: the GOLD box of Unit Price", True),
    ("sell_silver", "Sell tab: the SILVER box of Unit Price", True),
    ("sell_copper", "Sell tab: the COPPER box of Unit Price", True),
    ("sell_create", "Sell tab: the 'Create Auction' button", True),
    ("sell_list_left", "Sell tab, with an item in the slot: FIRST row of the right list, LEFT end of Unit Price", True),
    ("sell_list_right", "Sell tab, same row: RIGHT end of Unit Price", True),
    ("wallet_left", "the money display at the bottom left of the window: its LEFT end", True),
    ("wallet_right", "the money display: its RIGHT end", True),
    ("bag_tl", "your open bags: the TOP LEFT corner of the slots", True),
    ("bag_br", "your open bags: the BOTTOM RIGHT corner of the slots", True),
]

mouse = Controller()
running = False
quitting = False


# ---------------------------------------------------------------- layout
class Layout:
    def __init__(self, data):
        self.p = {k: tuple(v) for k, v in data["points"].items()}
        self.anchor_box = data["anchor_box"]
        self.templ = cv2.imread(str(ANCHOR))
        self.dx = self.dy = 0

    def has(self, key):
        return key in self.p

    def pt(self, key):
        x, y = self.p[key]
        return x + self.dx, y + self.dy

    def locate(self, sct):
        """Find the AH window. True if open (and remember how far it moved since calibration)."""
        ax, ay, aw, ah = self.anchor_box
        mon = monitor_for(sct, ax, ay)
        shot = grab(sct, mon["left"], mon["top"], mon["width"], mon["height"])
        loc, _ = vis.find_template(shot, self.templ, 0.8)
        if loc is None:
            return False
        self.dx, self.dy = mon["left"] + loc[0] - ax, mon["top"] + loc[1] - ay
        return True

    def line(self, sct, left_key, right_key, half_h=10):
        (x1, y1), (x2, _) = self.pt(left_key), self.pt(right_key)
        return grab(sct, min(x1, x2), y1 - half_h, abs(x2 - x1), 2 * half_h)

    def rows(self):
        x0, y1 = self.pt("row1_price_left")
        _, y2 = self.pt("row2")
        _, yl = self.pt("row_last")
        dy = y2 - y1
        n = max(1, int(round((yl - y1) / dy)) + 1) if dy > 0 else 1
        return y1, dy, n


def load_layout():
    if not LAYOUT.exists() or not ANCHOR.exists():
        sys.exit("No layout yet. Open the auction house and run:  python ah_bot.py calibrate")
    return Layout(json.loads(LAYOUT.read_text(encoding="utf-8")))


def monitor_for(sct, x, y):
    for m in sct.monitors[1:]:
        if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
            return m
    return sct.monitors[1]


def grab(sct, left, top, width, height):
    shot = sct.grab({"left": int(left), "top": int(top), "width": max(1, int(width)), "height": max(1, int(height))})
    return np.ascontiguousarray(np.asarray(shot)[:, :, :3])


# ---------------------------------------------------------------- input
def _human(mean, sd, lo, hi):
    return min(hi, max(lo, random.gauss(mean, sd)))


def pause(lo=None, hi=None):
    """Gap between actions: always about the same (~0.4 s) but never exactly equal."""
    time.sleep(random.uniform(lo, hi) if lo is not None else _human(0.42, 0.07, 0.28, 0.6))


def _ease(t):
    # slow start, fast middle, slow finish, like a hand
    return t * t * (3 - 2 * t)


def move_to(target, speed=1.0):
    """
    Glide the mouse to target like a person: a gently curved path with a random bend,
    small wobble, speed that eases in and out, and sometimes a tiny overshoot that is corrected.
    """
    x0, y0 = mouse.position
    x1, y1 = float(target[0]), float(target[1])
    dx, dy = x1 - x0, y1 - y0
    dist = (dx * dx + dy * dy) ** 0.5
    if dist < 2:
        mouse.position = (int(x1), int(y1))
        return
    # one or two control points pushed sideways from the straight line
    nx, ny = -dy / dist, dx / dist
    bend = random.uniform(0.08, 0.22) * dist * random.choice((-1, 1))
    c1 = (x0 + dx * random.uniform(0.2, 0.4) + nx * bend, y0 + dy * random.uniform(0.2, 0.4) + ny * bend)
    c2 = (x0 + dx * random.uniform(0.6, 0.8) + nx * bend * random.uniform(0.3, 0.9),
          y0 + dy * random.uniform(0.6, 0.8) + ny * bend * random.uniform(0.3, 0.9))
    overshoot = dist > 150 and random.random() < 0.35
    end = (x1 + dx / dist * random.uniform(4, 10), y1 + dy / dist * random.uniform(4, 10)) if overshoot else (x1, y1)
    duration = (0.18 + dist / random.uniform(1400, 2200)) / speed
    steps = max(12, int(duration * 120))
    wobble = random.uniform(0.4, 1.2)
    for i in range(1, steps + 1):
        t = _ease(i / steps)
        u = 1 - t
        bx = u ** 3 * x0 + 3 * u * u * t * c1[0] + 3 * u * t * t * c2[0] + t ** 3 * end[0]
        by = u ** 3 * y0 + 3 * u * u * t * c1[1] + 3 * u * t * t * c2[1] + t ** 3 * end[1]
        if i < steps:
            bx += random.gauss(0, wobble)
            by += random.gauss(0, wobble)
        mouse.position = (int(round(bx)), int(round(by)))
        time.sleep(duration / steps * random.uniform(0.7, 1.3))
    if overshoot:                                   # notice the overshoot and settle back on the target
        time.sleep(random.uniform(0.05, 0.12))
        for i in range(1, 7):
            t = _ease(i / 6)
            mouse.position = (int(round(end[0] + (x1 - end[0]) * t)), int(round(end[1] + (y1 - end[1]) * t)))
            time.sleep(random.uniform(0.01, 0.025))
    mouse.position = (int(round(x1)), int(round(y1)))


def click(pos, button=Button.left):
    x, y = pos
    move_to((x + random.uniform(-2.5, 2.5), y + random.uniform(-1.5, 1.5)))
    time.sleep(_human(0.13, 0.03, 0.07, 0.2))      # settle on the button before pressing
    mouse.press(button)
    time.sleep(_human(0.08, 0.015, 0.05, 0.12))    # a real click is held for a moment
    mouse.release(button)
    pause()


def drag(src, dst):
    move_to(src)
    pause(0.12, 0.25)
    mouse.press(Button.left)
    pause(0.12, 0.22)
    move_to(dst, speed=0.8)
    pause(0.1, 0.2)
    mouse.release(Button.left)
    pause()


def _type_key(ch):
    """One key the way a finger presses it: shift first for capitals, key held for a moment."""
    if not (ch.isascii() and (ch.isalnum() or ch == " ")):
        keyboard.write(ch)                        # symbols such as ( : - use the layout's own shift handling
        return
    shift = ch.isupper()
    if shift:
        keyboard.press("shift")
        time.sleep(_human(0.05, 0.01, 0.03, 0.08))
    keyboard.press(ch.lower())
    time.sleep(_human(0.07, 0.015, 0.04, 0.11))
    keyboard.release(ch.lower())
    if shift:
        time.sleep(_human(0.03, 0.01, 0.01, 0.05))
        keyboard.release("shift")


def type_into(pos, text):
    """
    Click an edit box, clear it and type like a person: about 4-5 keys a second, each key held
    briefly, small random gaps, a slightly longer gap between words.
    """
    click(pos)
    time.sleep(_human(0.25, 0.05, 0.15, 0.4))
    keyboard.press_and_release("end")
    time.sleep(_human(0.12, 0.03, 0.06, 0.2))
    for _ in range(30):                           # clear what is there (WoW has no reliable select-all)
        keyboard.press_and_release("backspace")
        time.sleep(_human(0.035, 0.008, 0.02, 0.05))
    time.sleep(_human(0.3, 0.06, 0.18, 0.45))
    for ch in str(text):
        _type_key(ch)
        gap = _human(0.16, 0.04, 0.08, 0.28)
        if ch == " ":
            gap += _human(0.12, 0.05, 0.0, 0.3)
        time.sleep(gap)
    pause()


def stopped():
    return quitting


# ---------------------------------------------------------------- reading
def read_results(sct, lay, icons=False):
    """Rows of the Buy tab result list: [(row_index, name, unit_price, centre_point, icon)]."""
    y1, dy, n = lay.rows()
    xp, _ = lay.pt("row1_price_left")
    xn, _ = lay.pt("row1_name_left")
    xr, _ = lay.pt("row1_name_right")
    out = []
    for i in range(n):
        y = y1 + i * dy
        half = max(7, int(dy * 0.45))
        price = vis.read_money(grab(sct, xp, y - half, xn - xp, 2 * half))
        strip = grab(sct, xn, y - half, xr - xn, 2 * half)
        icon_w = min(strip.shape[0] + 4, strip.shape[1])     # the item icon sits at the start of the name
        name = vis.read_name(strip[:, icon_w:])
        icon = strip[:, 2:icon_w - 2].copy() if icons else None
        if name or price is not None:
            out.append((i, name, price, ((xn + xr) // 2, y), icon))
    return out


def best_row(rows, wanted):
    scored = sorted(((vis.name_score(r[1], wanted), r) for r in rows), key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.85:
        return None
    if len(scored) > 1 and scored[1][0] > scored[0][0] - 0.05 and scored[1][1][2] != scored[0][1][2]:
        # two near-identical names with different prices: too risky to guess
        return None
    # equal names (several listings of one item): take the cheapest
    same = [r for s, r in scored if s >= scored[0][0] - 0.02 and r[2] is not None]
    return min(same, key=lambda r: r[2]) if same else None


def icon_path(name):
    return ICONS / (vis.normalise_name(name).replace(" ", "_") + ".png")


def save_icon(name, icon):
    if icon is not None and icon.size:
        ICONS.mkdir(exist_ok=True)
        cv2.imwrite(str(icon_path(name)), icon)


def wallet(sct, lay):
    return vis.read_money(lay.line(sct, "wallet_left", "wallet_right", 12))


# ---------------------------------------------------------------- actions
def search(sct, lay, name):
    click(lay.pt("buy_tab"))
    pause(0.4, 0.6)
    type_into(lay.pt("search_box"), name)
    click(lay.pt("search_button"))
    time.sleep(1.8)
    return read_results(sct, lay, icons=True)


def buy(sct, lay, pick, live):
    """Buy one pick from trade_script.scan_flips. Returns True if something was bought."""
    name, qty, most = pick["name"], pick["qty"], pick["most"]
    print(f"\n[Buy] {qty} x {name}, pay at most {ts.money(most)} each")
    rows = search(sct, lay, name)
    row = best_row(rows, name)
    if not row:
        print(f"   Not found in the results (read: {[r[1] for r in rows[:6]]}). Skipped.")
        return False
    _, read_name, price, centre, icon = row
    save_icon(name, icon)
    if price is None or price > most:
        print(f"   Cheapest now {ts.money(price) if price else '?'} > limit {ts.money(most)}. Skipped: the dip is over.")
        return False
    click(centre)
    time.sleep(1.2)
    if stopped():
        return False
    type_into(lay.pt("buy_qty_box"), qty)
    time.sleep(0.8)
    total = vis.read_money(lay.line(sct, "buy_total_left", "buy_total_right"))
    if total is None:
        print("   Could not read the total price. Skipped (never buy blind).")
        return False
    if total > most * qty:
        print(f"   Total {ts.money(total)} for {qty} is over {ts.money(most * qty)}: the cheap ones ran out. Skipped.")
        return False
    if not live:
        print(f"   PRACTICE: would buy {qty} for {ts.money(total)} ({ts.money(total / qty)} each). Run with --live to buy.")
        return False
    countdown(f"BUYING {qty} x {name} for {ts.money(total)}")
    click(lay.pt("buy_button"))
    time.sleep(1.0)
    if lay.has("buy_confirm"):
        click(lay.pt("buy_confirm"))
        time.sleep(1.2)
    ts.bought(name, qty, total, pick["target"],
              (pick["target"] * (1 - ts.AH_CUT) - ts.FLIP_DEPOSIT * pick["vendor"]) * qty - total)
    print(f"   BOUGHT {qty} x {name} for {ts.money(total)}. Collect it at a mailbox; the bot lists it when it is in your bags.")
    if lay.has("buy_back"):
        click(lay.pt("buy_back"))
    return True


def find_in_bags(sct, lay, name):
    icon = cv2.imread(str(icon_path(name)))
    if icon is None:
        search(sct, lay, name)                      # learn what the item looks like from the Buy tab
        icon = cv2.imread(str(icon_path(name)))
        if icon is None:
            return None
    (x1, y1), (x2, y2) = lay.pt("bag_tl"), lay.pt("bag_br")
    area = grab(sct, x1, y1, x2 - x1, y2 - y1)
    hit = vis.find_icon(area, icon)
    return (x1 + hit[0], y1 + hit[1]) if hit else None


def sell(sct, lay, trade, live):
    """List one open trade from trades.json. Returns True if it was listed."""
    name, left = trade["item"], trade["left"]
    spot = find_in_bags(sct, lay, name)
    if not spot:
        print(f"[Sell] {name}: not in your bags (collect it from the mailbox). Skipped for now.")
        return False
    print(f"\n[Sell] {left} x {name}")
    click(lay.pt("sell_tab"))
    time.sleep(0.6)
    drag(spot, lay.pt("sell_slot"))
    time.sleep(1.5)
    sx, sy = lay.pt("sell_slot")
    shown = vis.read_name(grab(sct, sx + 30, sy - 14, 280, 28))
    if not vis.name_matches(shown, name):
        print(f"   The slot shows '{shown}', not {name}. Skipped.")
        return False
    live_price = vis.read_money(lay.line(sct, "sell_list_left", "sell_list_right"))
    if live_price is None:
        print("   Could not read the cheapest price. Skipped.")
        return False
    price, why = ts.list_price(trade, live_price)
    if not price:
        print(f"   Wait: {why}.")
        return False
    type_into(lay.pt("sell_qty_box"), left)
    type_into(lay.pt("sell_gold"), price // 10000)
    type_into(lay.pt("sell_silver"), price // 100 % 100)
    type_into(lay.pt("sell_copper"), price % 100)
    print(f"   Cheapest now {ts.money(live_price)}, listing at {ts.money(price)} each, {ts.money(price * left)} in total.")
    if not live:
        print("   PRACTICE: would press Create Auction. Run with --live to list.")
        return False
    countdown(f"LISTING {left} x {name} at {ts.money(price)} each")
    click(lay.pt("sell_create"))
    time.sleep(1.2)
    led = ts.read_ledger()
    for p in led:
        if p["id"] == trade["id"]:
            p["listed_t"], p["listed_price"] = time.time(), price
    ts.write_ledger(led)
    print("   LISTED. When it sells, record it with:  python trade_script.py sold "
          f"{trade['id']} <qty> <price>")
    return True


# ---------------------------------------------------------------- start / stop with one key
_started = threading.Event()
_on_stop = []


def _hotkey():
    """First press starts; any later press stops the program at once."""
    global running, quitting
    if not _started.is_set():
        running = True
        _started.set()
        print(f"\n[START] Working. Press {HOTKEY.upper()} again at any time to stop.")
        return
    quitting, running = True, False
    try:
        mouse.release(Button.left)
    except Exception:
        pass
    print(f"\n[STOP] {HOTKEY.upper()} pressed: stopped.")
    for f in _on_stop:
        try:
            f()
        except Exception:
            pass
    sys.stdout.flush()
    os._exit(0)


def arm_hotkey(on_stop=None):
    if on_stop:
        _on_stop.append(on_stop)
    keyboard.add_hotkey(HOTKEY, _hotkey)


def wait_for_start(what="start"):
    print(f"\nOpen the auction house (Buy tab) and your bags, click into the game, then press {HOTKEY.upper()} to {what}.")
    print(f"Press {HOTKEY.upper()} again at any time to stop.")
    _started.wait()


def countdown(action, seconds=None):
    """Say what is about to happen and wait, so there is time to stop it with the hotkey."""
    for left in range(seconds or COUNTDOWN, 0, -1):
        print(f"\r   {action} in {left:>2}s ... ({HOTKEY.upper()} stops)   ", end="", flush=True)
        time.sleep(1)
    print(f"\r   {action} now.                                   ")


# ---------------------------------------------------------------- loop
def run(live):
    lay = load_layout()
    cfg = json.loads(ts.SETTINGS.read_text(encoding="utf-8")) if ts.SETTINGS.exists() else {"gold": 0}
    print(f"Auction house bot ({'LIVE: really buys and lists' if live else 'PRACTICE: no Buy / Create Auction clicks'})")
    arm_hotkey()
    wait_for_start()
    last_scan = 0.0
    with mss.mss() as sct:
        while not quitting:
            if not lay.locate(sct):
                print("[Wait] Auction house window not found. Open it (talk to the auctioneer).")
                time.sleep(5)
                continue
            gold = wallet(sct, lay) or cfg.get("gold") or 0
            # 1) list what is waiting in the bags
            for t in [p for p in ts.read_ledger() if p["left"]]:
                if time.time() - t.get("listed_t", 0) >= RELIST_AFTER:
                    sell(sct, lay, t, live)
            # 2) once an hour, buy new dips
            if time.time() - last_scan >= SCAN_EVERY:
                last_scan = time.time()
                print(f"\n[Scan] gold {ts.money(gold)}: looking for dips...")
                try:
                    picks = ts.scan_flips(gold, MAX_BUYS_PER_SCAN, fresh=True)
                except SystemExit as e:
                    print(f"[Scan] {e}")
                    picks = []
                for p in picks:
                    buy(sct, lay, p, live)
            time.sleep(IDLE_SLEEP)


# ---------------------------------------------------------------- calibrate / check
def _wait_key(keys):
    """Wait for one press of any of keys; a held key counts once."""
    while True:
        ev = keyboard.read_event(suppress=False)
        if ev.event_type == "down" and ev.name in keys:
            name = ev.name
            while True:                               # wait for the key to come back up
                ev = keyboard.read_event(suppress=False)
                if ev.event_type == "up" and ev.name == name:
                    return name


def calibrate():
    print("Calibration: show the bot where each button is.")
    print("Open the auction house (Buy tab) and your bags in the game.")
    print("For each step: move the mouse onto that spot in the game, then press F8.")
    print("F9 skips a step marked optional. To cancel, close this window or press Ctrl+C here.\n")
    points, anchor_box, last = {}, None, None
    with mss.mss() as sct:
        for n, (key, text, required) in enumerate(STEPS, 1):
            print(f"[{n}/{len(STEPS)}] {text}" + ("" if required else "  [optional: F9 skips]"))
            while True:
                k = _wait_key({"f8", "f9"})
                if k == "f9":
                    if required:
                        print("   this one is needed; put the mouse on it and press F8")
                        continue
                    print("   skipped")
                    break
                x, y = (int(v) for v in mouse.position)
                if last and abs(x - last[0]) + abs(y - last[1]) < 4:
                    print("   that is the same spot as the last step; move the mouse onto this one first")
                    continue
                points[key], last = [x, y], (x, y)
                print(f"   saved ({x}, {y})")
                if key == "anchor":
                    anchor_box = [x - 40, y - 11, 80, 22]
                    cv2.imwrite(str(ANCHOR), grab(sct, *anchor_box))
                break
    LAYOUT.write_text(json.dumps({"points": points, "anchor_box": anchor_box}, indent=2), encoding="utf-8")
    print(f"\nCalibration saved to {LAYOUT.name}.")


def check():
    lay = load_layout()
    with mss.mss() as sct:
        if not lay.locate(sct):
            sys.exit("Auction house window not found on screen.")
        print(f"Window found (moved {lay.dx:+d}, {lay.dy:+d} px since calibration). Gold: {ts.money(wallet(sct, lay) or 0)}")
        for i, name, price, _, _ in read_results(sct, lay):
            print(f"  row {i + 1:>2}: {vis.money_str(price):>10}  {name}")


def main():
    ap = argparse.ArgumentParser(description="Clicks the auction house to buy dips and list them again.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("calibrate", help="show the bot where the buttons are")
    sub.add_parser("check", help="read the open AH window, no clicks")
    r = sub.add_parser("run", help="buy and list in a loop (F6 starts, F6 again stops)")
    r.add_argument("--live", action="store_true", help="really press Buy and Create Auction")
    a = ap.parse_args()
    {"calibrate": calibrate, "check": check}.get(a.cmd, lambda: run(a.live))()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    main()
