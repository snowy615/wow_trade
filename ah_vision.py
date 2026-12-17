"""
Reads the auction house window from screenshots: money (gold/silver/copper with coin icons)
and item names. Used by ah_bot.py.
"""

import re

import cv2
import numpy as np

_ocr = None


def ocr():
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    return _ocr


def read_text(bgr, scale=3.0, min_score=0.5):
    """Recognise one line of text (no text detection step, about 15 ms)."""
    if bgr is None or bgr.size == 0:
        return ""
    img = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    img = cv2.copyMakeBorder(img, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=(0, 0, 0))
    res, _ = ocr()(img, use_det=False, use_cls=False, use_rec=True)
    if not res:
        return ""
    return " ".join(str(r[0]) for r in res if r and float(r[1]) >= min_score).strip()


# ---------------------------------------------------------------- coins
def _coin_boxes(mask, kind):
    n, _, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    out = []
    for i in range(1, n):
        x, y, w, h, a = st[i]
        if 7 <= w <= 14 and 8 <= h <= 15 and a >= 0.55 * w * h:
            out.append((x, y, w, h, kind))
    return out


def find_coins(bgr):
    """Coin icons in a price cell: list of (x, y, w, h, 'g'|'s'|'c') sorted left to right."""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    hch, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    copper = (hch >= 6) & (hch <= 18) & (s >= 120) & (v >= 80)
    gold = (hch >= 19) & (hch <= 34) & (s >= 120) & (v >= 120)
    # silver coins are bluish grey and filled; digits are white, thin and hollow
    silver = (hch >= 80) & (hch <= 125) & (s >= 6) & (s <= 90) & (v >= 70)
    silver = cv2.morphologyEx(silver.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
    boxes = _coin_boxes(copper, "c") + _coin_boxes(gold, "g") + _coin_boxes(silver, "s")
    boxes.sort(key=lambda b: b[0])
    merged = []
    for b in boxes:                       # one icon can show up twice (e.g. glint); keep the first
        if merged and b[0] < merged[-1][0] + merged[-1][2] - 2:
            continue
        merged.append(b)
    return merged


_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "l": "1", "I": "1", "i": "1",
                            "|": "1", "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2", "g": "9"})


def _read_number(bgr):
    t = read_text(bgr, scale=4.0, min_score=0.3).translate(_DIGIT_FIX)
    t = re.sub(r"[,.\s]", "", t)
    m = re.search(r"\d+", t)
    return int(m.group()) if m else None


def read_money(bgr):
    """
    Read a WoW money display such as '1 (g) 0 (s) 11 (c)' from a crop.
    Returns copper as int, or None if nothing readable is there.
    """
    if bgr is None or bgr.size == 0:
        return None
    coins = find_coins(bgr)
    if not coins:
        return None
    unit = {"g": 10000, "s": 100, "c": 1}
    total, left, found = 0, 0, False
    h = bgr.shape[0]
    for x, y, w, ch, kind in coins:
        # digits sit on the same line as their coin; cutting to that line drops frames and borders
        crop = bgr[max(0, y - 3):min(h, y + ch + 3), left:max(left, x - 2)]  # coin edges are not digits
        # only the bright text right before the coin belongs to it
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.size else None
        if gray is not None and gray.size:
            bright = gray > 110
            lines = bright.mean(axis=1) > 0.6          # frame borders run across the whole crop
            if lines.any():
                crop = crop.copy()
                crop[lines] = 0
                bright[lines] = False
            cols = np.where(bright.any(axis=0))[0]
            if cols.size:
                # walk back from the coin until a gap of 6+ empty columns
                end = cols[-1]
                start = end
                for c in cols[::-1]:
                    if start - c > 6:
                        break
                    start = c
                crop = crop[:, max(0, start - 2):end + 3]
                n = _read_number(crop)
                if n is not None and kind != "g" and n > 99:
                    n = int(str(n)[:2])        # silver/copper never exceed 99: a stray edge was read
                if n is not None:
                    total += n * unit[kind]
                    found = True
        left = x + w
    return total if found else None


def parse_money_text(text):
    """'1g 2s 3c' style text to copper (for logs and tests)."""
    m = re.findall(r"(\d+)\s*([gsc])", text.lower())
    return sum(int(n) * {"g": 10000, "s": 100, "c": 1}[u] for n, u in m)


def money_str(copper):
    if copper is None:
        return "?"
    c = int(copper)
    g, s, c = c // 10000, c // 100 % 100, c % 100
    return " ".join(f"{n}{u}" for n, u in ((g, "g"), (s, "s"), (c, "c")) if n) or "0c"


# ---------------------------------------------------------------- names
def normalise_name(t):
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def read_name(bgr):
    """OCR an item name: grey, inverted and enlarged reads best for WoW's font."""
    if bgr is None or bgr.size == 0:
        return ""
    g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    g = cv2.resize(g, None, fx=3.0, fy=3.0, interpolation=cv2.INTER_CUBIC)
    g = cv2.normalize(255 - g, None, 0, 255, cv2.NORM_MINMAX)
    return read_text(cv2.cvtColor(g, cv2.COLOR_GRAY2BGR), scale=1.0)


def _letters(t):
    # OCR often drops one of a doubled letter ("Arrow" -> "Arow"), so collapse doubles on both sides
    return re.sub(r"(.)\1+", r"\1", re.sub(r"[^a-z]", "", t.lower()))


def name_score(read, wanted):
    """0..1 similarity of OCR text to an item name. Numbers such as stack size '(5)' must match exactly."""
    import difflib
    if not re.search(r"\d", wanted):
        # the game shows a pack size such as 'Heavy Shot (10)'; price data names it 'Heavy Shot'
        read = re.sub(r"\(\s*\d+\s*\)", "", read)
    if re.findall(r"\d+", read) != re.findall(r"\d+", wanted):
        return 0.0
    a, b = _letters(read), _letters(wanted)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def name_matches(read, wanted, threshold=0.82):
    return name_score(read, wanted) >= threshold


# ---------------------------------------------------------------- template helpers
def find_template(screen_bgr, templ_bgr, min_score=0.85):
    """Best match of templ in screen: ((x, y), score) or (None, score)."""
    if templ_bgr is None or screen_bgr.shape[0] < templ_bgr.shape[0] or screen_bgr.shape[1] < templ_bgr.shape[1]:
        return None, 0.0
    r = cv2.matchTemplate(screen_bgr, templ_bgr, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(r)
    return (loc if score >= min_score else None), float(score)


def find_icon(area_bgr, icon_bgr, min_score=0.75):
    """Find an item icon (any size) inside a bag area. Returns centre (x, y) in area, or None."""
    if icon_bgr is None or area_bgr is None:
        return None
    best = (0.0, None)
    for size in range(18, 50, 2):
        t = cv2.resize(icon_bgr, (size, size), interpolation=cv2.INTER_AREA)
        if area_bgr.shape[0] < size or area_bgr.shape[1] < size:
            break
        r = cv2.matchTemplate(area_bgr, t, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(r)
        if score > best[0]:
            best = (score, (loc[0] + size // 2, loc[1] + size // 2))
    return best[1] if best[0] >= min_score else None


def icon_candidates(area_bgr, icon_bgr, n=6, min_score=0.5):
    """Places in area that look like icon (any size 18-50 px), best first: [((x, y), score)]."""
    if icon_bgr is None or area_bgr is None:
        return []
    found = []
    for size in range(18, 52, 2):
        if area_bgr.shape[0] < size or area_bgr.shape[1] < size:
            break
        t = cv2.resize(icon_bgr, (size, size), interpolation=cv2.INTER_AREA)
        r = cv2.matchTemplate(area_bgr, t, cv2.TM_CCOEFF_NORMED)
        for _ in range(n):
            _, score, _, loc = cv2.minMaxLoc(r)
            if score < min_score:
                break
            found.append((score, (loc[0] + size // 2, loc[1] + size // 2)))
            x, y = loc
            r[max(0, y - size):y + size, max(0, x - size):x + size] = -1
    found.sort(key=lambda f: -f[0])
    out = []
    for score, (x, y) in found:                    # one candidate per spot
        if all(abs(x - ox) > 14 or abs(y - oy) > 14 for (ox, oy), _ in out):
            out.append(((x, y), score))
        if len(out) >= n:
            break
    return out
