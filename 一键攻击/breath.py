"""
WoW 呼吸条（水下 Breath 蓝条）识别
- 在游戏所在屏幕的上方中间区域自动寻找呼吸条，不需要手动框选
- 呼吸条颜色为饱和亮蓝 (RGB 约 0,128,255)，横向细长条
- 呼吸条从满开始向左缩短：第一次看到时记下满条宽度，之后按当前蓝色宽度 / 满条宽度 计算剩余百分比
  （学到的满条位置会保存到 bar_regions.json 的 breath_learned，下次启动直接用）

单独运行：实时显示识别到的呼吸百分比，下水测试用（按 Ctrl+C 退出）
"""

import json
import os
import time

import cv2
import numpy as np

from minimap_test import load_region, new_sct

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BARS_PATH = os.path.join(BASE_DIR, "bar_regions.json")

# 搜索范围：游戏屏幕上方中间，按屏幕宽高比例（默认界面呼吸条在屏幕顶部正中偏下一点）
SEARCH_X0, SEARCH_X1 = 0.30, 0.70
SEARCH_Y0, SEARCH_Y1 = 0.00, 0.35
# 呼吸条蓝色 (OpenCV HSV，H 0~179)
BLUE_LOW = np.array([95, 140, 90])
BLUE_HIGH = np.array([118, 255, 255])
BAR_MIN_H, BAR_MAX_H = 4, 26        # 条高度范围（像素）
LEARN_MIN_W = 40                    # 首次学习满条时最小宽度
LEARN_MIN_ASPECT = 4.0              # 首次学习时宽高比下限（排除伤害数字等）
MIN_SOLIDITY = 0.65                 # 蓝色像素占外接矩形比例（实心条）
POS_TOL = 5                         # 已学到位置后，左边缘/垂直位置允许偏差（像素）


def _game_monitor(sct):
    """返回小地图所在的那块屏幕（多屏时游戏不一定在 monitors[1]）。"""
    r = load_region()
    if r:
        for m in sct.monitors[1:]:
            if m["left"] <= r["left"] < m["left"] + m["width"] and m["top"] <= r["top"] < m["top"] + m["height"]:
                return m
    return sct.monitors[1]


class BreathMonitor:
    def __init__(self, sct):
        m = _game_monitor(sct)
        self.region = {
            "left": m["left"] + int(m["width"] * SEARCH_X0),
            "top": m["top"] + int(m["height"] * SEARCH_Y0),
            "width": int(m["width"] * (SEARCH_X1 - SEARCH_X0)),
            "height": int(m["height"] * (SEARCH_Y1 - SEARCH_Y0)),
        }
        self.learned = self._load_learned()   # 屏幕绝对坐标 {"left","top","width","height"}
        self._pending = None                   # 首次学习需连续两帧位置一致
        self.last_raw = None

    # ---------- 学习结果读写 ----------
    @staticmethod
    def _load_learned():
        try:
            with open(BARS_PATH, encoding="utf-8") as f:
                b = json.load(f).get("breath_learned")
            if b and all(k in b for k in ("left", "top", "width", "height")):
                return b
        except Exception:
            pass
        return None

    def _save_learned(self):
        try:
            data = {}
            if os.path.exists(BARS_PATH):
                with open(BARS_PATH, encoding="utf-8") as f:
                    data = json.load(f)
            data["breath_learned"] = self.learned
            with open(BARS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # ---------- 识别 ----------
    def _candidates(self, img):
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, BLUE_LOW, BLUE_HIGH)
        # 横向闭运算：把条上 "Breath" 白字切开的蓝色重新连起来
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 9), np.uint8))
        n, _, st, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        out = []
        for i in range(1, n):
            x, y, w, h, area = st[i]
            if not (BAR_MIN_H <= h <= BAR_MAX_H) or w < 2:
                continue
            if area / float(w * h) < MIN_SOLIDITY:
                continue
            out.append((x + self.region["left"], y + self.region["top"], w, h))
        return out

    def read(self, sct):
        """返回呼吸剩余百分比 (0~100)；没有呼吸条（不在水下）返回 None。"""
        img = np.asarray(sct.grab(self.region))[:, :, :3]
        cands = self._candidates(img)
        L = self.learned
        if L is not None:
            lcy = L["top"] + L["height"] / 2.0
            match = [c for c in cands if abs(c[0] - L["left"]) <= POS_TOL and abs(c[1] + c[3] / 2.0 - lcy) <= POS_TOL]
            if not match:
                self.last_raw = None
                return None
            x, y, w, h = max(match, key=lambda c: c[2])
            self.last_raw = (x, y, w, h)
            if w > L["width"] + 2:           # 第一次学到的不是满条，发现更宽就更新
                self.learned = {"left": int(x), "top": int(y), "width": int(w), "height": int(h)}
                self._save_learned()
                return 100.0
            return max(0.0, min(100.0, w * 100.0 / L["width"]))

        # 还没学到：找一条足够宽、足够扁的蓝条，连续两帧位置一致才认定
        big = [c for c in cands if c[2] >= LEARN_MIN_W and c[2] / float(c[3]) >= LEARN_MIN_ASPECT]
        if not big:
            self._pending = None
            return None
        c = max(big, key=lambda c: c[2])
        if self._pending and abs(self._pending[0] - c[0]) <= 2 and abs(self._pending[1] - c[1]) <= 2:
            self.learned = {"left": int(c[0]), "top": int(c[1]), "width": int(c[2]), "height": int(c[3])}
            self._save_learned()
            self._pending = None
            self.last_raw = c
            return 100.0
        self._pending = c
        return None


def main():
    print("呼吸条识别测试：下水后观察百分比是否随呼吸减少（Ctrl+C 退出）")
    with new_sct() as sct:
        mon = BreathMonitor(sct)
        print(f"搜索区域: {mon.region}")
        print(f"已学到的呼吸条: {mon.learned or '无（下水后自动学习）'}")
        try:
            while True:
                pct = mon.read(sct)
                txt = "无呼吸条（不在水下）" if pct is None else f"呼吸 {pct:5.1f}%  条 {mon.last_raw}"
                print(f"\r{txt:<60}", end="", flush=True)
                time.sleep(0.3)
        except KeyboardInterrupt:
            print("\n已退出")


if __name__ == "__main__":
    main()
