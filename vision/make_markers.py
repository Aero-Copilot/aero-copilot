#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成可直接送打印店的降落标记文件（A4 / 300dpi / 1:1 实际尺寸）

产出：
  marker_main_20cm.png   主标 ID=0：码面 15cm，四周白边 2.5cm，整张 20cm 见方
  marker_sub_6cm.png     副标 ID=1：码面 5cm，四周白边 0.5cm，整张 6cm 见方
  marker_check_sheet.png A4 对位校验页：两个标记 + 一把 10cm 标尺，用来验打印是否 1:1

用法：
  python3 vision/make_markers.py
  python3 vision/make_markers.py --outdir ~/Desktop/markers

打印要求（写进给打印店的备注）：
  1. 100% 比例，不要「适应页面」——缩放 2% 就等于落点偏差 3mm
  2. 哑光相纸 + 哑光覆膜，不要光面
  3. 不要裁切白边；白边是静区，裁掉就检不出

打印完必须做的一步：拿尺子量 marker_check_sheet.png 上的 10cm 标尺，
量出来必须是 100mm ± 1mm，否则整批重打。
"""

import argparse
import os

import numpy as np

try:
    import cv2
except ImportError:
    raise SystemExit("缺少 opencv，请先执行：pip install opencv-contrib-python numpy")

DPI = 300
A4_W, A4_H = int(21.0 / 2.54 * DPI), int(29.7 / 2.54 * DPI)   # 2480 × 3508
TAG_FAMILY = cv2.aruco.DICT_APRILTAG_16h5

# 码面尺寸与整张尺寸（米）——整张 = 码面 + 2×白边
SPECS = {
    "main": dict(tag_id=0, code_m=0.15, sheet_m=0.20, name="marker_main_20cm.png",
                 note="主标 ID0  码面15cm  整张20cm  —— 贴甲板中心，白边不可裁"),
    "sub":  dict(tag_id=1, code_m=0.05, sheet_m=0.06, name="marker_sub_6cm.png",
                 note="副标 ID1  码面5cm  整张6cm  —— 贴主标正中，白边不可裁"),
}


def m2px(m):
    return int(round(m / 2.54 * DPI))


def make_tag_png(tag_id, code_m, sheet_m):
    """返回白底方图，码面精确为 code_m，四周白边 (sheet-code)/2"""
    code_px = m2px(code_m)
    sheet_px = m2px(sheet_m)
    d = cv2.aruco.getPredefinedDictionary(TAG_FAMILY)
    tag = cv2.aruco.generateImageMarker(d, tag_id, code_px)
    canvas = np.full((sheet_px, sheet_px), 255, dtype=np.uint8)
    off = (sheet_px - code_px) // 2
    canvas[off:off + code_px, off:off + code_px] = tag
    return canvas, sheet_px


def paste_center(page, img, cy):
    h, w = img.shape[:2]
    y0 = int(cy - h / 2)
    x0 = int((page.shape[1] - w) / 2)
    page[y0:y0 + h, x0:x0 + w] = img
    return y0, x0


def text(page, s, y, scale=0.9, thick=1, color=60, center=True):
    font = cv2.FONT_HERSHEY_SIMPLEX
    (tw, th), _ = cv2.getTextSize(s, font, scale, thick)
    x = int((page.shape[1] - tw) / 2) if center else 60
    cv2.putText(page, s, (x, y), font, scale, color, thick, cv2.LINE_AA)


def build_single(spec):
    tag, px = make_tag_png(spec["tag_id"], spec["code_m"], spec["sheet_m"])
    page = np.full((A4_H, A4_W), 255, dtype=np.uint8)
    paste_center(page, tag, A4_H // 2)
    text(page, spec["note"], int(A4_H / 2 - px / 2) - 60, 0.75, 1, 90)
    text(page, f"1:1 实际尺寸  码面 {spec['code_m']*100:.0f}cm  整张 {spec['sheet_m']*100:.0f}cm",
         int(A4_H / 2 + px / 2) + 100, 0.7, 1, 110)
    text(page, "100% 打印 · 不要缩放 · 哑光相纸 · 不要裁白边", int(A4_H / 2 + px / 2) + 160, 0.7, 1, 110)
    return page


def build_check_sheet():
    """对位校验页：10cm 标尺 + 两个标记的轮廓，用来验打印比例"""
    page = np.full((A4_H, A4_W), 255, dtype=np.uint8)
    # 10cm 标尺
    x0, y0, bar = 200, 260, m2px(0.10)
    cv2.line(page, (x0, y0), (x0 + bar, y0), 0, 3)
    for i in range(11):
        x = x0 + m2px(i * 0.01)
        cv2.line(page, (x, y0 - 12), (x, y0 + 12), 0, 2)
    text(page, "10cm 标尺：量出必须是 100mm ± 1mm", y0 - 40, 0.8, 1, 40, center=False)

    # 两个标记的真实尺寸轮廓（用码面图直接贴，顺便验证检出）
    y = 1000
    for key in ("main", "sub"):
        s = SPECS[key]
        tag, px = make_tag_png(s["tag_id"], s["code_m"], s["sheet_m"])
        paste_center(page, tag, y)
        text(page, f"{key.upper()}  {s['sheet_m']*100:.0f}cm", y + int(px / 2) + 60, 0.7, 1, 60)
        y += px + 300
    return page


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default="vision/out")
    args = ap.parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    for key, spec in SPECS.items():
        page = build_single(spec)
        path = os.path.join(args.outdir, spec["name"])
        cv2.imwrite(path, page)
        print(f"{path}  {page.shape[1]}×{page.shape[0]}px @300dpi  "
              f"码面 {spec['code_m']*100:.0f}cm / 整张 {spec['sheet_m']*100:.0f}cm")

    check = build_check_sheet()
    cpath = os.path.join(args.outdir, "marker_check_sheet.png")
    cv2.imwrite(cpath, check)
    print(f"{cpath}  对位校验页（打印后先量标尺）")


if __name__ == "__main__":
    main()
