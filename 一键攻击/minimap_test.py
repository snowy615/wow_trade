"""
WoW 小地图红点检测测试脚本（只识别和预览，不控制角色移动）
前提：游戏内已开启旋转小地图 (/console rotateMinimap 1) 与追踪技能（如追踪野兽）
按 Q 或关闭预览窗口退出；按 R 重新框选小地图区域
"""

import ctypes
import json
import math
import os
import tkinter as tk

import cv2
import mss
import numpy as np

# 高 DPI 适配，保证框选坐标与 mss 截图像素 1:1 对齐
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REGION_PATH = os.path.join(BASE_DIR, "minimap_region.json")

# ============ 可调参数 ============
CENTER_IGNORE_RATIO = 0.10   # 忽略中心小箭头区域（占半径比例，缩放最小后适当调小以免遮挡近怪）
BORDER_IGNORE_RATIO = 0.80   # 只在此半径内找怪（占半径比例，约 90px，接近小地图实际边缘）
MAX_BLOB_AREA = 80           # 宽松颜色区域超过此面积视为图标（边缘方向箭头约 125），真实怪物点约 40
MAX_BLOB_SIZE = 13           # 宽松颜色区域宽或高超过此像素视为图标（方向箭头约 17x18，怪物点约 7x8）
MIN_DOT_AREA = 2             # 红点最小像素面积
MAX_DOT_AREA = 160           # 红点最大像素面积
ANGLE_DEADZONE = 8           # 正前方 ±8° 内视为对准，避免走偏
ATTACK_DISTANCE_PX = 20      # 小地图缩放到最小时，<= 20 像素大约对应猎人射程
TURN_LEFT_KEY = 'Q'          # 左转按键
TURN_RIGHT_KEY = 'E'         # 右转按键
# ====================================


def new_sct():
    """mss 10.x 起推荐 mss.MSS，旧版本回退到 mss.mss。"""
    return getattr(mss, "MSS", mss.mss)()


_configured_center = None   # minimap_region.json 里手动/实测的 center_x, center_y（人物箭头在框内的坐标）


def load_region():
    """返回只含 left/top/width/height 的截图区域；若配置了 center_x/center_y 则记下作为小地图圆心。"""
    global _configured_center
    if os.path.exists(REGION_PATH):
        try:
            with open(REGION_PATH, encoding="utf-8") as f:
                r = json.load(f)
            if all(k in r for k in ("left", "top", "width", "height")) and r["width"] > 30 and r["height"] > 30:
                if "center_x" in r and "center_y" in r:
                    _configured_center = (float(r["center_x"]), float(r["center_y"]))
                return {k: int(r[k]) for k in ("left", "top", "width", "height")}
        except Exception:
            pass
    return None


def save_region(region):
    """保存新框选的区域。重新框选后旧圆心失效，不再写入 center_x/center_y，改由自动检测。"""
    global _configured_center
    _configured_center = None
    region = {k: int(region[k]) for k in ("left", "top", "width", "height")}
    with open(REGION_PATH, "w", encoding="utf-8") as f:
        json.dump(region, f, ensure_ascii=False, indent=2)


def select_region_gui():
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
        text="请尽量贴紧框选右上角【圆形小地图本体】（按 ESC 取消）",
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
        if width > 30 and height > 30:
            result.update({"left": left, "top": top, "width": width, "height": height})
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    root.bind("<Escape>", lambda e: root.destroy())
    root.mainloop()
    return result or None


# 小地图圆心（人物箭头位置）。默认取框选区域正中心；calibrate_center() 会用圆检测自动修正，
# 框选偏了 2~3 像素时，近距离目标的角度误差可达 5° 以上，修正后转向更准。
_center_override = None
_ring_cache = {}


CENTER_SOURCE_TEXT = {
    "config": "使用配置文件中的圆心",
    "auto": "已自动检测圆框修正为",
    "box": "未检测到圆框，使用框选中心",
}


def minimap_geometry(h, w):
    """返回 (cx, cy, radius)。radius 始终按框选尺寸计算，保证忽略圈比例不变。"""
    radius = min(w, h) / 2.0
    if _center_override is not None:
        return _center_override[0], _center_override[1], radius
    return w / 2.0, h / 2.0, radius


def calibrate_center(bgr_img):
    """
    确定小地图圆心（人物箭头位置），返回 (cx, cy, 来源)。来源: 'config' / 'auto' / 'box'。
    优先用 minimap_region.json 里的 center_x/center_y；否则霍夫圆检测小地图圆框；都不行才用框选中心。
    框选区域常会带上小地图下方的坐标文字等，导致框选中心比真实圆心偏下 10 像素以上。
    """
    global _center_override
    _ring_cache.clear()
    if _configured_center is not None:
        _center_override = _configured_center
        return _configured_center[0], _configured_center[1], "config"
    h, w = bgr_img.shape[:2]
    half = min(w, h) / 2.0
    gray = cv2.medianBlur(cv2.cvtColor(bgr_img, cv2.COLOR_BGR2GRAY), 5)
    circles = cv2.HoughCircles(
        gray, cv2.HOUGH_GRADIENT, dp=1, minDist=half,
        param1=120, param2=35, minRadius=int(half * 0.70), maxRadius=int(half * 1.05),
    )
    _center_override = None
    _ring_cache.clear()
    if circles is not None:
        edges = cv2.Canny(gray, 60, 160)
        ys, xs = np.nonzero(edges)
        for x, y, r in circles[0]:
            if abs(x - w / 2.0) > half * 0.20 or abs(y - h / 2.0) > half * 0.20:
                continue
            # 霍夫圆心只精确到 2~3 像素，再用圆框附近的边缘点做最小二乘拟合，精确到亚像素
            near = np.abs(np.hypot(xs - x, ys - y) - r) <= 6
            fx, fy = float(x), float(y)
            if near.sum() >= 60:
                px, py = xs[near].astype(np.float64), ys[near].astype(np.float64)
                A = np.column_stack([px, py, np.ones_like(px)])
                sol, *_ = np.linalg.lstsq(A, px ** 2 + py ** 2, rcond=None)
                ex, ey = sol[0] / 2.0, sol[1] / 2.0
                if abs(ex - x) <= 5 and abs(ey - y) <= 5:
                    fx, fy = float(ex), float(ey)
            _center_override = (fx, fy)
            return fx, fy, "auto"
    return w / 2.0, h / 2.0, "box"


def _ring_mask(h, w):
    cx, cy, radius = minimap_geometry(h, w)
    key = (h, w, round(cx, 2), round(cy, 2))
    m = _ring_cache.get(key)
    if m is None:
        yy, xx = np.ogrid[:h, :w]
        dist_map = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
        m = ((dist_map >= radius * CENTER_IGNORE_RATIO) & (dist_map <= radius * BORDER_IGNORE_RATIO)).astype(np.uint8) * 255
        _ring_cache[key] = m
    return m


def dots_from_mask(mask, h, w, loose_mask=None):
    """
    按连通域统计点：面积按真实像素数计算、质心取像素平均，比轮廓面积更准。
    传入 loose_mask（同色系的宽松阈值掩码）时：
    - 同一个怪物点因高光被切成好几块时，合并成一个点，质心取整个点的中心；
    - 宽松区域过大（边缘方向箭头、任务图标等）的直接丢弃，不再被当成怪物去追。
    """
    cx, cy, _ = minimap_geometry(h, w)
    n, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
    points = []
    if loose_mask is None:
        for i in range(1, n):
            area = stats[i, cv2.CC_STAT_AREA]
            if MIN_DOT_AREA <= area <= MAX_DOT_AREA:
                points.append((float(centroids[i][0]), float(centroids[i][1])))
    else:
        nl, llabels, lstats, lcent = cv2.connectedComponentsWithStats(loose_mask, connectivity=8)
        groups = {}  # 宽松区域编号 -> 落在其中的严格像素总数
        for i in range(1, n):
            ys, xs = np.nonzero(labels == i)
            ls = llabels[ys, xs]
            ls = ls[ls > 0]
            area = int(stats[i, cv2.CC_STAT_AREA])
            if ls.size == 0:  # 理论上不会发生（严格阈值包含于宽松阈值），按原方式处理
                if MIN_DOT_AREA <= area <= MAX_DOT_AREA:
                    points.append((float(centroids[i][0]), float(centroids[i][1])))
                continue
            key = int(np.bincount(ls).argmax())
            groups[key] = groups.get(key, 0) + area
        for key, strict_area in groups.items():
            if strict_area < MIN_DOT_AREA:
                continue
            la = lstats[key, cv2.CC_STAT_AREA]
            if la > MAX_BLOB_AREA or max(lstats[key, cv2.CC_STAT_WIDTH], lstats[key, cv2.CC_STAT_HEIGHT]) > MAX_BLOB_SIZE:
                continue
            points.append((float(lcent[key][0]), float(lcent[key][1])))
    dots = []
    for x, y in points:
        dx = x - cx
        dy = cy - y  # 屏幕 y 向下，取反使正上方为 +y
        dist = math.hypot(dx, dy)
        angle_deg = math.degrees(math.atan2(dx, dy))  # 0°=正上，>0=右，<0=左
        dots.append((x, y, dist, angle_deg))
    dots.sort(key=lambda d: d[2])
    return dots


def detect_red_dots(bgr_img):
    """
    在圆形小地图内检测红点。
    返回: (所有红点列表 [(x, y, dist, angle_deg), ...], 最近红点或 None, 调试掩码图)
    angle_deg: 0° 为正上方(12点钟方向)，负数在左边，正数在右边 (-180 ~ +180)
    """
    h, w = bgr_img.shape[:2]
    hsv = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2HSV)
    # 严格匹配高亮纯红点，避免把红褐色地面/岩石/UI 边框误认成怪物
    mask1 = cv2.inRange(hsv, np.array([0, 170, 140]), np.array([6, 255, 255]))
    mask2 = cv2.inRange(hsv, np.array([172, 170, 140]), np.array([179, 255, 255]))
    red_mask = cv2.bitwise_or(mask1, mask2)
    # 宽松红色：用来量出整个点的大小，区分怪物点与大图标
    loose = cv2.bitwise_or(
        cv2.inRange(hsv, np.array([0, 120, 110]), np.array([10, 255, 255])),
        cv2.inRange(hsv, np.array([168, 120, 110]), np.array([179, 255, 255])),
    )
    # 环形掩码：去掉中心箭头和最外圈边框
    red_mask = cv2.bitwise_and(red_mask, _ring_mask(h, w))

    dots = dots_from_mask(red_mask, h, w, loose)
    nearest = dots[0] if dots else None
    return dots, nearest, red_mask


def suggest_action(nearest, radius):
    if nearest is None:
        return "无红点 (未发现目标)"
    _, _, dist, angle = nearest
    if angle < -100:
        return f"目标在左后 ({abs(angle):.0f}°) -> 需大幅左转身 (按住 {TURN_LEFT_KEY})"
    if angle > 100:
        return f"目标在右后 ({angle:.0f}°) -> 需大幅右转身 (按住 {TURN_RIGHT_KEY})"
    if angle < -ANGLE_DEADZONE:
        return f"目标在左前 ({abs(angle):.0f}°) -> 建议按 {TURN_LEFT_KEY} 左转"
    if angle > ANGLE_DEADZONE:
        return f"目标在右前 ({angle:.0f}°) -> 建议按 {TURN_RIGHT_KEY} 右转"
    if dist <= ATTACK_DISTANCE_PX:
        return f"已面对且接近 ({dist:.0f}px <= {ATTACK_DISTANCE_PX}px) -> 可 Tab 选怪开打"
    return f"目标在正前 ({angle:+.0f}°, {dist:.0f}px) -> 建议按 W 前进"


def main():
    region = load_region()
    if not region:
        region = select_region_gui()
        if not region:
            print("未框选区域，已退出。")
            return
        save_region(region)

    print("小地图预览已启动：按 Q 退出，按 R 重新框选区域。")
    win_name = "WoW Minimap Red Dot Test (Q=Quit, R=Reselect)"

    with new_sct() as sct:
        calibrated = False
        while True:
            shot = sct.grab(region)
            img = np.asarray(shot)[:, :, :3].copy()
            if not calibrated:
                calibrated = True
                ccx, ccy, src = calibrate_center(img)
                print(f"[圆心] {CENTER_SOURCE_TEXT[src]} ({ccx:.1f}, {ccy:.1f})")
            h, w = img.shape[:2]
            fcx, fcy, radius = minimap_geometry(h, w)
            cx, cy = int(round(fcx)), int(round(fcy))

            dots, nearest, _ = detect_red_dots(img)
            action = suggest_action(nearest, radius)

            # 放大 2 倍方便观察
            scale = 2
            vis = cv2.resize(img, (w * scale, h * scale), interpolation=cv2.INTER_NEAREST)
            vcx, vcy = cx * scale, cy * scale
            cv2.circle(vis, (vcx, vcy), int(radius * BORDER_IGNORE_RATIO * scale), (100, 100, 100), 1)
            cv2.circle(vis, (vcx, vcy), int(radius * CENTER_IGNORE_RATIO * scale), (100, 100, 100), 1)
            cv2.line(vis, (vcx, vcy), (vcx, 0), (255, 255, 0), 1)

            for i, (x, y, _, _) in enumerate(dots):
                color = (0, 255, 0) if i == 0 else (0, 180, 255)
                cv2.circle(vis, (int(x * scale), int(y * scale)), 6, color, 2)

            if nearest:
                nx, ny, _, _ = nearest
                cv2.line(vis, (vcx, vcy), (int(nx * scale), int(ny * scale)), (0, 255, 0), 2)

            cv2.putText(
                vis,
                f"Dots: {len(dots)}",
                (8, 22),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (0, 255, 0),
                2,
            )
            print(f"\r[检测] 红点数={len(dots):2d} | {action:<40}", end="", flush=True)

            cv2.imshow(win_name, vis)
            key = cv2.waitKey(100) & 0xFF
            if key == ord("q") or cv2.getWindowProperty(win_name, cv2.WND_PROP_VISIBLE) < 1:
                break
            if key == ord("r"):
                cv2.destroyWindow(win_name)
                new_r = select_region_gui()
                if new_r:
                    region = new_r
                    save_region(region)
                    calibrated = False

    cv2.destroyAllWindows()
    print("\n已退出。")


if __name__ == "__main__":
    main()
