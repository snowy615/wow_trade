"""
WoW 聊天 OCR 实时翻译器
截取游戏聊天框区域 -> RapidOCR 识别 -> 展开 WoW 缩写 -> 翻译成中文 -> 置顶窗口显示
"""

import ctypes
import json
import os
import re
import time
from collections import deque
from difflib import SequenceMatcher
from threading import Lock, Thread
import tkinter as tk
from tkinter import scrolledtext

import cv2
import mss
import numpy as np
from deep_translator import GoogleTranslator, MyMemoryTranslator
from rapidocr_onnxruntime import RapidOCR

# 让 Tkinter 与 mss 使用一致的物理像素坐标，避免高 DPI 缩放偏移
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

# ============ 配置区 ============
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIC_PATH = os.path.join(BASE_DIR, "wow_dict.json")
REGION_PATH = os.path.join(BASE_DIR, "ocr_region.json")

POLL_INTERVAL = 0.8          # 截图检测间隔（秒）
TRANSLATE = True             # 关掉则只展开缩写、不联网翻译
WINDOW_ALPHA = 0.92          # 窗口透明度
MAX_LINES = 200              # 窗口保留行数
OCR_SCALE = 2.0              # 放大倍数，提升小字号英文与单词空格识别率
# ================================

with open(DIC_PATH, encoding="utf-8") as f:
    ABBR = json.load(f)

ABBR_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(ABBR, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

# 清理常见时间前缀，如 [18:00:12] / 18:00
TIME_PREFIX_RE = re.compile(r"^\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*")

lock = Lock()
trans_cache = {}


def load_region():
    if os.path.exists(REGION_PATH):
        try:
            with open(REGION_PATH, encoding="utf-8") as f:
                r = json.load(f)
            if all(k in r for k in ("left", "top", "width", "height")) and r["width"] > 20 and r["height"] > 20:
                return r
        except Exception:
            pass
    return None


def save_region(region):
    with open(REGION_PATH, "w", encoding="utf-8") as f:
        json.dump(region, f, ensure_ascii=False, indent=2)


def expand(text):
    """把缩写替换为纯英文全称供翻译，同时返回中文释义命中列表"""
    hits = []
    seen = set()

    def repl(m):
        key = m.group(1).upper()
        en, zh = ABBR[key]
        if key not in seen:
            seen.add(key)
            hits.append((key, zh))
        return en

    return ABBR_PATTERN.sub(repl, text), hits


def translate(text):
    if not TRANSLATE:
        return "[翻译已关闭]"
    if text in trans_cache:
        return trans_cache[text]
    for tr in (
        lambda: GoogleTranslator(source="auto", target="zh-CN").translate(text),
        lambda: MyMemoryTranslator(source="english", target="chinese simplified").translate(text),
    ):
        try:
            result = tr()
            if result:
                trans_cache[text] = result
                return result
        except Exception:
            continue
    return "[翻译失败]"


def normalize_line(line):
    line = TIME_PREFIX_RE.sub("", line.strip())
    # 修复 OCR 常见的标点粘连与缺少空格问题
    line = re.sub(r"(\[\d+\.)([a-zA-Z])", r"\1 \2", line)
    line = re.sub(r"\]([a-zA-Z0-9\[])", r"] \1", line)
    line = re.sub(r"([,:;!?])([a-zA-Z])", r"\1 \2", line)
    return re.sub(r"\s+", " ", line).strip()


def canonical_key(text):
    """去掉空格和标点并转小写，用于忽略 OCR 抖动引起的标点/空格差异"""
    return re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]", "", text).lower()


def process_text(line):
    clean = normalize_line(line)
    if len(clean) < 3:
        return None
    expanded, hits = expand(clean)
    has_english = bool(re.search(r"[a-zA-Z]{2,}", clean))
    if not has_english and not hits:
        return None

    zh = translate(expanded) if (TRANSLATE or hits) else ""
    entries = [(clean, "orig")]
    if hits:
        entries.append(("  缩写: " + ", ".join(f"{k}={v}" for k, v in hits), "note"))
    if zh and zh != clean:
        entries.append(("  译: " + zh, "trans"))
    return entries


class RegionSelector:
    """全屏半透明遮罩，拖动鼠标框选 WoW 聊天框区域"""

    def __init__(self, parent, on_selected):
        self.on_selected = on_selected
        self.start_x = 0
        self.start_y = 0
        self.rect = None

        self.win = tk.Toplevel(parent)
        self.win.attributes("-fullscreen", True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.28)
        self.win.configure(bg="black", cursor="cross")

        self.canvas = tk.Canvas(self.win, bg="black", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.create_text(
            self.win.winfo_screenwidth() // 2,
            40,
            text="按住鼠标左键拖动框选游戏聊天框区域（按 ESC 取消）",
            fill="yellow",
            font=("Microsoft YaHei", 16, "bold"),
        )

        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.win.bind("<Escape>", lambda e: self.win.destroy())

    def on_press(self, event):
        self.start_x, self.start_y = event.x_root, event.y_root
        if self.rect:
            self.canvas.delete(self.rect)
        self.rect = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="#00ff88", width=2
        )

    def on_drag(self, event):
        if self.rect:
            self.canvas.coords(self.rect, self.start_x, self.start_y, event.x_root, event.y_root)

    def on_release(self, event):
        left = min(self.start_x, event.x_root)
        top = min(self.start_y, event.y_root)
        width = abs(event.x_root - self.start_x)
        height = abs(event.y_root - self.start_y)
        self.win.destroy()
        if width > 20 and height > 20:
            self.on_selected({"left": left, "top": top, "width": width, "height": height})


class App:
    def __init__(self, root):
        self.root = root
        self.region = load_region()
        self.paused = False
        self.seen_deque = deque(maxlen=300)
        self.seen_canon = set()
        self.last_frame = None
        self.ocr = None

        root.title("WoW OCR 实时翻译")
        root.attributes("-topmost", True)
        root.attributes("-alpha", WINDOW_ALPHA)
        root.geometry("620x440+40+40")
        root.configure(bg="#1e1e1e")

        bar = tk.Frame(root, bg="#252526")
        bar.pack(fill=tk.X, padx=8, pady=(8, 0))

        btn_cfg = dict(bg="#3c3c3c", fg="#d4d4d4", relief=tk.FLAT, padx=10, pady=3, font=("Microsoft YaHei", 9))
        tk.Button(bar, text="框选聊天区域", command=self.select_region, **btn_cfg).pack(side=tk.LEFT, padx=(0, 6))
        self.pause_btn = tk.Button(bar, text="暂停 (F12)", command=self.toggle, **btn_cfg)
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(bar, text="清空", command=self.clear, **btn_cfg).pack(side=tk.LEFT)

        self.status_lbl = tk.Label(bar, text="", bg="#252526", fg="#858585", font=("Microsoft YaHei", 9))
        self.status_lbl.pack(side=tk.RIGHT)

        self.text = scrolledtext.ScrolledText(
            root, wrap=tk.WORD, bg="#1e1e1e", fg="#d4d4d4",
            insertbackground="#d4d4d4", font=("Microsoft YaHei", 10),
            borderwidth=0,
        )
        self.text.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        self.text.tag_config("orig", foreground="#9cdcfe")
        self.text.tag_config("note", foreground="#ce9178")
        self.text.tag_config("trans", foreground="#4ec9b0")
        self.text.tag_config("sys", foreground="#858585")

        root.bind("<F12>", lambda e: self.toggle())

        if self.region:
            self.update_status()
            self.append("已加载上次框选区域，正在初始化 OCR 引擎...", "sys")
        else:
            self.append("请先点击上方【框选聊天区域】，框住游戏左下角聊天框。", "sys")
            root.after(400, self.select_region)

        Thread(target=self.watch, daemon=True).start()

    def update_status(self):
        if self.region:
            r = self.region
            self.status_lbl.config(text=f"区域: {r['width']}x{r['height']} @ ({r['left']},{r['top']})")
        else:
            self.status_lbl.config(text="未框选区域")

    def select_region(self):
        def on_done(region):
            self.region = region
            self.last_frame = None
            save_region(region)
            self.update_status()
            self.append(f"已更新识别区域: {region['width']}x{region['height']}，开始实时监控。", "sys")

        RegionSelector(self.root, on_done)

    def clear(self):
        with lock:
            self.text.delete("1.0", tk.END)
            self.seen_deque.clear()
            self.seen_canon.clear()
            self.last_frame = None

    def toggle(self):
        self.paused = not self.paused
        self.pause_btn.config(text="继续 (F12)" if self.paused else "暂停 (F12)")
        self.append(("已暂停" if self.paused else "已继续"), "sys")

    def append(self, content, tag):
        with lock:
            self.text.insert(tk.END, content + "\n", tag)
            while int(self.text.index("end-1c").split(".")[0]) > MAX_LINES:
                self.text.delete("1.0", "2.0")
            self.text.see(tk.END)

    def append_entries(self, entries):
        with lock:
            for content, tag in entries:
                self.text.insert(tk.END, content + "\n", tag)
            while int(self.text.index("end-1c").split(".")[0]) > MAX_LINES:
                self.text.delete("1.0", "2.0")
            self.text.see(tk.END)

    def is_duplicate(self, norm):
        canon = canonical_key(norm)
        if not canon or canon in self.seen_canon:
            return True
        # 容忍半透明背景下 OCR 偶尔错 1~2 个字符的抖动
        for old_canon in self.seen_deque:
            if SequenceMatcher(None, canon, old_canon).ratio() >= 0.80:
                return True
        return False

    def remember(self, norm):
        canon = canonical_key(norm)
        if not canon:
            return
        if len(self.seen_deque) == self.seen_deque.maxlen:
            oldest = self.seen_deque.popleft()
            if oldest not in self.seen_deque:
                self.seen_canon.discard(oldest)
        self.seen_deque.append(canon)
        self.seen_canon.add(canon)

    def watch(self):
        self.ocr = RapidOCR()
        self.root.after(0, self.append, "OCR 引擎就绪。", "sys")

        with mss.mss() as sct:
            while True:
                if self.paused or not self.region:
                    time.sleep(POLL_INTERVAL)
                    continue
                try:
                    shot = sct.grab(self.region)
                    img = np.asarray(shot)[:, :, :3]  # BGRA -> BGR

                    # 画面无明显变化时跳过 OCR
                    if self.last_frame is not None and self.last_frame.shape == img.shape:
                        if float(np.mean(np.abs(img.astype(np.int16) - self.last_frame.astype(np.int16)))) < 1.2:
                            time.sleep(POLL_INTERVAL)
                            continue
                    self.last_frame = img.copy()

                    if OCR_SCALE != 1.0:
                        img_ocr = cv2.resize(img, None, fx=OCR_SCALE, fy=OCR_SCALE, interpolation=cv2.INTER_CUBIC)
                    else:
                        img_ocr = img

                    result, _ = self.ocr(img_ocr)
                    if result:
                        for item in result:
                            text = item[1].strip()
                            norm = normalize_line(text)
                            if not norm or self.is_duplicate(norm):
                                continue
                            self.remember(norm)
                            entries = process_text(norm)
                            if entries:
                                self.root.after(0, self.append_entries, entries)
                except Exception as e:
                    self.root.after(0, self.append, f"[OCR 错误] {e}", "sys")
                time.sleep(POLL_INTERVAL)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
