"""
Human-like mouse and keyboard for the auction house bot.

Mouse: each move is one or two "strokes". A stroke follows a curve with a random bend and
a slow, smooth wander (not jitter), speeds up quickly and slows down gradually, and usually
lands a little short or long. A short corrective stroke then settles on the target.
Timing: think-time between actions is log-normal (mostly ~0.5 s, sometimes noticeably longer).
Typing: about 4 keys a second on average with uneven rhythm, slower at word starts and capitals, keys
held for a moment, and rare typos
that get noticed and fixed. Clearing a box is done by holding Backspace, like a person.
"""

import math
import random
import time

import keyboard
from pynput.mouse import Button, Controller

mouse = Controller()


# ---------------------------------------------------------------- timing
def lognormal(median, spread, lo, hi):
    return min(hi, max(lo, median * math.exp(random.gauss(0, spread))))


def think(scale=1.0):
    """The gap between one action and the next."""
    t = lognormal(0.45, 0.35, 0.18, 1.6)
    if random.random() < 0.07:                     # sometimes a person looks around first
        t += random.uniform(0.6, 1.8)
    time.sleep(t * scale)


# ---------------------------------------------------------------- mouse
def _wander(n_terms=2):
    """A smooth random curve w(t), zero at t=0 and t=1."""
    terms = [(random.uniform(-1, 1) / (k + 1), random.uniform(0, math.pi)) for k in range(n_terms)]
    return lambda t: math.sin(math.pi * t) * sum(a * math.sin((k + 1) * math.pi * t + p)
                                                 for k, (a, p) in enumerate(terms))


def _stroke(x0, y0, x1, y1, duration, bend_frac, wander_px):
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / dist, dx / dist                 # sideways direction
    bend = bend_frac * dist * random.choice((-1, 1))
    k1, k2 = random.uniform(0.15, 0.4), random.uniform(0.55, 0.85)
    c1 = (x0 + dx * k1 + nx * bend * random.uniform(0.6, 1.2), y0 + dy * k1 + ny * bend * random.uniform(0.6, 1.2))
    c2 = (x0 + dx * k2 + nx * bend * random.uniform(0.2, 0.8), y0 + dy * k2 + ny * bend * random.uniform(0.2, 0.8))
    w = _wander()
    mix = random.uniform(0.0, 0.45)                # how far the speed peak leans to the start
    end = duration
    start = time.perf_counter()
    while True:
        elapsed = time.perf_counter() - start
        u = min(1.0, elapsed / end)
        # bell-shaped speed that starts and ends at zero and peaks in the first third
        # (Beta(2,3) progress curve), blended with a symmetric one for variety
        beta = 6 * u ** 2 - 8 * u ** 3 + 3 * u ** 4
        sym = u * u * (3 - 2 * u)
        s = (1 - mix) * beta + mix * sym
        a = 1 - s
        bx = a ** 3 * x0 + 3 * a * a * s * c1[0] + 3 * a * s * s * c2[0] + s ** 3 * x1
        by = a ** 3 * y0 + 3 * a * a * s * c1[1] + 3 * a * s * s * c2[1] + s ** 3 * y1
        off = w(s) * wander_px
        mouse.position = (int(round(bx + nx * off)), int(round(by + ny * off)))
        if u >= 1.0:
            break
        time.sleep(random.uniform(0.006, 0.014))   # uneven sampling, like a real mouse report rate


def move_to(target, speed=1.0):
    """Move the mouse to target the way a hand does."""
    x0, y0 = mouse.position
    x1, y1 = float(target[0]), float(target[1])
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist < 3:
        mouse.position = (int(x1), int(y1))
        return
    # Fitts-like duration with person-to-person and moment-to-moment variation
    duration = (0.12 + 0.11 * math.log2(1 + dist / 12)) * lognormal(1.0, 0.18, 0.7, 1.5) / speed
    if dist > 60:
        # first stroke lands near, not on, the target (short or long by a few percent, a bit off-line)
        miss = random.uniform(-0.07, 0.05) * dist
        ang = math.atan2(y1 - y0, x1 - x0)
        side = random.gauss(0, 0.02 * dist)
        mx = x1 + math.cos(ang) * miss - math.sin(ang) * side
        my = y1 + math.sin(ang) * miss + math.cos(ang) * side
        _stroke(x0, y0, mx, my, duration * 0.85, random.uniform(0.04, 0.18), min(25, dist * 0.04))
        time.sleep(lognormal(0.06, 0.4, 0.02, 0.2))        # notice where the pointer is
        cx, cy = mouse.position
        _stroke(cx, cy, x1, y1, max(0.09, 0.07 + 0.03 * math.log2(1 + math.hypot(x1 - cx, y1 - cy))),
                random.uniform(0.0, 0.1), 0.6)
    else:
        _stroke(x0, y0, x1, y1, duration, random.uniform(0.03, 0.15), min(6, dist * 0.05))
    mouse.position = (int(round(x1)), int(round(y1)))


def click(pos, button=Button.left, jitter=(3, 2)):
    """Move there, settle, press for a moment, release."""
    move_to((pos[0] + random.uniform(-jitter[0], jitter[0]), pos[1] + random.uniform(-jitter[1], jitter[1])))
    time.sleep(lognormal(0.12, 0.35, 0.05, 0.35))  # aim / decide
    mouse.press(button)
    time.sleep(lognormal(0.085, 0.25, 0.045, 0.16))
    mouse.release(button)
    think(0.8)


def drag(src, dst):
    move_to(src)
    time.sleep(lognormal(0.15, 0.3, 0.07, 0.35))
    mouse.press(Button.left)
    time.sleep(lognormal(0.14, 0.3, 0.07, 0.3))
    move_to(dst, speed=0.75)
    time.sleep(lognormal(0.12, 0.3, 0.06, 0.3))
    mouse.release(Button.left)
    think(0.8)


# ---------------------------------------------------------------- keyboard
_NEIGHBOURS = {c: n for row in ("qwertyuiop", "asdfghjkl", "zxcvbnm") for i, c in enumerate(row)
               for n in [row[max(0, i - 1):i] + row[i + 1:i + 2]]}


def _press(ch, hold):
    if not (ch.isascii() and (ch.isalnum() or ch == " ")):
        keyboard.write(ch)                         # symbols such as ( : - use the layout's own shift handling
        return
    shift = ch.isupper()
    if shift:
        keyboard.press("shift")
        time.sleep(lognormal(0.06, 0.3, 0.03, 0.14))
    keyboard.press(ch.lower())
    time.sleep(hold)
    keyboard.release(ch.lower())
    if shift:
        time.sleep(lognormal(0.03, 0.4, 0.01, 0.08))
        keyboard.release("shift")


def type_text(text, typos=True):
    """Type with an uneven, person-like rhythm."""
    text = str(text)
    prev = " "
    for i, ch in enumerate(text):
        # gap before this key: longer at the start of a word, after a space, before capitals/digits
        gap = lognormal(0.085, 0.5, 0.02, 0.45)        # quick bursts and small hesitations
        if prev == " ":
            gap += lognormal(0.12, 0.5, 0.02, 0.5)
        if ch.isupper() or ch.isdigit():
            gap += lognormal(0.05, 0.5, 0.0, 0.2)
        time.sleep(gap)
        # a rare slip on a neighbouring key, noticed and fixed
        if typos and ch.isalpha() and len(text) > 6 and random.random() < 0.025 and _NEIGHBOURS.get(ch.lower()):
            wrong = random.choice(_NEIGHBOURS[ch.lower()])
            _press(wrong, lognormal(0.08, 0.25, 0.04, 0.14))
            time.sleep(lognormal(0.25, 0.4, 0.12, 0.7))
            keyboard.press_and_release("backspace")
            time.sleep(lognormal(0.15, 0.3, 0.07, 0.35))
        _press(ch, lognormal(0.085, 0.25, 0.045, 0.16))
        prev = ch


def hold_backspace(chars):
    """Clear text the way a person does: hold Backspace (one delete, a pause, then fast repeats)."""
    keyboard.press("backspace")
    time.sleep(lognormal(0.45, 0.15, 0.3, 0.65))   # the keyboard's repeat delay
    for _ in range(max(0, chars - 1)):
        keyboard.press("backspace")                # repeated key-down, as a held key sends
        time.sleep(random.uniform(0.028, 0.038))
    keyboard.release("backspace")


def type_into(pos, text, clear=30):
    """Click a box, clear it, type. clear = how many characters may be in it."""
    click(pos)
    time.sleep(lognormal(0.2, 0.3, 0.1, 0.45))
    keyboard.press_and_release("end")
    time.sleep(lognormal(0.12, 0.3, 0.06, 0.3))
    hold_backspace(clear)
    time.sleep(lognormal(0.3, 0.3, 0.15, 0.7))
    type_text(text)
    think(0.8)
