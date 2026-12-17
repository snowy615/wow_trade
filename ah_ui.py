"""
Finds the auction house window and its buttons on screen by itself (no calibration):
the red 'Scan AH' button locates the window, and text recognition finds the labels and
buttons (Search, Price/Name/Available, Buy/Sell tabs, Quantity, Unit Price, Create Auction...).
"""

import re
import time
from pathlib import Path

import cv2
import numpy as np

import ah_vision as vis

HERE = Path(__file__).resolve().parent
SCAN_AH = cv2.imread(str(HERE / "assets" / "scan_ah.png"))
DEBUG = HERE / "debug"


def grab(sct, left, top, width, height):
    shot = sct.grab({"left": int(left), "top": int(top), "width": max(1, int(width)), "height": max(1, int(height))})
    return np.ascontiguousarray(np.asarray(shot)[:, :, :3])


class Text:
    def __init__(self, text, x1, y1, x2, y2):
        self.text, self.x1, self.y1, self.x2, self.y2 = text, x1, y1, x2, y2

    @property
    def cx(self):
        return (self.x1 + self.x2) // 2

    @property
    def cy(self):
        return (self.y1 + self.y2) // 2

    def __repr__(self):
        return f"'{self.text}'@({self.cx},{self.cy})"


class AHWindow:
    def __init__(self, sct):
        self.sct = sct
        self.tx = self.ty = None           # top-left of the 'Scan AH' button, screen coords
        self.texts = []

    # ------------------------------------------------------------ locate
    def _monitors(self):
        return self.sct.monitors[1:] or [self.sct.monitors[0]]

    def locate(self):
        """Find the window. Returns True if the auction house is open on some screen."""
        for mon in self._monitors():
            shot = grab(self.sct, mon["left"], mon["top"], mon["width"], mon["height"])
            best = (0.0, None, 1.0)
            for scale in (1.0, 0.9, 1.1, 0.8, 1.25, 0.7, 1.5):
                t = SCAN_AH if scale == 1.0 else cv2.resize(SCAN_AH, None, fx=scale, fy=scale)
                r = cv2.matchTemplate(shot, t, cv2.TM_CCOEFF_NORMED)
                _, score, _, loc = cv2.minMaxLoc(r)
                if score > best[0]:
                    best = (score, loc, scale)
                if score > 0.9:
                    break
            if best[0] >= 0.75:
                self.tx, self.ty, self.scale = mon["left"] + best[1][0], mon["top"] + best[1][1], best[2]
                self.mon = mon
                return True
        return False

    def rect(self):
        s = self.scale
        left, top = self.tx - int(680 * s), self.ty - int(25 * s)
        m = self.mon
        left, top = max(m["left"], left), max(m["top"], top)
        right = min(m["left"] + m["width"], self.tx + int(150 * s))
        bottom = min(m["top"] + m["height"], self.ty + int(580 * s))
        return left, top, right - left, bottom - top

    # ------------------------------------------------------------ read
    def read(self):
        """Text recognition over the whole window. Keeps a list of Text in screen coords."""
        left, top, w, h = self.rect()
        img = grab(self.sct, left, top, w, h)
        res, _ = vis.ocr()(img)
        self.texts = []
        for box, txt, score in res or []:
            if float(score) < 0.5:
                continue
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            self.texts.append(Text(str(txt).strip(), left + int(min(xs)), top + int(min(ys)),
                                   left + int(max(xs)), top + int(max(ys))))
        self.img, self.img_at = img, (left, top)
        return self.texts

    def find(self, pattern, below=None, above=None, right_of=None, left_of=None, pick="first"):
        rx = re.compile(pattern, re.I)
        hits = [t for t in self.texts if rx.search(t.text)
                and (below is None or t.cy > below) and (above is None or t.cy < above)
                and (right_of is None or t.cx > right_of) and (left_of is None or t.cx < left_of)]
        if not hits:
            return None
        key = {"first": lambda t: (t.cy, t.cx), "last": lambda t: (-t.cy, -t.cx),
               "left": lambda t: t.cx, "right": lambda t: -t.cx}[pick]
        return sorted(hits, key=key)[0]

    def dump(self, name):
        """Save what the window looks like, for debugging a step that failed."""
        DEBUG.mkdir(exist_ok=True)
        path = DEBUG / f"{time.strftime('%H%M%S')}_{name}.png"
        if getattr(self, "img", None) is not None:
            cv2.imwrite(str(path), self.img)
        return path

    def texts_str(self, n=40):
        return ", ".join(repr(t) for t in sorted(self.texts, key=lambda t: (t.cy, t.cx))[:n])

    # ------------------------------------------------------------ fixed places
    @property
    def bottom_tabs_y(self):
        return self.ty + int(520 * self.scale)

    def tab(self, name):
        return self.find(rf"^{name}$", below=self.bottom_tabs_y)

    def wallet(self):
        s = self.scale
        left = self.tx - int(672 * s)
        img = grab(self.sct, left + int(10 * s), self.ty + int(510 * s), int(170 * s), int(22 * s))
        return vis.read_money(img)

    # ------------------------------------------------------------ Buy tab
    def browse_layout(self):
        """Search box, Search button and result-list columns, from the visible labels."""
        price = self.find(r"^Price", above=self.bottom_tabs_y)
        name = self.find(r"^Name$", above=self.bottom_tabs_y)
        avail = self.find(r"^Avail", above=self.bottom_tabs_y)
        button = self.find(r"Search$", above=price.cy if price else None, pick="right")
        if not (price and name and avail and button):
            return None
        s = self.scale
        return dict(
            search_box=(self.tx - int(332 * s), button.cy),          # middle of the box left of 'Filter'
            search_button=(button.cx, button.cy),
            row1_y=price.cy + int(27 * s), row_h=int(20 * s),
            rows=int((self.bottom_tabs_y - 40 * s - (price.cy + 27 * s)) // (20 * s)) + 1,
            price_x=(price.x1 - int(6 * s), name.x1 - int(4 * s)),
            name_x=(name.x1 - int(4 * s), avail.x1 - int(6 * s)),
        )

    def results(self, lay):
        """[(row, name, unit_price, click_point, icon)] for the visible result rows."""
        out = []
        s = self.scale
        half = int(9 * s)
        for i in range(lay["rows"]):
            y = lay["row1_y"] + i * lay["row_h"]
            (p1, p2), (n1, n2) = lay["price_x"], lay["name_x"]
            price = vis.read_money(grab(self.sct, p1, y - half, p2 - p1, 2 * half))
            strip = grab(self.sct, n1, y - half, n2 - n1, 2 * half)
            icon_w = min(strip.shape[0] + 4, strip.shape[1])
            name = vis.read_name(strip[:, icon_w:])
            if name or price is not None:
                out.append((i, name, price, ((n1 + n2) // 2, y), strip[:, 2:icon_w - 2].copy()))
        return out

    # ------------------------------------------------------------ Sell tab
    def sell_slot(self):
        """The item slot on the Sell tab. With no item in it there is no Quantity row, so use the price label."""
        mid = self.tx - int(330 * self.scale)
        s = self.scale
        qty = self.find(r"^Quantity", left_of=mid)
        if qty:
            return qty.x1 + int(1 * s), qty.cy - int(75 * s)
        label = self.find(r"^(Buyout|Unit) Price", left_of=mid)
        if label:
            return label.cx - int(17 * s), label.cy - int(83 * s)
        tab = self.find(r"^Create Auction", left_of=mid)       # the small tab above the slot
        if tab:
            return tab.cx - int(55 * s), tab.cy + int(48 * s)
        return None

    def sell_layout(self):
        mid = self.tx - int(330 * self.scale)
        qty = self.find(r"^Quantity", left_of=mid)
        unit = self.find(r"^(Unit|Buyout) Price", left_of=mid, below=qty.cy if qty else None)
        create = self.find(r"^Create Auction", below=qty.cy if qty else None)
        list_head = self.find(r"Unit Price|Buyout Price", right_of=mid)
        if not (qty and unit and create):
            return None
        s = self.scale
        return dict(
            slot=(qty.x1 + int(1 * s), qty.cy - int(75 * s)),
            name_strip=(qty.x1 + int(35 * s), qty.cy - int(90 * s), int(260 * s), int(30 * s)),
            qty_box=(qty.x2 + int(84 * s), qty.cy),
            gold=(unit.x2 + int(56 * s), unit.cy), silver=(unit.x2 + int(129 * s), unit.cy),
            copper=(unit.x2 + int(178 * s), unit.cy),
            create=(create.cx, create.cy),
            list_price=(list_head.x1 - int(4 * s), list_head.cy + int(25 * s), int(70 * s)) if list_head else None,
        )
