"""
WoW 模拟按键脚本 - 射击猎人版（小地图自动寻怪 + 一键输出拾取剥皮）
- 按 鼠标侧键 X2（前进键）：启动/停止自动寻怪并打怪
- 按 鼠标侧键 X1（后退键）：走近尸体后一键拾取+剥皮（按两次 F）
- 呼吸检测：运行中若水下呼吸条低于一半，自动按住空格上浮，呼吸恢复后松开
"""

import cv2
import keyboard
import math
import numpy as np
from pynput import mouse
import random
import threading
import time

from breath import BreathMonitor

from minimap_test import (
    ANGLE_DEADZONE,
    ATTACK_DISTANCE_PX,
    BORDER_IGNORE_RATIO,
    CENTER_IGNORE_RATIO,
    CENTER_SOURCE_TEXT,
    calibrate_center,
    detect_red_dots,
    load_region,
    minimap_geometry,
    new_sct,
    save_region,
    select_region_gui,
)
from status_bars import load_bars, read_all_status, read_range_status, read_range_yards, read_target_hp

# ============ 配置区 ============
# 每一步格式: (按键, 按完后最小等待秒数, 按完后最大等待秒数)
# 远程输出序列（8~35 码，RangeDisplay 为绿色时使用）
RANGED_SEQUENCE = [
    ('9',   0.5, 0.6),   # 宠物攻击（不占公共 CD）
    ('tab', 0.5, 0.8),   # 选中目标
    ('8',   1.6, 1.9),   # 猎人印记
    ('7',   2.2, 2.5),   # 瞄准射击（2秒读条）
    ('=',   1.6, 1.9),   # 奥术射击
    ('6',   1.6, 1.9),   # 技能 6
    ('5',   1.6, 1.9),   # 技能 5
    ('4',   1.6, 1.9),   # 召唤雄鹰
    ('=',   1.6, 1.9),   # 奥术射击
]
# 近战输出序列（0~8 码贴脸盲区时自动切换，或小地图<=25px遇袭反击时使用）
MELEE_SEQUENCE = [
    ('9',   0.5, 0.6),   # 宠物攻击
    ('tab', 0.5, 0.8),   # 选中目标
    ('4',   1.6, 1.9),   # 召唤雄鹰（近远通用）
    ('2',   1.6, 1.9),   # 猛禽一击（近战）
    ('1',   1.6, 1.9),   # 近战技能 1
]
LOOT_SEQUENCE = [
    ('f',   3.0, 4.0),   # 拾取
    ('f',   5.0, 5.0),   # 剥皮后等 5 秒再继续下一轮
]
KEY_SEQUENCE = RANGED_SEQUENCE + LOOT_SEQUENCE
INTERACT_KEY = 'f'                  # 与目标互动键（拾取 / 剥皮）
TOGGLE_BUTTON = mouse.Button.x2     # 打怪启动/停止热键：鼠标侧键前进键
LOOT_BUTTON = mouse.Button.x1       # 一键拾取+剥皮热键：鼠标侧键后退键
LOOT_SKIN_DELAY = 1.0               # 手动 X1 拾取后等多久按第二次 F 剥皮（秒）
LOOT_PREPARE_DELAY = 2.0            # 击杀/补刀完成后，等几秒再开始按 F 拾取

AUTO_NAVIGATE = True                # True=先看小地图转向走近红点再打；False=原地直接按序列
AUTO_LOOP = True                    # True=打完一只继续找下一只；False=打完一只自动停止
SHOW_MINIMAP_PREVIEW = True         # True=显示小地图红点实时预览窗口
MOVE_FORWARD_KEY = 'w'              # 前进键
TURN_LEFT_KEY = 'q'                 # 左转键
TURN_RIGHT_KEY = 'e'                # 右转键
STUCK_TIMEOUT = 4.0                 # 前进超过该秒数距离仍未缩短则尝试跳一下或停止
DANGER_CLOSE_PX = 14                # 贴脸怪距离阈值（像素，适配最小缩放小地图），<= 此距离优先转身反击
TURN_SPEED_DEG = 180.0              # 键盘转向速度初始估计（度/秒，WoW 默认约 180），运行中会根据实测自动校准
TURN_SPEED_MIN = 140.0              # 转速校准下限（度/秒）
TURN_SPEED_MAX = 230.0              # 转速校准上限（度/秒）
TURN_CALIB_MIN_DIST = 30            # 只用 >= 30px 的目标点校准转速
TURN_AIM_RATIO = 0.92               # 原地转身按满算出时长的 92%，略微欠转避免来回过冲
STEER_MAX_ANGLE = 40                # 奔跑中偏角 <= 40° 时边跑边修正方向，不再停下原地转
STEER_DEADZONE = 5                  # 奔跑中偏角 > 5° 才修正（静止起步仍用 ANGLE_DEADZONE）
LOOP_INTERVAL = 0.05                # 寻怪循环间隔（秒），越小转向/停步越跟手
KILL_CHECK_INTERVAL = 0.25          # 输出时检查目标血量的间隔（秒）

# 血量/蓝量监控（需先运行 status_bars.py 框选三条状态条）
ENABLE_STATUS_CHECK = True          # 若已框选 bar_regions.json，则在开怪前自动检查状态
PLAYER_HP_LOW = 60                  # 人物血量低于 60% 触发吃食物恢复
PLAYER_MANA_LOW = 35                # 人物蓝量低于 35% 触发喝水恢复
PET_HP_LOW = 60                     # 宝宝血量低于 60% 触发治疗宠物
REST_TARGET_HP = 90                 # 恢复到 >= 90% 血量后再继续
REST_TARGET_MANA = 85               # 恢复到 >= 85% 蓝量后再继续
MAX_REST_SECONDS = 25               # 最长等待恢复秒数
PET_HEAL_KEY = ';'                  # 治疗宠物快捷键
EAT_KEY = '['                       # 吃食物快捷键
DRINK_KEY = ']'                     # 喝水快捷键
BANDAGE_KEY = "'"                   # 绷带快捷键（单独回血时优先使用，不可与喝水同时用）
BANDAGE_COOLDOWN = 62.0             # 新近包扎 debuff 冷却秒数（冷却内改用吃食物）

# 呼吸检测（水下呼吸条，自动识别屏幕上方中间的蓝色 Breath 条，无需框选）
ENABLE_BREATH_CHECK = True          # True=运行中监控水下呼吸
BREATH_LOW = 50                     # 呼吸低于 50% 时按住空格上浮
BREATH_RECOVER = 95                 # 呼吸恢复到 >= 95%（或呼吸条消失=已出水）后松开空格
BREATH_CHECK_INTERVAL = 0.3         # 检查间隔（秒）
BREATH_MAX_HOLD = 25.0              # 单次最长按住空格秒数（头顶有障碍物上不去时松开重试）
SURFACE_KEY = 'space'               # 上浮键
# ================================

running = False
loot_pending = False
surfacing = False                   # 呼吸不足、正在按住空格上浮
_stop_watchers = threading.Event()
last_bandage_time = 0.0
turn_speed = TURN_SPEED_DEG         # 实测校准后的转向速度（度/秒）


def angle_diff(a, b):
    """a - b，结果规整到 -180 ~ +180。"""
    return (a - b + 180.0) % 360.0 - 180.0


def turn_hold_for(angle_deg, ratio=1.0):
    return min(1.0, max(0.03, abs(angle_deg) / turn_speed * ratio))


def update_turn_speed(prev_angle, new_angle, turn_key, hold, dist):
    """原地转身后，用转身前后同一目标点的角度变化反推真实转速，平滑更新。"""
    global turn_speed
    # 近处的点（贴脸怪、会走动的怪）角度受圆心误差和怪物移动影响大，不拿来校准
    if hold < 0.12 or dist < TURN_CALIB_MIN_DIST:
        return
    turned = angle_diff(prev_angle, new_angle) if turn_key == TURN_RIGHT_KEY else angle_diff(new_angle, prev_angle)
    measured = turned / hold
    # 只接受与当前估计接近的样本（目标被别的点替换、固定图标不动等情况会给出离谱值）
    if 0.75 * turn_speed <= measured <= 1.35 * turn_speed:
        turn_speed = min(TURN_SPEED_MAX, max(TURN_SPEED_MIN, turn_speed * 0.8 + measured * 0.2))


def release_move_keys():
    for k in (MOVE_FORWARD_KEY, TURN_LEFT_KEY, TURN_RIGHT_KEY):
        try:
            keyboard.release(k)
        except Exception:
            pass


def tap(key):
    if key == SURFACE_KEY and surfacing:
        return  # 正在按住空格上浮，跳跃点按会把空格松开，跳过
    keyboard.press(key)
    time.sleep(0.02)
    keyboard.release(key)


def sequence_str():
    return ' -> '.join(k for k, _, _ in KEY_SEQUENCE)


def breath_watcher():
    """后台线程：运行中监控呼吸条，呼吸 < BREATH_LOW 时按住空格上浮，恢复后松开。"""
    global surfacing
    with new_sct() as sct:
        try:
            mon = BreathMonitor(sct)
        except Exception as e:
            print(f"[呼吸检测] 初始化失败，已关闭: {e}")
            return
        hold_start = 0.0
        missing = 0
        retry_after = 0.0
        while not _stop_watchers.is_set():
            try:
                pct = mon.read(sct)
            except Exception:
                pct = None
            now = time.time()
            if not surfacing:
                if running and pct is not None and pct < BREATH_LOW and now >= retry_after:
                    surfacing = True
                    hold_start = now
                    missing = 0
                    keyboard.press(SURFACE_KEY)
                    print(f"\n[呼吸不足] 呼吸 {pct:.0f}% < {BREATH_LOW}%，按住空格上浮出水！")
            else:
                missing = missing + 1 if pct is None else 0
                reason = None
                if not running:
                    reason = "脚本已停止"
                elif pct is not None and pct >= BREATH_RECOVER:
                    reason = f"呼吸已恢复到 {pct:.0f}%"
                elif missing >= 3:
                    reason = "呼吸条消失，已出水"
                elif now - hold_start > BREATH_MAX_HOLD:
                    reason = f"按住超过 {BREATH_MAX_HOLD:.0f} 秒仍未恢复（可能头顶受阻），松开 2 秒后重试"
                    retry_after = now + 2.0
                if reason:
                    keyboard.release(SURFACE_KEY)
                    surfacing = False
                    print(f"[呼吸恢复] {reason}，松开空格继续")
            _stop_watchers.wait(BREATH_CHECK_INTERVAL)
        if surfacing:
            keyboard.release(SURFACE_KEY)
            surfacing = False


def toggle():
    global running
    running = not running
    if running:
        print(f"[启动] {'自动寻怪 -> ' if AUTO_NAVIGATE else ''}{sequence_str()}")
    else:
        release_move_keys()
        print("[停止] 已停止")


def on_click(x, y, button, pressed):
    global loot_pending
    if not pressed:
        return
    if button == TOGGLE_BUTTON:
        toggle()
    elif button == LOOT_BUTTON:
        loot_pending = True


def loot_and_skin():
    print(f"[拾取+剥皮] 按 {INTERACT_KEY.upper()} 拾取 -> 等 {LOOT_SKIN_DELAY} 秒 -> 按 {INTERACT_KEY.upper()} 剥皮")
    tap(INTERACT_KEY)
    time.sleep(LOOT_SKIN_DELAY)
    tap(INTERACT_KEY)
    print("[完成] 拾取+剥皮操作已执行")


preview_enabled = SHOW_MINIMAP_PREVIEW
preview_opened = False


def draw_minimap_preview(img, dots, nearest, status_text=""):
    global preview_enabled, preview_opened
    if not preview_enabled:
        return
    win_name = "WoW Minimap Monitor"
    if preview_opened and cv2.getWindowProperty(win_name, cv2.WND_PROP_VISIBLE) < 1:
        preview_enabled = False
        cv2.destroyAllWindows()
        return

    h, w = img.shape[:2]
    fcx, fcy, radius = minimap_geometry(h, w)
    cx, cy = fcx, fcy
    scale = 1.5
    vis = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_NEAREST)
    vcx, vcy = int(cx * scale), int(cy * scale)

    cv2.circle(vis, (vcx, vcy), int(radius * BORDER_IGNORE_RATIO * scale), (100, 100, 100), 1)
    cv2.circle(vis, (vcx, vcy), int(radius * CENTER_IGNORE_RATIO * scale), (100, 100, 100), 1)
    cv2.circle(vis, (vcx, vcy), int(ATTACK_DISTANCE_PX * scale), (255, 200, 0), 1)
    cv2.line(vis, (vcx, vcy), (vcx, 0), (255, 255, 0), 1)
    # 圆心十字：应正好压在人物箭头中间，偏了就改 minimap_region.json 的 center_x / center_y
    cv2.drawMarker(vis, (vcx, vcy), (255, 0, 255), cv2.MARKER_CROSS, 14, 1)

    for i, (x, y, _, _) in enumerate(dots):
        color = (0, 255, 0) if i == 0 else (0, 180, 255)
        cv2.circle(vis, (int(x * scale), int(y * scale)), 6, color, 2)

    info = f"Dots:{len(dots)}"
    if nearest:
        nx, ny, dist, angle = nearest
        cv2.line(vis, (vcx, vcy), (int(nx * scale), int(ny * scale)), (0, 255, 0), 2)
        info += f" | {angle:+.0f}deg {dist:.0f}px"
    if status_text:
        info += f" | {status_text}"

    cv2.putText(vis, info, (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
    cv2.imshow(win_name, vis)
    if not preview_opened:
        cv2.setWindowProperty(win_name, cv2.WND_PROP_TOPMOST, 1)
        preview_opened = True
    if (cv2.waitKey(1) & 0xFF) == ord("q"):
        preview_enabled = False
        cv2.destroyAllWindows()


def filter_ignored_dots(dots, ignored_spots, radius_px=14):
    if not ignored_spots:
        return dots, (dots[0] if dots else None)
    kept = [
        d for d in dots
        if all(((d[0] - ix) ** 2 + (d[1] - iy) ** 2) ** 0.5 > radius_px for ix, iy in ignored_spots)
    ]
    return kept, (kept[0] if kept else None)


def _dot_center(d):
    """由红点的 (x, y, dist, angle) 反推小地图圆心。"""
    rad = math.radians(d[3])
    return d[0] - d[2] * math.sin(rad), d[1] + d[2] * math.cos(rad)


def pick_locked_dot(dots, locked_pos, max_jump=40, dist_tol=8, switch_margin=8):
    """
    始终以离自己最近的红点为目标。
    转身只会让红点绕圆心旋转、距离不变，所以锁定目标按"距离相同 + 靠近预测位置"匹配，
    转身预测有偏差也不会被别的怪抢走；只有出现比当前目标近 switch_margin 像素以上的怪才换目标。
    """
    if not dots:
        return None
    nearest = min(dots, key=lambda d: d[2])
    if locked_pos is None:
        return nearest
    cx, cy = _dot_center(nearest)
    lx, ly = locked_pos
    l_dist = math.hypot(lx - cx, ly - cy)
    cands = [
        d for d in dots
        if abs(d[2] - l_dist) <= dist_tol and math.hypot(d[0] - lx, d[1] - ly) <= max_jump
    ]
    if not cands:
        return nearest
    best = min(cands, key=lambda d: math.hypot(d[0] - lx, d[1] - ly) + abs(d[2] - l_dist) * 2)
    if best is not nearest and nearest[2] < best[2] - switch_margin:
        print(f"[换目标] 出现更近的怪 ({nearest[2]:.0f}px < {best[2]:.0f}px)，改打最近的")
        return nearest
    return best


def predict_pos_after_turn(cx, cy, dist, angle_deg, turn_key, hold_sec):
    turn_deg = hold_sec * turn_speed
    new_angle = angle_deg + turn_deg if turn_key == TURN_LEFT_KEY else angle_deg - turn_deg
    rad = math.radians(new_angle)
    return cx + dist * math.sin(rad), cy - dist * math.cos(rad)


def seek_nearest_mob(sct, region, ignored_spots, bars=None):
    """通过小地图红点转向并走近最近怪物，进入射程后返回 True；被停止则返回 False。"""
    global running
    moving_forward = False
    best_dist = None
    last_progress_time = time.time()
    tried_jump = False
    last_turn_dot = None
    locked_pos = None
    last_hp_check = 0.0
    prev_hp = None
    prev_pet_hp = None
    alerted_close = False
    consecutive_turns = 0
    has_range_box = bool(bars and "range_box" in bars)
    last_tab_time = 0.0
    pending_calib = None

    try:
        while running:
            if surfacing:
                if moving_forward:
                    moving_forward = False
                release_move_keys()
                last_progress_time = time.time()
                time.sleep(LOOP_INTERVAL)
                continue

            # 定期检查人物或宝宝血量是否突然下降（说明正在被怪打）
            under_attack = False
            if bars and (time.time() - last_hp_check >= 0.4):
                last_hp_check = time.time()
                hp, _, pet_hp = read_all_status(sct, bars)
                if prev_hp is not None and hp < prev_hp - 2.0:
                    under_attack = True
                    print(f"[遇袭] 人物掉血 ({prev_hp:.0f}% -> {hp:.0f}%)，优先反击最近目标！")
                elif prev_pet_hp is not None and pet_hp < prev_pet_hp - 2.0:
                    under_attack = True
                    print(f"[遇袭] 宝宝掉血 ({prev_pet_hp:.0f}% -> {pet_hp:.0f}%)，优先反击最近目标！")
                prev_hp = hp if under_attack else max(prev_hp or 0.0, hp)
                prev_pet_hp = pet_hp if under_attack else max(prev_pet_hp or 0.0, pet_hp)

            shot = sct.grab(region)
            img = np.asarray(shot)[:, :, :3]
            dots, _, _ = detect_red_dots(img)
            dots, _ = filter_ignored_dots(dots, ignored_spots)

            # 若有贴脸怪或正在掉血遇袭，放弃远处的锁定目标，改打离自己最近的怪
            if dots and (dots[0][2] <= DANGER_CLOSE_PX or under_attack):
                nearest = dots[0]
                locked_pos = (nearest[0], nearest[1])
                if not alerted_close:
                    print(f"[贴脸反击] 优先锁定最近怪物 ({nearest[2]:.0f}px, {nearest[3]:+.0f}°)")
                    alerted_close = True
            else:
                alerted_close = False
                nearest = pick_locked_dot(dots, locked_pos)

            if nearest is None:
                draw_minimap_preview(img, dots, None, "WAIT")
                if moving_forward:
                    keyboard.release(MOVE_FORWARD_KEY)
                    moving_forward = False
                last_turn_dot = None
                locked_pos = None
                pending_calib = None
                consecutive_turns = 0
                if under_attack:
                    # 怪可能已贴到中心小箭头里导致小地图看不到红点，直接反击
                    release_move_keys()
                    return True
                print("[寻怪] 小地图未发现目标点，原地等待刷新...")
                best_dist = None
                last_progress_time = time.time()
                tried_jump = False
                time.sleep(0.5)
                continue

            nx, ny, dist, angle = nearest
            was_locked = locked_pos is not None
            locked_pos = (nx, ny)

            # 用上一次原地转身的结果实测转速，后续转身更一步到位
            if pending_calib is not None:
                p_angle, p_key, p_hold = pending_calib
                pending_calib = None
                if was_locked and not under_attack:
                    update_turn_speed(p_angle, angle, p_key, p_hold, dist)

            # 奔跑中小角度偏差：不松 W，边跑边轻点转向键修正，走位连贯不再一顿一顿
            if moving_forward and STEER_DEADZONE < abs(angle) <= STEER_MAX_ANGLE:
                draw_minimap_preview(img, dots, nearest, "STEER")
                consecutive_turns += 1
                if consecutive_turns > 12:
                    ignored_spots.append((nx, ny))
                    print(f"[防乱转] 边跑边修正多次仍未对准，已屏蔽该位置 ({nx:.0f}, {ny:.0f})")
                    consecutive_turns = 0
                    locked_pos = None
                    continue
                turn_key = TURN_LEFT_KEY if angle < 0 else TURN_RIGHT_KEY
                hold = turn_hold_for(angle, 0.85)
                keyboard.press(turn_key)
                time.sleep(hold)
                keyboard.release(turn_key)
                cx, cy, _ = minimap_geometry(img.shape[0], img.shape[1])
                locked_pos = predict_pos_after_turn(cx, cy, dist, angle, turn_key, hold)
                time.sleep(LOOP_INTERVAL)
                continue

            if abs(angle) > (STEER_MAX_ANGLE if moving_forward else ANGLE_DEADZONE):
                draw_minimap_preview(img, dots, nearest, "TURN")
                if moving_forward:
                    keyboard.release(MOVE_FORWARD_KEY)
                    moving_forward = False

                # 新发现目标先确认一帧还在，避免单帧地形反光误触发乱转
                if not was_locked and not under_attack:
                    time.sleep(0.08)
                    continue

                # 如果上次转向后目标点几乎没动，说明它是不会旋转的固定 UI 图标，自动屏蔽
                if last_turn_dot is not None:
                    px, py, prev_hold = last_turn_dot
                    if prev_hold >= 0.10 and dist >= 20 and ((nx - px) ** 2 + (ny - py) ** 2) ** 0.5 < 5:
                        ignored_spots.append((nx, ny))
                        last_turn_dot = None
                        locked_pos = None
                        consecutive_turns = 0
                        print(f"[屏蔽固定图标] 已自动忽略 ({nx:.0f}, {ny:.0f})，重新寻找真实目标")
                        continue

                consecutive_turns += 1
                if consecutive_turns > 8:
                    ignored_spots.append((nx, ny))
                    print(f"[防乱转] 连续 8 次转向仍未对准，已屏蔽该位置 ({nx:.0f}, {ny:.0f}) 并暂停 1 秒")
                    consecutive_turns = 0
                    locked_pos = None
                    last_turn_dot = None
                    time.sleep(1.0)
                    continue

                turn_key = TURN_LEFT_KEY if angle < 0 else TURN_RIGHT_KEY
                hold = turn_hold_for(angle, TURN_AIM_RATIO)
                print(f"[转向] 偏角 {angle:+.0f}°，按 {turn_key.upper()} {hold:.2f}s（转速 {turn_speed:.0f}°/s）")
                keyboard.press(turn_key)
                time.sleep(hold)
                keyboard.release(turn_key)
                time.sleep(0.08)
                cx, cy, _ = minimap_geometry(img.shape[0], img.shape[1])
                locked_pos = predict_pos_after_turn(cx, cy, dist, angle, turn_key, hold)
                last_turn_dot = (nx, ny, hold)
                pending_calib = (angle, turn_key, hold)
                last_progress_time = time.time()
                continue

            consecutive_turns = 0
            last_turn_dot = None

            # 若已框选 RangeDisplay，靠近到 46px 内才允许由数字确认进入射程（防止 54px 等过远距离误停）
            if has_range_box and dist <= ATTACK_DISTANCE_PX + 6:
                r_status = read_range_status(sct, bars)
                if r_status in ("in_range", "melee"):
                    yr = read_range_yards(sct, bars)
                    draw_minimap_preview(img, dots, nearest, "ATTACK")
                    release_move_keys()
                    time.sleep(0.15)
                    print(f"[RangeDisplay 到位] {yr} ({r_status}, {dist:.0f}px)，开始攻击！")
                    return True
                if r_status == "none" and (time.time() - last_tab_time >= 0.8):
                    last_tab_time = time.time()
                    tap('tab')
                    time.sleep(0.12)
                    r_status = read_range_status(sct, bars, max_age=0)
                    if r_status in ("in_range", "melee"):
                        yr = read_range_yards(sct, bars)
                        draw_minimap_preview(img, dots, nearest, "ATTACK")
                        release_move_keys()
                        time.sleep(0.15)
                        print(f"[RangeDisplay 到位] Tab 选中后 {yr} ({r_status}, {dist:.0f}px)，开始攻击！")
                        return True
                # 如果已经非常贴脸(<=14px)且 Tab 后仍未识别到数字，才兜底开打；若显示 too_far 绝不开打
                if r_status == "none" and dist <= 14:
                    tap('tab')
                    time.sleep(0.12)
                    r_check = read_range_status(sct, bars, max_age=0)
                    if r_check == "too_far":
                        pass
                    else:
                        draw_minimap_preview(img, dots, nearest, "ATTACK")
                        release_move_keys()
                        time.sleep(0.15)
                        print(f"[兜底到位] 目标已贴近 ({dist:.0f}px)，开始攻击！")
                        return True
            elif not has_range_box and dist <= ATTACK_DISTANCE_PX:
                draw_minimap_preview(img, dots, nearest, "ATTACK")
                release_move_keys()
                time.sleep(0.15)  # 等人物停稳再读条攻击
                print(f"[到位] 目标距离 {dist:.0f}px <= {ATTACK_DISTANCE_PX}px，开始攻击！")
                return True

            draw_minimap_preview(img, dots, nearest, "RUN")

            # 已对准且尚未进入射程，按住 W 前进
            if not moving_forward:
                keyboard.press(MOVE_FORWARD_KEY)
                moving_forward = True
                best_dist = dist
                last_progress_time = time.time()
                tried_jump = False
                print(f"[前进] 对准目标 ({dist:.0f}px)，按住 {MOVE_FORWARD_KEY.upper()} 靠近")
            else:
                if best_dist is None or dist < best_dist - 3:
                    best_dist = dist
                    last_progress_time = time.time()
                    tried_jump = False
                elif time.time() - last_progress_time > STUCK_TIMEOUT:
                    if not tried_jump:
                        tried_jump = True
                        last_progress_time = time.time()
                        print("[防卡死] 距离未缩短，尝试跳跃一次")
                        tap('space')
                    else:
                        print("[防卡死] 移动受阻，自动停止")
                        running = False
                        return False

            time.sleep(LOOP_INTERVAL)
    finally:
        release_move_keys()
    return False


def run_combat_sequence(sct=None, bars=None, skip_tab=False):
    has_target_bar = bool(sct and bars and "target_hp" in bars)
    has_range_box = bool(sct and bars and "range_box" in bars)
    saw_target_alive = False
    min_thp = 100.0
    target_dead = False
    ran_to_melee = False

    def has_live_target():
        """当前是否已选中一个活着的目标。"""
        if not sct or not bars:
            return False
        if has_target_bar:
            thp = read_target_hp(sct, bars)
            if thp is None or thp <= 2.0:
                return False
        if has_range_box:
            return read_range_status(sct, bars, max_age=0) != "none"
        return has_target_bar

    def in_melee_deadzone():
        return has_range_box and read_range_status(sct, bars) == "melee"

    def need_close_in():
        return (
            not ran_to_melee
            and has_target_bar
            and has_range_box
            and saw_target_alive
            and not target_dead
            and min_thp <= 25.0
            and read_range_status(sct, bars) != "melee"
        )

    def run_into_melee():
        nonlocal ran_to_melee
        ran_to_melee = True
        print(f"[近身收尾] 目标血量 {min_thp:.0f}% <= 25% 且距离 >8 码，按住 {MOVE_FORWARD_KEY.upper()} 跑近身砍！")
        keyboard.press(MOVE_FORWARD_KEY)
        try:
            deadline = time.time() + 5.0
            while running and time.time() < deadline:
                if check_target_state() == "dead":
                    return "dead"
                if read_range_status(sct, bars) == "melee":
                    print("[近身到位] 已进入 8 码内，切换近战砍杀！")
                    return "melee"
                time.sleep(0.15)
        finally:
            keyboard.release(MOVE_FORWARD_KEY)
            time.sleep(0.1)
        return "melee" if running else "stopped"

    def check_target_state():
        """返回 'dead' (已死亡/目标消失)、'alive' (仍存活)、或 None。"""
        nonlocal saw_target_alive, min_thp, target_dead
        if not has_target_bar:
            return None
        thp = read_target_hp(sct, bars)
        if thp is None:
            return None
        if thp > 2.0:
            # 若血量比之前见过的最低值突然暴涨 >25%，说明原目标已死且目标框消失露出了背景
            if saw_target_alive and thp > min_thp + 25.0:
                print(f"[目标消失] 血量异常跳升 ({min_thp:.0f}% -> {thp:.0f}%)，判定目标已死，停止输出")
                target_dead = True
                return "dead"
            saw_target_alive = True
            min_thp = min(min_thp, thp)
            return "alive"
        if saw_target_alive:
            time.sleep(0.2)
            thp2 = read_target_hp(sct, bars)
            if thp2 is not None and thp2 <= 1.5:
                print("[击杀] 目标血量归零，提前结束输出！")
                target_dead = True
                return "dead"
        return None

    def exec_step(key, low, high, check_kill=False):
        if not running:
            return False
        tap(key)
        if high > 0:
            delay = random.uniform(low, high)
            print(f"[按键] {key}（等待 {delay:.2f} 秒）")
            end_time = time.time() + delay
            last_check = 0.0
            while running and time.time() < end_time:
                if check_kill and has_target_bar and (time.time() - last_check >= KILL_CHECK_INTERVAL):
                    last_check = time.time()
                    if check_target_state() == "dead":
                        return "killed"
                    if need_close_in():
                        return "close_in"
                time.sleep(0.05)
        else:
            print(f"[按键] {key}")
        return True

    # 根据开怪时是否已贴脸选择起手序列
    use_melee = in_melee_deadzone()
    active_seq = MELEE_SEQUENCE if use_melee else RANGED_SEQUENCE
    if use_melee:
        print("[近战模式] 目标处于 0~8 码盲区，切换近战输出序列")

    switched_to_melee = use_melee
    for i, (key, low, high) in enumerate(active_seq):
        if not running:
            return False
        if key == 'tab':
            if skip_tab:
                continue
            # 寻怪阶段已用 Tab 选中了目标，此时再按 Tab 会切到别的怪，已有活目标就不再按
            if has_live_target():
                print("[保持目标] 已选中存活目标，跳过 Tab 防止切换怪物")
                continue
        if has_target_bar and i >= 2:
            if check_target_state() == "dead":
                break
        # 远程输出途中若怪冲进 0~8 码盲区，或血量<=25%且距离>8码，立刻改打近战技能
        if not switched_to_melee and i >= 3 and (in_melee_deadzone() or need_close_in()):
            if need_close_in():
                if run_into_melee() == "dead":
                    break
            else:
                print("[切换近战] 怪物已贴脸（0~8 码盲区），改打近战技能 (4->2->1)")
            switched_to_melee = True
            for mkey, mlow, mhigh in MELEE_SEQUENCE[2:]:
                if not running or check_target_state() == "dead":
                    break
                if exec_step(mkey, mlow, mhigh, check_kill=True) == "killed":
                    break
            break
        res = exec_step(key, low, high, check_kill=(i >= 2 and not switched_to_melee))
        if res == "killed":
            break
        if res == "close_in" and not switched_to_melee:
            if run_into_melee() == "dead":
                break
            switched_to_melee = True
            for mkey, mlow, mhigh in MELEE_SEQUENCE[2:]:
                if not running or check_target_state() == "dead":
                    break
                if exec_step(mkey, mlow, mhigh, check_kill=True) == "killed":
                    break
            break

    # 若一轮技能打完怪物确认还活着，按当前距离选远程或近战补刀（最多补 3 轮）
    if running and has_target_bar and saw_target_alive and not target_dead:
        extra_rounds = 0
        while running and extra_rounds < 3:
            if check_target_state() != "alive":
                break
            if need_close_in():
                if run_into_melee() == "dead":
                    break
                switched_to_melee = True
            thp = read_target_hp(sct, bars) or 0.0
            extra_rounds += 1
            if in_melee_deadzone() or switched_to_melee:
                filler = (('4', 1.6, 1.9), ('2', 1.6, 1.9), ('1', 1.6, 1.9))
                mode_name = "近战补刀 (4->2->1)"
            else:
                filler = (('=', 1.6, 1.9), ('7', 2.2, 2.5), ('4', 1.6, 1.9))
                mode_name = "远程补刀 (=->7->4)"
            print(f"[补刀] 目标剩余血量 {thp:.0f}%，第 {extra_rounds} 轮 {mode_name}")
            killed = False
            for key, low, high in filler:
                if not running or check_target_state() == "dead":
                    killed = True
                    break
                if exec_step(key, low, high, check_kill=True) == "killed":
                    killed = True
                    break
            if killed:
                break

    if running and LOOT_SEQUENCE and LOOT_PREPARE_DELAY > 0:
        print(f"[准备拾取] 等待 {LOOT_PREPARE_DELAY:.1f} 秒...")
        end_wait = time.time() + LOOT_PREPARE_DELAY
        while running and time.time() < end_wait:
            time.sleep(0.1)

    for key, low, high in LOOT_SEQUENCE:
        if not running:
            return False
        exec_step(key, low, high, check_kill=False)

    return running


def recover_if_needed(sct, bars):
    """开怪前检查自身血蓝与宝宝血量，低于阈值时自动治疗/绷带/吃喝等待恢复。"""
    global last_bandage_time
    hp, mana, pet_hp = read_all_status(sct, bars)
    print(f"[状态] 人物血量 {hp:.0f}% | 蓝量 {mana:.0f}% | 宝宝血量 {pet_hp:.0f}%")

    if pet_hp < PET_HP_LOW:
        if PET_HEAL_KEY:
            print(f"[宠物治疗] 宝宝血量 {pet_hp:.0f}% < {PET_HP_LOW}%，按 {PET_HEAL_KEY}")
            tap(PET_HEAL_KEY)
            time.sleep(1.8)
        else:
            print(f"[提示] 宝宝血量偏低 ({pet_hp:.0f}%)，可在配置区填写 PET_HEAL_KEY 自动治疗")

    need_hp = hp < PLAYER_HP_LOW
    need_mana = mana < PLAYER_MANA_LOW
    if not (need_hp or need_mana):
        return

    release_move_keys()

    # 仅缺血且不缺蓝时，优先用绷带（冷却内则回退到吃食物）
    prev_hp, prev_pet_hp = hp, pet_hp
    if need_hp and not need_mana and BANDAGE_KEY and (time.time() - last_bandage_time >= BANDAGE_COOLDOWN):
        print(f"[绷带] 仅血量偏低 ({hp:.0f}% < {PLAYER_HP_LOW}%)，优先按 {BANDAGE_KEY} 绷带回血")
        tap(BANDAGE_KEY)
        last_bandage_time = time.time()
        for _ in range(8):
            if not running:
                return
            time.sleep(1.0)
            hp, mana, pet_hp = read_all_status(sct, bars)
            print(f"[绷带中] 血量 {hp:.0f}% | 蓝量 {mana:.0f}% | 宝宝 {pet_hp:.0f}%")
            if hp < prev_hp - 2.0 or pet_hp < prev_pet_hp - 2.0:
                print("[遇袭] 绷带时人物或宝宝受到攻击，立即停止并反击！")
                return
            prev_hp, prev_pet_hp = max(prev_hp, hp), max(prev_pet_hp, pet_hp)
            if hp >= REST_TARGET_HP:
                print("[绷带完成] 血量已恢复，继续寻怪")
                return
        if hp >= PLAYER_HP_LOW:
            return
        print("[提示] 绷带后血量仍低，改用食物补充")

    # 既缺血又缺蓝（不能和绷带同时用），或绷带在冷却中 -> 吃喝恢复
    if need_hp and EAT_KEY:
        print(f"[回血] 人物血量 {hp:.0f}% < {PLAYER_HP_LOW}%，按 {EAT_KEY}")
        tap(EAT_KEY)
        time.sleep(0.4)
    if need_mana and DRINK_KEY:
        print(f"[回蓝] 人物蓝量 {mana:.0f}% < {PLAYER_MANA_LOW}%，按 {DRINK_KEY}")
        tap(DRINK_KEY)

    print("[休息] 等待血蓝恢复...")
    deadline = time.time() + MAX_REST_SECONDS
    while running and time.time() < deadline:
        time.sleep(1.0)
        hp, mana, pet_hp = read_all_status(sct, bars)
        print(f"[恢复中] 血量 {hp:.0f}% | 蓝量 {mana:.0f}% | 宝宝 {pet_hp:.0f}%")
        if hp < prev_hp - 2.0 or pet_hp < prev_pet_hp - 2.0:
            print("[遇袭] 休息时人物或宝宝受到攻击，立即起身反击！")
            return
        prev_hp, prev_pet_hp = max(prev_hp, hp), max(prev_pet_hp, pet_hp)
        if hp >= REST_TARGET_HP and mana >= REST_TARGET_MANA:
            print("[恢复完成] 状态良好，继续寻怪")
            return


def main():
    global running, loot_pending

    region = None
    if AUTO_NAVIGATE:
        region = load_region()
        if not region:
            print("未检测到小地图区域配置，请先框选右上角圆形小地图...")
            region = select_region_gui()
            if not region:
                print("未框选区域，已退出。")
                return
            save_region(region)

    bars = load_bars() if ENABLE_STATUS_CHECK else None

    print("=" * 55)
    print("WoW 模拟按键脚本 - 射击猎人")
    print(f"打怪热键: 鼠标 {TOGGLE_BUTTON.name.upper()} (前进键)")
    print(f"拾取+剥皮热键: 鼠标 {LOOT_BUTTON.name.upper()} (后退键，连续按两次 {INTERACT_KEY.upper()})")
    print(f"小地图寻怪: {'开启' if AUTO_NAVIGATE else '关闭'} | 连续循环: {'开启' if AUTO_LOOP else '关闭'}")
    print(f"血蓝监控: {'已加载 (bar_regions.json)' if bars else '未框选 (可先运行 status_bars.py 框选三条状态条)'}")
    if region:
        print(f"小地图区域: {region['width']}x{region['height']} @ ({region['left']},{region['top']})，射程阈值 {ATTACK_DISTANCE_PX}px")
    print(f"呼吸检测: {'开启 (呼吸 < ' + str(BREATH_LOW) + '% 按住空格上浮)' if ENABLE_BREATH_CHECK else '关闭'}")
    print(f"按键顺序: {sequence_str()}")
    print("=" * 55)

    listener = mouse.Listener(on_click=on_click)
    listener.start()
    if ENABLE_BREATH_CHECK:
        threading.Thread(target=breath_watcher, name="breath", daemon=True).start()

    try:
        ignored_spots = []
        with new_sct() as sct:
            if region:
                ccx, ccy, src = calibrate_center(np.asarray(sct.grab(region))[:, :, :3])
                print(f"[小地图圆心] {CENTER_SOURCE_TEXT[src]} ({ccx:.1f}, {ccy:.1f})")
            while True:
                if loot_pending:
                    loot_pending = False
                    loot_and_skin()
                elif running:
                    if bars:
                        recover_if_needed(sct, bars)
                        if not running:
                            continue

                    already_has_target = False
                    if bars and "target_hp" in bars:
                        thp = read_target_hp(sct, bars)
                        if thp is not None and thp > 2.0:
                            if "range_box" in bars:
                                r_status = read_range_status(sct, bars)
                                if r_status in ("in_range", "melee"):
                                    already_has_target = True
                                    print(f"[已有目标] 当前目标血量 {thp:.0f}% ({r_status})，直接开打！")
                            else:
                                already_has_target = True
                                print(f"[已有目标] 当前目标血量 {thp:.0f}%，直接开打！")

                    if not already_has_target and AUTO_NAVIGATE:
                        if not seek_nearest_mob(sct, region, ignored_spots, bars):
                            continue
                    if run_combat_sequence(sct, bars, skip_tab=already_has_target):
                        print(f"[完成] 已按完 {sequence_str()}")
                        if not AUTO_LOOP:
                            running = False
                            print("[停止] 单轮完成，自动停止")
                else:
                    if AUTO_NAVIGATE and SHOW_MINIMAP_PREVIEW and region:
                        shot = sct.grab(region)
                        img = np.asarray(shot)[:, :, :3]
                        dots, nearest, _ = detect_red_dots(img)
                        dots, nearest = filter_ignored_dots(dots, ignored_spots)
                        draw_minimap_preview(img, dots, nearest, "IDLE")
                    time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n脚本已退出")
    finally:
        _stop_watchers.set()
        release_move_keys()
        try:
            keyboard.release(SURFACE_KEY)
        except Exception:
            pass
        if SHOW_MINIMAP_PREVIEW:
            cv2.destroyAllWindows()
        listener.stop()


if __name__ == "__main__":
    main()
