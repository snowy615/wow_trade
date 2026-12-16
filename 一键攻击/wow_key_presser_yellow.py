"""
WoW 模拟按键脚本 - 射击猎人版（优先攻击附近红点，没有红点再攻击黄点，且避开海里的怪）
- 蓝色水域：距离岸边 >= MAX_WATER_SHORE_PX 的深海怪不打
- 暗绿色海洋（部分地图海面是暗青绿色，陆地是较亮的橄榄绿）：点周围大部分是暗绿色海面的怪不打
其余按键序列、血蓝/宝宝监控、绷带吃喝、遇袭反击逻辑完全复用 wow_key_presser.py
"""

import cv2
import numpy as np

from minimap_test import _ring_mask, detect_red_dots, dots_from_mask
import wow_key_presser


MAX_WATER_SHORE_PX = 22  # 在水里时，距离岸边 >= 22 像素（深海）才跳过；< 22 像素（近岸）可打
RED_PRIORITY_PX = 25     # 只优先攻击 25 像素（适配最小缩放小地图）内的红点，超出距离忽略改为打黄点
SKIP_GREEN_SEA = True    # True=不打暗绿色海面上的怪
GREEN_SEA_RATIO = 0.6    # 点周围一圈（6~12px）中暗绿色海面占比 >= 60% 判为在海里


def compute_shore_distance(hsv_img):
    """计算小地图每个像素到最近岸边（非蓝色水域）的像素距离。"""
    ph, ps, pv = hsv_img[:, :, 0], hsv_img[:, :, 1], hsv_img[:, :, 2]
    blue_water = ((ph >= 92) & (ph <= 132) & (ps >= 60) & (pv >= 40)).astype(np.uint8)
    # 闭运算填平怪物黄点自身占用的几个非蓝像素，避免把点自身误算成“岸边”
    kernel = np.ones((9, 9), np.uint8)
    blue_water = cv2.morphologyEx(blue_water, cv2.MORPH_CLOSE, kernel)
    return cv2.distanceTransform(blue_water, cv2.DIST_L2, 3)


def compute_green_sea_mask(hsv_img):
    """
    暗绿色海面掩码。实测：陆地(橄榄绿) S 206~216、V 39~49；海面(暗青绿) S 78~163、V 17~34。
    判定：色相偏绿 (20~70) 且 (很暗 V<=36，或 饱和度偏低 S<=170 且 V<=45)。
    雪地、沙地、树林等亮色地形 V 远高于此，不会被误判成海。
    """
    ph = hsv_img[:, :, 0].astype(np.int16)
    ps = hsv_img[:, :, 1].astype(np.int16)
    pv = hsv_img[:, :, 2].astype(np.int16)
    sea = ((ph >= 20) & (ph <= 70) & ((pv <= 36) | ((ps <= 170) & (pv <= 45)))).astype(np.uint8)
    # 开运算去掉岸边细阴影线、地形描边等零碎暗像素
    return cv2.morphologyEx(sea, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))


_ring_offsets = None


def _in_green_sea(sea, d):
    """统计点周围 6~12px 圆环内海面像素占比（去掉点正下方的“目标在下方”小三角）。"""
    global _ring_offsets
    if _ring_offsets is None:
        oy, ox = np.mgrid[-12:13, -12:13]
        rr = np.hypot(ox, oy)
        keep = (rr >= 6) & (rr <= 12) & ~((oy > 0) & (np.abs(ox) <= 4))
        _ring_offsets = (oy[keep], ox[keep])
    h, w = sea.shape[:2]
    ys = _ring_offsets[0] + int(round(d[1]))
    xs = _ring_offsets[1] + int(round(d[0]))
    ok = (ys >= 0) & (ys < h) & (xs >= 0) & (xs < w)
    if not ok.any():
        return False
    return float(sea[ys[ok], xs[ok]].mean()) >= GREEN_SEA_RATIO


def _on_shore(water, d):
    """water = (蓝色水域到岸距离图, 暗绿色海面掩码)。返回 True 表示可以打（在陆地或近岸）。"""
    shore_dist, sea = water
    h, w = shore_dist.shape[:2]
    yi = min(h - 1, max(0, int(round(d[1]))))
    xi = min(w - 1, max(0, int(round(d[0]))))
    if shore_dist[yi, xi] >= MAX_WATER_SHORE_PX:
        return False
    if SKIP_GREEN_SEA and _in_green_sea(sea, d):
        return False
    return True


def compute_water(hsv_img):
    return compute_shore_distance(hsv_img), compute_green_sea_mask(hsv_img)


def detect_yellow_dots(bgr_img, hsv=None, water=None):
    """
    在圆形小地图内检测黄点（中立怪物）。
    返回: (所有黄点列表 [(x, y, dist, angle_deg), ...], 最近黄点或 None, 调试掩码图)
    """
    h, w = bgr_img.shape[:2]
    if hsv is None:
        hsv = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2HSV)
    if water is None:
        water = compute_water(hsv)
    # 严格匹配高亮纯黄点，避免把沙地/土黄色地面误认成怪物
    yellow_mask = cv2.inRange(hsv, np.array([22, 185, 175]), np.array([32, 255, 255]))
    yellow_mask = cv2.bitwise_and(yellow_mask, _ring_mask(h, w))
    loose = cv2.inRange(hsv, np.array([15, 120, 120]), np.array([35, 255, 255]))

    dots = [d for d in dots_from_mask(yellow_mask, h, w, loose) if _on_shore(water, d)]
    nearest = dots[0] if dots else None
    return dots, nearest, yellow_mask


def detect_priority_dots(bgr_img):
    """优先返回附近红点；若附近没有有效红点，再返回黄点。"""
    hsv = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2HSV)
    water = compute_water(hsv)

    red_dots, _, red_mask = detect_red_dots(bgr_img)
    nearby_reds = [d for d in red_dots if d[2] <= RED_PRIORITY_PX and _on_shore(water, d)]
    if nearby_reds:
        return nearby_reds, nearby_reds[0], red_mask

    return detect_yellow_dots(bgr_img, hsv, water)


if __name__ == "__main__":
    wow_key_presser.detect_red_dots = detect_priority_dots
    print(f"[模式] 已切换为：优先攻击 {RED_PRIORITY_PX}px 内红点，无红点再攻击黄点（避开深海与暗绿色海面）")
    wow_key_presser.main()
