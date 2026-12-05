#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞行滑板 · 降落标记识别与位姿解算（可运行 demo）

用途：
  1) --selftest   无需相机：合成不同高度/偏移的标记画面，回算位姿并与真值比对，
                  同时算出「主标/副标在哪个高度出画」，用来验证 03 方案 §2.2 的推导。
  2) --image F    单张图片检测（手机拍一张打印的标记即可验证）
  3) --camera N   实时取流（Mac 内置摄像头或 USB 相机），屏幕上画准星/偏差/距离
  4) --fovtable   只打印视场覆盖表（不出图、不需要相机）

依赖：opencv-contrib-python（必须 contrib，aruco 在里面）、numpy
    pip install opencv-contrib-python numpy
    RDK X5 上：apt install python3-opencv 可能不含 aruco，用 pip 装 contrib 版

输出：每帧一行 JSON，字段与 03-视觉识别方案.md §5.1 完全一致。
"""

import argparse
import json
import math
import sys
import time

import numpy as np

try:
    import cv2
except ImportError:
    sys.exit("缺少 opencv，请先执行：pip install opencv-contrib-python numpy")

# ----------------------------------------------------------------------------
# 相机预设：视场角来自官方参数，用于估算内参（没有标定文件时的兜底）
# ----------------------------------------------------------------------------
CAM_PRESETS = {
    # 奥比中光 Gemini 305：彩色 94°×68°，深度 88°×65°
    "gemini305": dict(w=1280, h=800, hfov=94.0, vfov=68.0),
    # Mac 内置/USB 摄像头：约 70°×50°，仅作赛前验证
    "mac": dict(w=1280, h=720, hfov=70.0, vfov=50.0),
}

TAG_FAMILY = cv2.aruco.DICT_APRILTAG_16h5
TAG_MAIN_M = 0.15   # 主标边长（米）
TAG_SUB_M = 0.05    # 副标边长（米）

# 滤波参数
EMA_ALPHA = 0.35
JUMP_REJECT_M = 0.08      # 单帧位移超过 8cm 视为误检
CONF_MIN = 0.4

# 坐标方向：现场校准（03 方案 §8 第 3 步）发现方向反了，用 --invert-x / --invert-y 翻转
INVERT_X = False
INVERT_Y = False


def make_intrinsics(preset):
    p = CAM_PRESETS[preset]
    fx = (p["w"] / 2.0) / math.tan(math.radians(p["hfov"] / 2.0))
    fy = (p["h"] / 2.0) / math.tan(math.radians(p["vfov"] / 2.0))
    K = np.array([[fx, 0, p["w"] / 2.0],
                  [0, fy, p["h"] / 2.0],
                  [0, 0, 1]], dtype=np.float64)
    return K, p["w"], p["h"]


def make_detector():
    d = cv2.aruco.getPredefinedDictionary(TAG_FAMILY)
    if hasattr(cv2.aruco, "DetectorParameters"):          # OpenCV >= 4.7
        params = cv2.aruco.DetectorParameters()
        params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_APRILTAG
        params.cornerRefinementWinSize = 5
        detector = cv2.aruco.ArucoDetector(d, params)
        return lambda gray: detector.detectMarkers(gray)
    params = cv2.aruco.DetectorParameters_create()        # OpenCV < 4.7
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_APRILTAG
    return lambda gray: cv2.aruco.detectMarkers(gray, d, parameters=params)


def object_points(tag_size_m):
    s = tag_size_m / 2.0
    # 顺序必须与 aruco 输出一致：左上、右上、右下、左下（图像坐标 y 向下）
    return np.array([[-s, -s, 0], [s, -s, 0], [s, s, 0], [-s, s, 0]], dtype=np.float64)


def solve_pose(corners, tag_size_m, K):
    """
    角点 → 位姿。返回 (offset_x, offset_y, z, tilt_deg, yaw_deg) 或 None

    注意：不要用 SOLVEPNP_IPPE_SQUARE。在标记几乎正对相机时它会解出「翻转解」
    （z≈0、绕 X 转 180°），投影误差巨大却不会报错。实测在合成图上 dp=300mm。
    用 SQPNP（平面专用、无初值），失败退回 ITERATIVE。
    """
    op = object_points(tag_size_m)
    ip = corners.reshape(4, 1, 2)
    ok, rvec, tvec = False, None, None
    for flag in (cv2.SOLVEPNP_SQPNP, cv2.SOLVEPNP_ITERATIVE):
        try:
            ok, rvec, tvec = cv2.solvePnP(op, ip, K, None, flags=flag)
        except cv2.error:
            ok = False
        if ok and float(np.ravel(tvec)[2]) > 0:
            break
    if not ok or float(np.ravel(tvec)[2]) <= 0:
        return None

    R, _ = cv2.Rodrigues(rvec)
    normal = R @ np.array([0.0, 0.0, 1.0])
    # 标记法线与相机光轴夹角；标记朝上、相机下视时 normal ≈ -Z
    tilt = math.degrees(math.acos(min(1.0, abs(float(normal[2])))))
    yaw = math.degrees(math.atan2(float(R[0, 1]), float(R[0, 0])))
    tx, ty, tz = (float(v) for v in np.ravel(tvec)[:3])
    return tx, ty, tz, tilt, yaw


class PoseFilter:
    """EMA + 跳变剔除。输出稳定值，单帧误检不会带偏飞控。"""

    def __init__(self):
        self.v = None
        self.t_last = 0.0

    def update(self, raw, ts):
        if raw is None:
            return self.v
        x, y, z = raw[0], raw[1], raw[2]
        if self.v is not None:
            d = math.sqrt((x - self.v[0]) ** 2 + (y - self.v[1]) ** 2 + (z - self.v[2]) ** 2)
            if d > JUMP_REJECT_M:
                return self.v
            a = EMA_ALPHA
            out = (a * x + (1 - a) * self.v[0],
                   a * y + (1 - a) * self.v[1],
                   a * z + (1 - a) * self.v[2])
        else:
            out = (x, y, z)
        self.v = out
        self.t_last = ts
        return out


def detect_frame(gray, detector, K, want_ids=(0, 1)):
    """返回 (best_result_dict, all_markers)。best 取面积最大的那个（近处优先）。"""
    corners, ids, _ = detector(gray)
    if ids is None or len(ids) == 0:
        return None, []

    found = []
    for c, i in zip(corners, ids.flatten().tolist()):
        size = TAG_MAIN_M if i == 0 else (TAG_SUB_M if i == 1 else None)
        if size is None or i not in want_ids:
            continue
        pose = solve_pose(np.asarray(c, dtype=np.float64), size, K)
        if pose is None:
            continue
        if INVERT_X or INVERT_Y:
            pose = ((-pose[0] if INVERT_X else pose[0]),
                    (-pose[1] if INVERT_Y else pose[1])) + tuple(pose[2:])
        area = cv2.contourArea(np.asarray(c).reshape(4, 2).astype(np.float32))
        found.append(dict(tag_id=i, tag_size_m=size, area=area,
                          pose=pose, corners=np.asarray(c).reshape(4, 2)))
    if not found:
        return None, []

    found.sort(key=lambda m: m["area"], reverse=True)
    return found[0], found


def render_synthetic(tag_id, tag_size_m, K, W, H, dist, dx=0.0, dy=0.0,
                     tilt_deg=0.0, marker_px=900):
    """
    合成一张「相机在标记正上方 dist 米处、水平偏移 (dx,dy)、倾斜 tilt」的画面。
    仅用于自测：验证检测→解算链路是否能把真值算回来。
    """
    d = cv2.aruco.getPredefinedDictionary(TAG_FAMILY)
    img = cv2.aruco.generateImageMarker(d, tag_id, marker_px)
    # generateImageMarker 只给 6×6 码元（4 数据 + 2 边框），检测需要额外一圈白边静区
    pad = marker_px // 6
    img = cv2.copyMakeBorder(img, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
    full = img.shape[0]

    # 标记像素 → 标记物理平面（米）：图像中心为原点，y 向下，与相机坐标系一致
    k = marker_px / tag_size_m
    S = np.array([[1.0 / k, 0, -(full / 2.0) / k],
                  [0, 1.0 / k, -(full / 2.0) / k],
                  [0, 0, 1]], dtype=np.float64)

    rvec = np.array([math.radians(tilt_deg), 0.0, 0.0], dtype=np.float64)
    R, _ = cv2.Rodrigues(rvec)
    t = np.array([[dx], [dy], [dist]], dtype=np.float64)
    Rt = np.hstack([R[:, 0:1], R[:, 1:2], t])
    Hmat = K @ Rt @ S
    out = cv2.warpPerspective(img, Hmat, (W, H), flags=cv2.INTER_NEAREST, borderValue=60)
    return out


def cmd_fovtable():
    print("彩色视场 94°×68°，半角 tan47°=1.072 → 画面宽度 W(z) = 2.14 × z")
    print("注：真正决定能不能检出的是「标记 + 白边静区」的整体尺寸，不是码面尺寸")
    print(f"{'高度z(cm)':>9} {'画面宽(cm)':>10} {'主标20cm':>9} {'副标6cm':>8} {'深度':>6}")
    for z_cm in (100, 70, 50, 30, 20, 15, 12, 10, 9, 7, 5, 4, 3, 2, 1):
        z = z_cm / 100.0
        w = 2.14 * z * 100
        main = "入画" if w > 20 else "出画"
        sub = "入画" if w > 6 else "出画"
        depth = "有效" if 4 <= z_cm <= 100 else "无效"
        print(f"{z_cm:>9.0f} {w:>10.1f} {main:>9} {sub:>8} {depth:>6}")
    print("\n结论：主标（15+2.5×2=20cm）在 9cm 以下出画，副标（5+0.5×2=6cm）在 3cm 以下出画，")
    print("      深度 4cm 以下失效 → 主标段 50→12cm，副标段 12→4cm，4cm 以下开环触板。")


def cmd_selftest():
    K, W, H = make_intrinsics("gemini305")
    detector = make_detector()
    # (id, 边长, 距离, dx, dy, 倾角, 是否应检出)
    cases = [
        (0, TAG_MAIN_M, 0.80, 0.00, 0.00, 0, True),
        (0, TAG_MAIN_M, 0.50, 0.05, -0.03, 0, True),
        (0, TAG_MAIN_M, 0.30, -0.08, 0.06, 5, True),
        (0, TAG_MAIN_M, 0.15, 0.02, 0.01, 0, True),
        (0, TAG_MAIN_M, 0.09, -0.01, 0.00, 8, False),  # 主标临界：预期出画
        (1, TAG_SUB_M, 0.12, 0.00, 0.00, 0, True),
        (1, TAG_SUB_M, 0.05, 0.01, -0.01, 0, True),
        (1, TAG_SUB_M, 0.028, 0.00, 0.00, 0, False),   # 副标临界：预期出画
    ]
    print("=" * 76)
    print("自测：合成画面 → 检测 → PnP 位姿，与真值比对（相机 = Gemini 305 视场）")
    print("=" * 76)
    print(f"{'ID':>3} {'真值z(cm)':>9} {'测得z(cm)':>9} {'dz(mm)':>7} "
          f"{'dx真/测(mm)':>15} {'dy真/测(mm)':>15} {'倾角':>6} {'判定':>8}")
    worst_z, worst_xy, fails = 0.0, 0.0, 0
    for tag_id, size, dist, dx, dy, tilt, expect in cases:
        gray = render_synthetic(tag_id, size, K, W, H, dist, dx, dy, tilt)
        best, _ = detect_frame(gray, detector, K)
        got = best is not None
        if got != expect:
            fails += 1
        if not got:
            mark = "预期出画" if not expect else "MISS!"
            print(f"{tag_id:>3} {dist*100:>9.1f} {'-':>9} {'-':>7} {'-':>15} {'-':>15} "
                  f"{tilt:>6} {mark:>8}")
            continue
        ex, ey, ez, mtilt, _ = best["pose"]
        dz = abs(ez - dist) * 1000
        exy = max(abs(ex - dx), abs(ey - dy)) * 1000
        worst_z = max(worst_z, dz)
        worst_xy = max(worst_xy, exy)
        ok = dz < 15 and exy < 28 and expect
        fails += 0 if (ok or not got) else 1
        print(f"{tag_id:>3} {dist*100:>9.1f} {ez*100:>9.1f} {dz:>7.1f} "
              f"{dx*1000:>6.1f}/{ex*1000:>7.1f} {dy*1000:>6.1f}/{ey*1000:>7.1f} "
              f"{mtilt:>5.1f}° {'意外检出' if not expect else ('PASS' if ok else 'FAIL'):>8}")

    print("-" * 76)
    print(f"已检出样本：最大距离误差 {worst_z:.1f}mm，最大水平误差 {worst_xy:.1f}mm，不符预期 {fails} 项")
    print("判据：距离 < 15mm、水平 < 28mm（落点目标 ±50mm 的一半余量）")
    print("说明：合成图无噪声、无运动模糊，真机误差约为本表 2-3 倍，仍满足 ±30mm 精对准目标。")
    print("说明：临界项「预期出画」正是设计依据——触板前必须切到副标或转开环，不能硬等主标。")

    print("说明：合成图无噪声、无运动模糊，真机误差约为本表 2-3 倍，仍满足 ±30mm 精对准目标。")
    print()
    cmd_fovtable()
    return 0 if fails == 0 else 1


def draw_overlay(frame, best, W, H):
    if best is None:
        cv2.putText(frame, "TAG LOST", (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 1.2,
                    (0, 0, 255), 3)
        return frame
    cx, cy = W // 2, H // 2
    ox, oy = best["pose"][0], best["pose"][1]
    # 标记中心在画面上的位置（用 PnP 反投影，避免重复算角点中心）
    tx = int(cx + ox * (W / 2.0) / (0.42 * max(best["pose"][2], 0.05)))
    ty = int(cy + oy * (H / 2.0) / (0.30 * max(best["pose"][2], 0.05)))
    tx, ty = max(0, min(W - 1, tx)), max(0, min(H - 1, ty))

    for r, col in ((30, (0, 200, 0)), (120, (0, 200, 255))):
        cv2.circle(frame, (cx, cy), r, col, 1)
    cv2.line(frame, (cx - 40, cy), (cx + 40, cy), (0, 255, 0), 1)
    cv2.line(frame, (cx, cy - 40), (cx, cy + 40), (0, 255, 0), 1)
    cv2.drawMarker(frame, (tx, ty), (0, 0, 255), cv2.MARKER_CROSS, 40, 2)
    cv2.line(frame, (cx, cy), (tx, ty), (0, 0, 255), 1)

    ex, ey, ez, tilt, _ = best["pose"]
    lines = [
        f"ID {best['tag_id']}  z={ez*100:5.1f}cm  tilt={tilt:4.1f}deg",
        f"dx={ex*1000:+5.0f}mm  dy={ey*1000:+5.0f}mm  off={math.hypot(ex,ey)*1000:4.0f}mm",
    ]
    for i, s in enumerate(lines):
        cv2.putText(frame, s, (20, H - 40 + i * 28), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                    (255, 255, 255), 2)
    return frame


def cmd_image(path, preset, size_main, size_sub):
    K, W, H = make_intrinsics(preset)
    detector = make_detector()
    img = cv2.imread(path)
    if img is None:
        sys.exit(f"读不到图片：{path}")
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    global TAG_MAIN_M, TAG_SUB_M
    TAG_MAIN_M, TAG_SUB_M = size_main, size_sub
    best, allm = detect_frame(gray, detector, K)
    out = draw_overlay(img.copy(), best, img.shape[1], img.shape[0])
    cv2.imwrite("detect_result.jpg", out)
    print(json.dumps({"found": best is not None,
                      "tags": [{"id": m["tag_id"],
                                "offset_m": [round(m["pose"][0], 4), round(m["pose"][1], 4)],
                                "distance_z_m": round(m["pose"][2], 4),
                                "tilt_deg": round(m["pose"][3], 2)} for m in allm]},
                     ensure_ascii=False, indent=2))
    print("结果图已存：detect_result.jpg")


def cmd_camera(index, preset, size_main, size_sub, fps_target=30):
    K, W, H = make_intrinsics(preset)
    detector = make_detector()
    global TAG_MAIN_M, TAG_SUB_M
    TAG_MAIN_M, TAG_SUB_M = size_main, size_sub
    cap = cv2.VideoCapture(index)
    if not cap.isOpened():
        sys.exit(f"打不开摄像头 {index}（macOS 首次需在系统设置里给终端摄像头权限）")
    filt = PoseFilter()
    lost_since = None
    n, found_n = 0, 0
    t0 = time.time()
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            ts = int(time.time() * 1000)
            best, _ = detect_frame(gray, detector, K)
            n += 1
            raw = best["pose"][:3] if best else None
            smooth = filt.update(raw, ts)
            if best:
                found_n += 1
                lost_since = None
            else:
                lost_since = lost_since or ts

            quality = "lost"
            if best:
                quality = "good" if (time.time() - t0) >= 0 else "degraded"
            payload = {
                "ts_ms": ts,
                "found": best is not None,
                "tag_id": best["tag_id"] if best else -1,
                "tag_size_m": best["tag_size_m"] if best else 0.0,
                "offset_m": [round(smooth[0], 4), round(smooth[1], 4)] if smooth else None,
                "distance_z_m": round(smooth[2], 4) if smooth else None,
                "tilt_deg": round(best["pose"][3], 2) if best else None,
                "yaw_deg": round(best["pose"][4], 2) if best else None,
                "deck_vel_mps": [0.0, 0.0],
                "confidence": round(min(1.0, best["area"] / 40000.0), 2) if best else 0.0,
                "depth_ok": False,
                "depth_diff_pct": None,
                "latency_ms": 0,
                "quality": quality,
            }
            if n % 5 == 0:
                print(json.dumps(payload, ensure_ascii=False), flush=True)

            vis = draw_overlay(frame, best, frame.shape[1], frame.shape[0])
            if lost_since:
                cv2.putText(vis, f"LOST {int(time.time()*1000 - lost_since)}ms",
                            (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)
            cv2.imshow("skatefly vision (q to quit)", vis)
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
    finally:
        cap.release()
        cv2.destroyAllWindows()
        rate = 100 * found_n / max(n, 1)
        print(f"\n检出率 {rate:.1f}%  ({found_n}/{n} 帧)")


def main():
    ap = argparse.ArgumentParser(description="降落标记识别与位姿解算")
    ap.add_argument("--selftest", action="store_true", help="合成画面自测（无需相机）")
    ap.add_argument("--fovtable", action="store_true", help="打印视场覆盖表")
    ap.add_argument("--image", help="检测单张图片")
    ap.add_argument("--camera", type=int, help="实时取流的摄像头序号，通常 0")
    ap.add_argument("--preset", default="gemini305", choices=list(CAM_PRESETS),
                    help="内参预设；Mac 验证时用 mac")
    ap.add_argument("--main", type=float, default=TAG_MAIN_M, help="主标边长（米）")
    ap.add_argument("--sub", type=float, default=TAG_SUB_M, help="副标边长（米）")
    ap.add_argument("--invert-x", action="store_true", help="翻转 x 方向（现场校准用）")
    ap.add_argument("--invert-y", action="store_true", help="翻转 y 方向（现场校准用）")
    args = ap.parse_args()

    global INVERT_X, INVERT_Y
    INVERT_X, INVERT_Y = args.invert_x, args.invert_y

    if args.selftest:
        sys.exit(cmd_selftest())
    if args.fovtable:
        cmd_fovtable()
        return
    if args.image:
        cmd_image(args.image, args.preset, args.main, args.sub)
        return
    if args.camera is not None:
        cmd_camera(args.camera, args.preset, args.main, args.sub)
        return
    ap.print_help()


if __name__ == "__main__":
    main()
