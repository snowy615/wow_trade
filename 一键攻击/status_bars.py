"""
WoW 人物血条 / 蓝条 / 宝宝血条 百分比识别与框选工具
单独运行可框选三条状态条并实时预览百分比（按 Q 退出，按 R 重新框选）
"""

import ctypes
import json
import os
import re
import time
import tkinter as tk

import cv2
import mss
import numpy as np
from rapidocr_onnxruntime import RapidOCR

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BARS_PATH = os.path.join(BASE_DIR, "bar_regions.json")


def load_bars():
    if os.path.exists(BARS_PATH):
        try:
            with open(BARS_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if all(k in data for k in ("player_hp", "player_mana", "pet_hp")):
                return data
        except Exception:
            pass
    return None


def save_bars(bars):
    with open(BARS_PATH, "w", encoding="utf-8") as f:
        json.dump(bars, f, ensure_ascii=False, indent=2)


def _select_one_bar(prompt_text):
    result = {}
    root = tk.Tk()
    root.attributes("-fullscreen", True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.28)
    root.configure(bg="black", cursor="cross")

    canvas = tk.Canvas(root, bg="black", highlightthickness=0)
    canvas.pack(fill=tk.BOTH, expand=True)
    canvas.create_text(
        root.winfo_screenwidth() // 2,
        40,
        text=prompt_text,
        fill="yellow",
        font=("Microsoft YaHei", 16, "bold"),
    )

    state = {"sx": 0, "sy": 0, "rect": None}

    def on_press(e):
        state["sx"], state["sy"] = e.x_root, e.y_root
        if state["rect"]:
            canvas.delete(state["rect"])
        state["rect"] = canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="#00ff88", width=2)

    def on_drag(e):
        if state["rect"]:
            canvas.coords(state["rect"], state["sx"], state["sy"], e.x_root, e.y_root)

    def on_release(e):
        left = min(state["sx"], e.x_root)
        top = min(state["sy"], e.y_root)
        width = abs(e.x_root - state["sx"])
        height = abs(e.y_root - state["sy"])
        if width > 10 and height > 2:
            result.update({"left": left, "top": top, "width": width, "height": height})
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    root.bind("<Escape>", lambda e: root.destroy())
    root.mainloop()
    return result or None


def select_bars_gui():
    prompts = [
        ("player_hp", "第 1/4 步：请贴紧框选【人物绿色血条】内部（按 ESC 取消）"),
        ("player_mana", "第 2/4 步：请贴紧框选【人物蓝色法力条】内部（按 ESC 取消）"),
        ("pet_hp", "第 3/4 步：请贴紧框选【宝宝绿色血条】内部（按 ESC 取消）"),
        ("target_hp", "第 4/4 步：请先点一个怪，再框选【目标怪物血条】内部（按 ESC 跳过）"),
    ]
    bars = {}
    for key, text in prompts:
        r = _select_one_bar(text)
        if not r:
            if key == "target_hp":
                break
            return None
        bars[key] = r
    save_bars(bars)
    return bars


def select_target_bar_gui(bars):
    r = _select_one_bar("请先在游戏里点中一只怪，再贴紧框选【目标怪物血条】内部（按 ESC 取消）")
    if not r:
        return bars
    bars["target_hp"] = r
    save_bars(bars)
    return bars


def select_range_box_gui(bars):
    r = _select_one_bar("请先点中一只怪让 RangeDisplay 显示数字，再框选【距离数字区域】（按 ESC 取消）")
    if not r:
        return bars
    bars["range_box"] = r
    save_bars(bars)
    return bars


def read_bar_pct(bgr_img, bar_type="hp"):
    """
    计算横向血条/蓝条填充百分比 (0.0 ~ 100.0)。
    取中间 50% 高度的像素按列平均，避免上下边框干扰。
    """
    h, w = bgr_img.shape[:2]
    if h == 0 or w == 0:
        return 0.0
    y0 = max(0, h // 4)
    y1 = min(h, max(y0 + 1, (h * 3) // 4))
    strip = bgr_img[y0:y1, :, :].astype(np.int16)
    col_bgr = strip.mean(axis=0)  # shape: (w, 3) -> B, G, R
    b, g, r = col_bgr[:, 0], col_bgr[:, 1], col_bgr[:, 2]

    if bar_type == "mana":
        filled = (b > r + 20) & (b > 60)
    elif bar_type == "target":
        # 严格匹配高饱和亮绿/亮红 UI 血条，避免目标框消失后把背景草地/沙地误认成怪物血量
        green_hp = (g > r + 45) & (g > b + 45) & (g > 110)
        red_hp = (r > g + 50) & (r > b + 50) & (r > 130)
        filled = green_hp | red_hp
    else:
        filled = (g > r + 20) & (g > b + 15) & (g > 60)

    return float(np.mean(filled) * 100.0)


def read_all_status(sct, bars):
    hp_img = np.asarray(sct.grab(bars["player_hp"]))[:, :, :3]
    mana_img = np.asarray(sct.grab(bars["player_mana"]))[:, :, :3]
    pet_img = np.asarray(sct.grab(bars["pet_hp"]))[:, :, :3]
    return (
        read_bar_pct(hp_img, "hp"),
        read_bar_pct(mana_img, "mana"),
        read_bar_pct(pet_img, "hp"),
    )


def read_target_hp(sct, bars):
    if not bars or "target_hp" not in bars:
        return None
    target_img = np.asarray(sct.grab(bars["target_hp"]))[:, :, :3]
    return read_bar_pct(target_img, "target")


_range_ocr = None


def _get_range_ocr():
    global _range_ocr
    if _range_ocr is None:
        _range_ocr = RapidOCR()
    return _range_ocr


RANGE_CACHE_SEC = 0.2       # 距离数字缓存时长：同一帧内多次查询不重复 OCR
RANGE_MIN_SCORE = 0.6       # 识别置信度低于此值视为未识别（防背景噪点误读成数字）
_range_cache = {"t": 0.0, "val": None}
_RANGE_RE = re.compile(r"(\d{1,3})\s*[-~—–]\s*(\d{1,3})|(\d{1,3})\s*\+|(\d{1,3})")


def _parse_range_text(text):
    m = _RANGE_RE.search(text)
    if not m:
        return None
    if m.group(1):
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    if m.group(3):
        return (int(m.group(3)), 999)
    n = int(m.group(4))
    return (n, n)


def invalidate_range_cache():
    _range_cache["t"] = 0.0


def read_range_yards(sct, bars, max_age=RANGE_CACHE_SEC):
    """
    用 RapidOCR 识别 RangeDisplay 显示的距离数字，返回 (min_yd, max_yd) 或 None。
    例如 '28-35' -> (28, 35)，'0-5' -> (0, 5)，'35+' -> (35, 999)。
    只跑文字识别（跳过文本检测），单次约 20ms，原先完整识别约 500ms；
    并在 max_age 秒内复用上次结果。传 max_age=0 强制重新识别（如刚按完 Tab）。
    """
    if not bars or "range_box" not in bars:
        return None
    now = time.time()
    if max_age > 0 and now - _range_cache["t"] <= max_age:
        return _range_cache["val"]
    val = None
    img = np.asarray(sct.grab(bars["range_box"]))[:, :, :3]
    if img.size:
        img_up = cv2.resize(img, None, fx=3.0, fy=3.0, interpolation=cv2.INTER_CUBIC)
        img_up = cv2.copyMakeBorder(img_up, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=(0, 0, 0))
        res, _ = _get_range_ocr()(img_up, use_det=False, use_cls=False, use_rec=True)
        if res:
            text = " ".join(str(item[0]) for item in res if item and float(item[1]) >= RANGE_MIN_SCORE).strip()
            if text:
                val = _parse_range_text(text)
    _range_cache["t"] = time.time()
    _range_cache["val"] = val
    return val


def read_range_status(sct, bars, max_age=RANGE_CACHE_SEC):
    """
    根据 RangeDisplay 识别到的码数返回状态：
    - 'in_range': 8~35 码可远程射击
    - 'melee': 0~8 码近战盲区
    - 'too_far': >35 码超出射程
    - 'none': 未识别到数字（未选中目标）
    """
    if not bars or "range_box" not in bars:
        return None
    yr = read_range_yards(sct, bars, max_age)
    if yr is None:
        return "none"
    min_yd, max_yd = yr
    if max_yd <= 8:
        return "melee"
    # 35+ 若漏识别了 '+' 号只读出 '35'，也视为超出 35 码射程；28-35 / 30-35 的 min_yd < 35 才算进射程
    if min_yd >= 35 or max_yd > 35:
        return "too_far"
    return "in_range"


def main():
    bars = load_bars()
    if not bars:
        bars = select_bars_gui()
        if not bars:
            print("未完成框选，已退出。")
            return

    print("状态条识别预览已启动：按 Q 退出，按 R 重选全部，按 T 框选【目标血条】，按 D 框选【RangeDisplay 数字】。")
    win_name = "WoW Status Bars (Q=Quit, R=Reselect, T=Target, D=Range)"

    with mss.mss() as sct:
        while True:
            hp, mana, pet = read_all_status(sct, bars)
            thp = read_target_hp(sct, bars)
            yr = read_range_yards(sct, bars) if "range_box" in bars else None
            r_status = read_range_status(sct, bars)
            panel = np.zeros((205, 490, 3), dtype=np.uint8)
            cv2.putText(panel, f"Player HP:   {hp:5.1f}%", (15, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 255, 0), 2)
            cv2.putText(panel, f"Player Mana: {mana:5.1f}%", (15, 72), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 160, 0), 2)
            cv2.putText(panel, f"Pet HP:      {pet:5.1f}%", (15, 109), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 220, 120), 2)
            thp_str = f"{thp:5.1f}%" if thp is not None else "Not Set (Press T)"
            cv2.putText(panel, f"Target HP:   {thp_str}", (15, 146), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 140, 255), 2)
            if r_status is None:
                r_str = "Not Set (Press D)"
            elif yr is None:
                r_str = "none"
            else:
                r_str = f"{yr[0]}-{yr[1]}yd ({r_status})"
            cv2.putText(panel, f"Range:       {r_str}", (15, 183), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (200, 200, 200), 2)

            print(f"\r[状态] 人物血 {hp:5.1f}% | 蓝 {mana:5.1f}% | 宝宝 {pet:5.1f}% | 目标 {thp_str} | 距离 {r_str}", end="", flush=True)
            cv2.imshow(win_name, panel)
            key = cv2.waitKey(150) & 0xFF
            if key == ord("q") or cv2.getWindowProperty(win_name, cv2.WND_PROP_VISIBLE) < 1:
                break
            if key == ord("r"):
                cv2.destroyWindow(win_name)
                new_bars = select_bars_gui()
                if new_bars:
                    bars = new_bars
            elif key == ord("t"):
                cv2.destroyWindow(win_name)
                bars = select_target_bar_gui(bars)
            elif key == ord("d"):
                cv2.destroyWindow(win_name)
                bars = select_range_box_gui(bars)

    cv2.destroyAllWindows()
    print("\n已退出。")


if __name__ == "__main__":
    main()
