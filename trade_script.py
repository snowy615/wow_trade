"""
WoW Forever auction house trade finder (US, Normal, Alliance by default).

It finds trades, sizes them, says the most to pay and the least to accept, and
keeps your profit record. It never touches the game: no key presses, no clicks,
no screen reading. You place the trades yourself.

Needs Python 3.9+ and nothing else. On Windows, double-click start_trade_finder.bat
for a menu. Or type commands:

  python trade_script.py scan --gold 500 --professions Leatherworking Mining
  python trade_script.py watch --gold 500 --professions Leatherworking
  python trade_script.py bought "Mystic Thick Armor Kit" 20 9g40s
  python trade_script.py sold 1 20 58s
  python trade_script.py status
  python trade_script.py backtest

Prices: https://auctionhouse.tk.gg (free hourly data from Blizzard's API).
"""

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------- settings
API = "https://auctionhouse.tk.gg/api"
MARKET = "us-2-111"          # 111 = Normal Alliance, 114 = Normal Horde, 110 = PvP Alliance
HERE = Path(__file__).resolve().parent
CACHE = HERE / ".ah_cache"
LEDGER = HERE / "trades.json"
SETTINGS = HERE / "settings.json"

AH_CUT = 0.05                # the auction house keeps 5% of every sale
DEPOSIT = 0.30               # share of vendor value set aside for lost deposits (an 8 Hours listing costs about half this)
MIN_MARGIN = 0.10            # profit needed after all fees, as a share of cost
SLIPPAGE = 0.01              # prices move before you get there: assume you pay 1% more
MIN_ACTIVE_HOURS = 15        # must have sold in at least 15 of the last 24 hours
VOLUME_SHARE = 0.05          # never hold more than 5% of what sells in a day
DEPTH_SHARE = 0.20           # never buy more than 20% of the cheap stock of a material
MAX_PER_TRADE = 0.10         # at most 10% of your gold in one trade...
SMALL_PER_TRADE = 0.25       # ...or 25% if you have under 100 gold, or nothing would be big enough
MAX_DEPLOYED = 0.60          # at most 60% of your gold tied up at once
MAX_LOSS = 0.15              # stop suggesting trades once 15% of your gold is lost
MAX_SNAPSHOT_AGE_H = 2.5     # refuse to trade on older prices

# These can only be made once per cooldown, so they are always suggested one at a time.
COOLDOWN = re.compile(r"^(Transmute|Mooncloth$|Cured Rugged Hide$|Refined Deeprock Salt$)")


def trade_cap(gold):
    return gold * (MAX_PER_TRADE if gold >= 100 * 10000 else SMALL_PER_TRADE)


def min_profit(gold):
    """Smallest profit worth the effort: 1 silver with little gold, 50 silver from 500 gold up."""
    return min(5000, max(100, gold * 0.001))


# ---------------------------------------------------------------- money
def money(copper):
    sign, c = ("-" if copper < 0 else ""), abs(int(round(copper)))
    g, s, c = c // 10000, c // 100 % 100, c % 100
    return sign + (" ".join(f"{n}{u}" for n, u in ((g, "g"), (s, "s"), (c, "c")) if n) or "0c")


def parse_money(text):
    t = text.lower().replace(" ", "").replace(",", "")
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)g)?(?:(\d+)s)?(?:(\d+)c)?", t)
    if not t or not m:
        raise argparse.ArgumentTypeError(f"write money like 2g50s or 75s10c, not {text!r}")
    g, s, c = (float(x or 0) for x in m.groups())
    value = int(round(g * 10000 + s * 100 + c))
    if value <= 0:
        raise argparse.ArgumentTypeError("money must be more than zero")
    return value


def parse_gold(text):
    """A budget: plain 500 means 500 gold; 7g99s also works."""
    return parse_money(text + "g" if re.fullmatch(r"\s*\d+(\.\d+)?\s*", text) else text)


def boxes(copper):
    c = int(round(copper))
    return f"gold {c // 10000} | silver {c // 100 % 100} | copper {c % 100}"


def copy_text(text):
    """Put text on the clipboard so it can be pasted into the search box."""
    try:
        subprocess.run(["clip" if sys.platform == "win32" else "pbcopy"],
                       input=text.encode("ascii", "ignore"), check=True, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------- data
def fetch(path, max_age_h, keep=True):
    """GET JSON, reusing a saved copy so the free API is not hammered."""
    f = CACHE / (re.sub(r"\W+", "_", path) + ".json")
    if f.exists() and time.time() - f.stat().st_mtime < max_age_h * 3600:
        return json.loads(f.read_text(encoding="utf-8"))
    req = urllib.request.Request(f"{API}/{path}", headers={"User-Agent": "ah-trade-finder/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode("utf-8")
            break
        except OSError as e:
            if attempt == 2:
                raise SystemExit(f"Could not download prices ({e}). Try again later.")
            time.sleep(3 * (attempt + 1))
    data = json.loads(raw)
    if keep:
        CACHE.mkdir(exist_ok=True)
        f.write_text(raw, encoding="utf-8")
    return data


def load_market(fresh=False):
    d = fetch(f"m/{MARKET}", 0 if fresh else 0.25)
    items = {}
    for it in d["items"]:
        row = dict(zip(d["f"], it["o"]))
        row.update(id=it["id"], name=it["name"] or f"item {it['id']}", vendor=it.get("sell") or 0,
                   gear=bool(it.get("nc")), asks24=it["s"], sold24=it["v"])
        items[it["id"]] = row
    return items, (d["t"] or 0) / 1000


def load_recipes():
    d = fetch("recipes", 24 * 7)
    vendor = {int(k): v for k, v in d["vendor"].items()}
    names = {int(k): v["name"] for k, v in d["items"].items()}
    return [r for r in d["recipes"] if r.get("item") and r.get("r")], vendor, names


def load_history(item_id, hours=720, max_age_h=24):
    d = fetch(f"m/{MARKET}/item/{item_id}?hours={hours}", max_age_h)
    return d


# ---------------------------------------------------------------- the rule (shared by scan and backtest)
def sell_target(ask, asks24, sold24):
    """A price that should sell, or None if the item trades too rarely."""
    asks = sorted(a for a in asks24 if a)
    if not ask or len(asks) < 18 or sum(1 for v in sold24 if v) < MIN_ACTIVE_HOURS:
        return None
    # Just under today's cheapest, and no higher than a low-side price for the last day,
    # so one brief spike cannot create a fake profit.
    return min(ask * 0.99, asks[int(0.4 * len(asks))])


def net_profit(unit_cost, target, vendor_value):
    """Profit per unit after the cut, also assuming one lost deposit."""
    return target * (1 - AH_CUT) - unit_cost - DEPOSIT * vendor_value


def walk_book(book, qty):
    """Real cost of buying qty units, cheapest first. None if there are not enough."""
    cost, left, top = 0, qty, 0
    for price, units, *_ in book:
        n = min(left, units)
        cost, left, top = cost + n * price, left - n, price
        if left <= 0:
            return cost, top
    return None, None


# ---------------------------------------------------------------- scan
def find_crafts(items, recipes, vendor, professions, gold, skip=()):
    wanted = {p.lower() for p in professions}
    found = []
    for r in recipes:
        out = items.get(r["item"])
        if r["prof"].lower() not in wanted or r["id"] in skip or not out or out["gear"]:
            continue
        target = sell_target(out["ask"], out["asks24"], out["sold24"])
        if not target:
            continue
        cost, cap = 0, float("inf")
        for mat, n in r["r"]:
            m = items.get(mat)
            if mat in vendor:
                cost += vendor[mat] * n
            elif m and m["ask"]:
                cost += m["ask"] * (1 + SLIPPAGE) * n
                cap = min(cap, (m["depth5"] or 0) * DEPTH_SHARE / n)
            else:
                break
        else:
            unit = cost / r["qty"]
            profit = net_profit(unit, target, out["vendor"])
            if unit <= 0 or profit < unit * MIN_MARGIN:
                continue
            sold = sum(v or 0 for v in out["sold24"])
            crafts = int(min(cap, sold * VOLUME_SHARE / r["qty"], trade_cap(gold) / cost))
            if COOLDOWN.match(r["name"]):
                crafts = min(crafts, 1)
            if crafts >= 1 and profit * crafts * r["qty"] >= min_profit(gold):
                found.append(dict(recipe=r, out=out, target=target, crafts=crafts, sold=sold,
                                  est=profit * crafts * r["qty"]))
    found.sort(key=lambda x: -x["est"])
    return found


def confirm(pick, vendor, names, gold):
    """Re-price a pick against the live order books. Returns None if the profit is not real."""
    r, crafts = pick["recipe"], pick["crafts"]
    lines, total = [], 0
    for mat, n in r["r"]:
        need = n * crafts
        if mat in vendor:
            total += vendor[mat] * need
            lines.append((names.get(mat, str(mat)), need, vendor[mat], True))
            continue
        cost, top = walk_book(load_history(mat, 72, 0.5)["book"], need)
        time.sleep(0.5)
        if cost is None:
            return None
        total += cost * (1 + SLIPPAGE)
        lines.append((names.get(mat, str(mat)), need, top * (1 + SLIPPAGE), False))
    units = crafts * r["qty"]
    unit = total / units
    profit = net_profit(unit, pick["target"], pick["out"]["vendor"])
    if profit < unit * MIN_MARGIN or profit * units < min_profit(gold):
        return None
    floor = (unit + DEPOSIT * pick["out"]["vendor"]) / (1 - AH_CUT)
    return dict(pick, mats=lines, units=units, cost=total, floor=floor, est=profit * units,
                margin=profit / unit, hours=units / max(1, pick["sold"] * 0.10) * 24)


def scan(gold, professions, limit, fresh=False, skip=()):
    picks = []
    led = read_ledger()
    realised, tied = totals(led)
    if realised < -gold * MAX_LOSS:
        print(f"STOP: you have lost {money(-realised)}, over the {MAX_LOSS:.0%} limit. No new trades.")
        return picks
    room = gold * MAX_DEPLOYED - tied
    items, t = load_market(fresh)
    age = (time.time() - t) / 3600
    print(f"\nPrices from {time.strftime('%a %H:%M', time.localtime(t))} ({age * 60:.0f} min old). "
          f"Gold {money(gold)}, tied up {money(tied)}, free for new trades {money(max(0, room))}.")
    if age > MAX_SNAPSHOT_AGE_H:
        print("These prices are too old to trade on. Try again later.")
        return picks
    recipes, vendor, names = load_recipes()
    known = sorted({r["prof"] for r in recipes})
    bad = [p for p in professions if p.lower() not in {k.lower() for k in known}]
    if bad:
        raise SystemExit(f"Unknown profession: {', '.join(bad)}. Choose from: {', '.join(known)}")
    held = {p["item"].lower() for p in led if p["left"]}
    shown, used = 0, set()
    for pick in find_crafts(items, recipes, vendor, professions, gold, skip)[: limit * 3]:
        name = pick["out"]["name"]
        if name.lower() in held or name in used:
            continue
        p = confirm(pick, vendor, names, gold)
        if not p or p["cost"] > room:
            continue
        used.add(name)
        picks.append(p)
        shown += 1
        room -= p["cost"]
        print(f"\n{shown}. Make {p['units']} x {name}   [{p['recipe']['prof']}: {p['recipe']['name']}]")
        for mat, need, top, from_vendor in p["mats"]:
            print(f"     buy {need} x {mat}, " + (f"from a vendor at {money(top)} each"
                                                   if from_vendor else f"pay at most {money(top)} each"))
        print(f"     sell at {money(p['target'])} each, never below {money(p['floor'])} (break-even)")
        print(f"     spend {money(p['cost'])}, expected profit {money(p['est'])} ({p['margin']:.0%}) after fees, "
              f"roughly {max(1, p['hours']):.0f}h to sell")
        if shown >= limit:
            break
    if not shown:
        print("\nNothing passes the profit and risk rules right now. Not trading is the right call.")
    else:
        print("\nCheck the live price in game first. If a material costs more than the limit, skip the trade.")
    return picks


# ---------------------------------------------------------------- your record
def read_ledger():
    return json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else []


def write_ledger(led):
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(led, indent=2), encoding="utf-8")
    tmp.replace(LEDGER)


def totals(led):
    realised = sum(p["got"] - p["cost"] * (p["qty"] - p["left"]) / p["qty"] for p in led)
    tied = sum(p["cost"] * p["left"] / p["qty"] for p in led)
    return realised, tied


def bought(name, qty, cost):
    led = read_ledger()
    led.append(dict(id=len(led) + 1, item=name, qty=qty, left=qty, cost=cost, got=0, t=time.time()))
    write_ledger(led)
    print(f"Saved trade {len(led)}: {qty} x {name} for {money(cost)} in total. "
          f"Break-even is {money(cost / qty / (1 - AH_CUT))} each.")


def sold(trade_id, qty, price):
    led = read_ledger()
    p = next((p for p in led if p["id"] == trade_id), None)
    if not p:
        raise SystemExit(f"There is no trade {trade_id}. Run: python trade_script.py status")
    if qty > p["left"]:
        raise SystemExit(f"Trade {trade_id} only has {p['left']} left.")
    p["left"] -= qty
    p["got"] += qty * price * (1 - AH_CUT)
    write_ledger(led)
    print(f"Saved. Profit on these {qty}: {money(qty * (price * (1 - AH_CUT) - p['cost'] / p['qty']))} after the 5% cut.")


def status():
    led = read_ledger()
    if not led:
        print("No trades saved yet.")
        return
    items, _ = load_market()
    by_name = {i["name"].lower(): i for i in items.values()}
    for p in led:
        if not p["left"]:
            continue
        unit, now = p["cost"] / p["qty"], (by_name.get(p["item"].lower()) or {}).get("ask")
        age = (time.time() - p["t"]) / 3600
        floor = unit / (1 - AH_CUT)
        advice = "not listed now" if not now else (
            f"list at {money(now * 0.99)}" if now * 0.99 >= floor else
            "wait" if age < 48 else f"stuck: cut the loss at {money(now * 0.99)}")
        print(f"{p['id']:>3}. {p['left']} x {p['item']}: cost {money(unit)} each, break-even {money(floor)}, "
              f"cheapest now {money(now) if now else '-'}, held {age:.0f}h -> {advice}")
    realised, tied = totals(led)
    print(f"\nProfit so far {money(realised)}. Gold tied up {money(tied)}.")


# ---------------------------------------------------------------- backtest
def backtest(gold, professions, n_recipes, slip, share, delay, quiet=False, data=None):
    """Replay past prices hour by hour. Returns the result for each quarter of the history."""
    recipes, vendor, series, times = data or backtest_data(n_recipes)
    if professions:
        recipes = [r for r in recipes if r["prof"].lower() in {p.lower() for p in professions}]
    first = 24
    size = (len(times) - first) // 4
    results = []
    for w in range(4):
        window = times[first + w * size: first + (w + 1) * size]
        results.append(replay(window, gold, recipes, vendor, series, slip, share, delay))
    if not quiet:
        for i, (pnl, n, wins) in enumerate(results, 1):
            print(f"  period {i} (~{size / 24:.0f} days): {money(pnl):>14}  {n} trades, {wins} in profit")
    return results


def backtest_data(n_recipes):
    items, _ = load_market()
    recipes, vendor, _ = load_recipes()
    good = []
    for r in recipes:
        o = items.get(r["item"])
        if o and not o["gear"] and not COOLDOWN.match(r["name"]) and (o["value24"] or 0) >= 60 * 10000:
            if all(m in vendor or (m in items and items[m]["ask"]) for m, _ in r["r"]):
                good.append((o["value24"], r))
    good = [r for _, r in sorted(good, key=lambda x: -x[0])[:n_recipes]]
    ids = {r["item"] for r in good} | {m for r in good for m, _ in r["r"] if m not in vendor}
    print(f"Loading 30 days of history for {len(ids)} items (first run takes a few minutes)...")
    series = {}
    for i in sorted(ids):
        before = time.time()
        d = load_history(i)
        s = d["series"]
        series[i] = dict(vendor=d["item"]["sell"] or 0, at={
            t: (a, dep, v or 0) for t, a, dep, v in zip(s["t"], s["ask"], s["depth5"], s["sold"]) if a and dep})
        if time.time() - before > 0.15:
            time.sleep(1)                     # be gentle with a free service
    since = 1794737867000                     # sales were counted by a looser rule before this
    return good, vendor, series, sorted({t for s in series.values() for t in s["at"] if t > since})


def replay(window, gold, recipes, vendor, series, slip, share, delay):
    cash, pos, done, queue = gold, [], [], []
    hist = {r["item"]: [] for r in recipes}

    def unit_cost(r, t):
        c, cap = 0, float("inf")
        for m, n in r["r"]:
            if m in vendor:
                c += vendor[m] * n
                continue
            row = series[m]["at"].get(t)
            if not row:
                return None, 0
            c += row[0] * (1 + slip) * n
            cap = min(cap, row[1] * DEPTH_SHARE / n)
        return c / r["qty"], int(cap) * r["qty"] if cap < 1e18 else 10 ** 9

    for step, t in enumerate(window):
        for p in pos[:]:
            s = series[p["item"]]
            row, age = s["at"].get(t), step - p["step"]
            if not row or age < 1:
                continue
            prev = p["last"] or row[0]
            want = p["target"] if age <= 6 else min(p["target"], prev * 0.99)
            if age <= 48:
                want = max(want, p["floor"])  # hold for break-even for two days, then cut the loss
            if row[2] and row[0] >= want:     # sells only when nothing cheaper is left
                n = min(p["left"], int(row[2] * share))
                got = n * want * (1 - AH_CUT)
                cash, p["got"], p["left"] = cash + got, p["got"] + got, p["left"] - n
            if age % 24 == 0 and p["left"]:
                fee = DEPOSIT * s["vendor"] * p["left"]
                cash, p["got"] = cash - fee, p["got"] - fee
            p["last"] = row[0]
            if not p["left"]:
                pos.remove(p)
                done.append(p)
        ready, queue = [q for q in queue if q[0] <= step], [q for q in queue if q[0] > step]
        for _, r, target, want in ready:
            c, cap = unit_cost(r, t)
            vend = series[r["item"]]["vendor"]
            if c is None or c <= 0 or net_profit(c, target, vend) < c * MIN_MARGIN:
                continue
            n = min(want, cap, int(max(0, cash - gold * (1 - MAX_DEPLOYED)) / c))
            n -= n % r["qty"]
            if n <= 0 or net_profit(c, target, vend) * n < min_profit(gold):
                continue
            cash -= n * c
            pos.append(dict(item=r["item"], step=step, cost=n * c, left=n, target=target, got=0.0, last=None,
                            floor=(c + DEPOSIT * vend) / (1 - AH_CUT)))
        busy = {p["item"] for p in pos} | {q[1]["item"] for q in queue}
        for item, h in hist.items():
            h.append(series[item]["at"].get(t))
            del h[:-24]
        for r in recipes:
            h = hist[r["item"]]
            if r["item"] in busy or len(h) < 24 or not h[-1]:
                continue
            target = sell_target(h[-1][0], [x and x[0] for x in h], [x and x[2] for x in h])
            c, _ = unit_cost(r, t)
            if target and c and net_profit(c, target, series[r["item"]]["vendor"]) >= c * MIN_MARGIN:
                vol = sum(x[2] for x in h if x)
                queue.append((step + delay, r, target, int(min(vol * VOLUME_SHARE, trade_cap(gold) / c))))
                busy.add(r["item"])
    for p in pos:                             # whatever is left is dumped 10% under the last price
        p["got"] += p["left"] * (p["last"] or 0) * 0.9 * (1 - AH_CUT)
        cash += p["left"] * (p["last"] or 0) * 0.9 * (1 - AH_CUT)
        done.append(p)
    return cash - gold, len(done), sum(p["got"] > p["cost"] for p in done)


# ---------------------------------------------------------------- menu (used when started with no command)
def ask(prompt, convert, default=None):
    while True:
        text = input(prompt).strip()
        if not text and default is not None:
            return default
        try:
            return convert(text)
        except (ValueError, argparse.ArgumentTypeError) as e:
            print(f"  Please try again: {e}")


def whole(text):
    if not text.isdigit() or int(text) < 1:
        raise ValueError("type a whole number, 1 or more")
    return int(text)


def show_name(name):
    print(f"   Search for: {name}" + ("   (copied: press Ctrl+V in the Search box)" if copy_text(name) else ""))


def yes(prompt):
    return input(prompt + " (y/n): ").strip().lower().startswith("y")


def buy_guide(p, cfg):
    """Walk through one trade on the Buy tab, deciding from the live prices you read out."""
    r, out = p["recipe"], p["out"]
    if not yes(f"\nCan your character make {out['name']} (recipe and skill)?"):
        cfg["skip"].append(r["id"])
        save_settings(cfg)
        print("OK, it will not be suggested again.")
        return
    need_back = p["target"] * (1 - AH_CUT) - DEPOSIT * out["vendor"]
    budget = need_back / (1 + MIN_MARGIN) * p["units"]     # most all materials may cost together
    print("\nFirst check the selling price. On the Buy tab:")
    show_name(out["name"])
    live = ask("   Cheapest price for ONE (e.g. 58s): ", parse_money)
    if live < p["target"]:
        need_back = live * 0.99 * (1 - AH_CUT) - DEPOSIT * out["vendor"]
        budget = need_back / (1 + MIN_MARGIN) * p["units"]
        print("   Lower than expected, so the limits below are tighter.")
    planned = sum(n * top for _, n, top, _ in p["mats"])
    total = 0
    quotes = []
    for mat, need, top, from_vendor in p["mats"]:
        if from_vendor:
            price = ask(f"\n{need} x {mat}: sold by a vendor. Price for ONE [Enter = {money(top)}]: ", parse_money, top)
        else:
            print(f"\n{need} x {mat}, expected {money(top)} or less each")
            show_name(mat)
            price = ask(f"   Price for ONE when buying {need}: ", parse_money)
        total += price * need
        planned -= need * top
        quotes.append((mat, need, price))
        if total + planned > budget:
            print(f"\nSKIP THIS TRADE. At these prices you would not make {MIN_MARGIN:.0%} after fees. Buy nothing.")
            return
    print(f"\nGOOD TO BUY. Total {money(total)}, expected profit {money(need_back * p['units'] - total)}.")
    for mat, need, price in quotes:
        print(f"   {need} x {mat} at {money(price)} or less each")
    if yes("Did you buy everything?"):
        bought(out["name"], p["units"], ask(f"Total spent [Enter = {money(total)}]: ", parse_money, total))
        print("Collect the materials from a mailbox, craft, then choose 3 in the menu to sell.")
    else:
        print("Nothing saved.")


def sell_guide():
    """Give the exact values for the Post Auctions window."""
    status()
    led = [p for p in read_ledger() if p["left"]]
    if not led:
        return
    n = ask("Trade number to list: ", whole)
    p = next((p for p in led if p["id"] == n), None)
    if not p:
        print("That trade is not open.")
        return
    floor = p["cost"] / p["qty"] / (1 - AH_CUT)
    live = ask("On the Sell tab, put the item in the slot. Top Unit Price in the list on the right: ", parse_money)
    price = max(1, min(live - 1, int(live * 0.99)))
    if price < floor and time.time() - p["t"] < 48 * 3600:
        print(f"WAIT. Selling at {money(price)} loses gold; you need {money(floor)} to break even. Check again later.")
        return
    if price < floor:
        print("You have held this over 2 days, so take the small loss and free up the gold.")
    print(f"\n   Quantity:    {p['left']}\n   Unit Price:  {boxes(price)}\n   Duration:    8 Hours\n"
          f"   Total Price should show {money(price * p['left'])}. If it does, press Create Auction.\n"
          f"   If it all sells you receive {money(price * p['left'] * (1 - AH_CUT))}. "
          "When the gold arrives in your mailbox, choose 4.")


def save_settings(cfg):
    SETTINGS.write_text(json.dumps(cfg), encoding="utf-8")


def choose_settings():
    names = sorted({r["prof"] for r in load_recipes()[0]})
    for i, n in enumerate(names, 1):
        print(f"  {i}. {n}")

    def pick(text):
        nums = [int(x) for x in re.findall(r"\d+", text)]
        if not nums or any(not 1 <= n <= len(names) for n in nums):
            raise ValueError(f"type numbers from 1 to {len(names)}, e.g. 8 10")
        return [names[n - 1] for n in dict.fromkeys(nums)]

    cfg = dict(professions=ask("Numbers of your professions (e.g. 8 10): ", pick),
               gold=ask("How much gold can you trade with? (e.g. 500 or 7g99s) ", parse_gold), skip=[])
    save_settings(cfg)
    return cfg


def menu():
    print("WoW auction trade finder. It suggests trades; you place them in the game.")
    cfg = json.loads(SETTINGS.read_text(encoding="utf-8")) if SETTINGS.exists() else choose_settings()
    while True:
        print(f"\n--- {', '.join(cfg['professions'])} | {money(cfg['gold'])} ---\n"
              "1. Find a trade and buy (guided)\n2. Check every hour\n3. List something for sale (guided)\n"
              "4. Something sold\n5. My trades and profit\n6. Change professions or gold\n7. Quit")
        choice = input("Choose 1-7: ").strip()
        try:
            if choice == "1":
                picks = scan(cfg["gold"], cfg["professions"], 5, skip=cfg["skip"])
                if picks:
                    n = ask("Number of the trade to do [Enter = none]: ", whole, 0)
                    if 1 <= n <= len(picks):
                        buy_guide(picks[n - 1], cfg)
            elif choice == "2":
                watch(cfg["gold"], cfg["professions"], 5, cfg["skip"])
            elif choice == "3":
                sell_guide()
            elif choice == "4":
                status()
                sold(ask("Trade number: ", whole), ask("How many sold? ", whole),
                     ask("Price for ONE, before the 5% cut (e.g. 58s): ", parse_money))
            elif choice == "5":
                status()
            elif choice == "6":
                cfg = choose_settings()
            elif choice == "7":
                return
        except SystemExit as e:
            print(e)
        except KeyboardInterrupt:
            print("\nBack to the menu.")


def watch(gold, professions, limit, skip=()):
    print("Scanning once an hour. Press Ctrl+C to stop.")
    while True:
        try:
            scan(gold, professions, limit, fresh=True, skip=skip)
        except SystemExit as e:
            print(f"{e} Will retry next hour.")
        print("\a", end="", flush=True)
        # new prices appear about 17 minutes past each hour
        time.sleep((20 * 60 - time.time() % 3600) % 3600 or 3600)


# ---------------------------------------------------------------- command line
def main():
    def qty(text):
        n = int(text)
        if n <= 0:
            raise argparse.ArgumentTypeError("must be 1 or more")
        return n

    ap = argparse.ArgumentParser(description="Finds auction house trades. You place them yourself.")
    sub = ap.add_subparsers(dest="cmd")
    for name, text in (("scan", "find trades now"), ("watch", "scan every hour"), ("backtest", "test on past prices")):
        s = sub.add_parser(name, help=text)
        s.add_argument("--gold", type=parse_gold, default=500 * 10000, help="your budget, e.g. 500 or 7g99s")
        s.add_argument("--professions", nargs="+", default=[], help="e.g. Leatherworking Mining")
        if name == "backtest":
            s.add_argument("--recipes", type=qty, default=90)
        else:
            s.add_argument("--limit", type=qty, default=5, help="most trades to show")
    s = sub.add_parser("bought", help="save what you spent on a trade")
    s.add_argument("item")
    s.add_argument("qty", type=qty)
    s.add_argument("total", type=parse_money, help="total spent, e.g. 9g40s")
    s = sub.add_parser("sold", help="save a sale")
    s.add_argument("trade", type=int)
    s.add_argument("qty", type=qty)
    s.add_argument("price", type=parse_money, help="price for ONE, before the 5%% cut")
    sub.add_parser("status", help="open trades and profit")
    a = ap.parse_args()

    if not a.cmd:
        return menu()
    if a.cmd in ("scan", "watch") and not a.professions:
        raise SystemExit("Add your professions, e.g. --professions Leatherworking Mining\n"
                         "Plain buy-low, sell-high lost gold in testing, so only crafting trades are suggested.")
    if a.cmd == "scan":
        scan(a.gold, a.professions, a.limit)
    elif a.cmd == "watch":
        watch(a.gold, a.professions, a.limit)
    elif a.cmd == "backtest":
        data = backtest_data(a.recipes)
        for label, slip, share, delay in (("Normal assumptions", 0.01, 0.10, 1),
                                          ("Harsh: pay 5% more, half the sales, 3h late", 0.05, 0.05, 3)):
            print(f"\n{label}, starting with {money(a.gold)} each period:")
            backtest(a.gold, a.professions, a.recipes, slip, share, delay, data=data)
        print("\nPast results are estimates from hourly snapshots and do not promise future profit.")
    elif a.cmd == "bought":
        bought(a.item, a.qty, a.total)
    elif a.cmd == "sold":
        sold(a.trade, a.qty, a.price)
    else:
        status()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):   # Windows consoles can crash on unusual characters
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped.")
