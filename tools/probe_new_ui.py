"""新版「极寒营地」方案的只读识别诊断：抓当前帧 → OCR → 检查判页/星期/角标/数值。

不点击任何按钮，只打印识别结果，便于逐步验证新背景下的识别是否可靠。
    ../ok-bsg/.venv/Scripts/python.exe tools/probe_new_ui.py [截图路径 ...]
"""
import os
import re
import sys

import cv2
import numpy as np
from PIL import ImageGrab

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.tasks.AutoTask import AutoTask  # noqa: E402
from onnxocr.onnx_paddleocr import ONNXPaddleOcr  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECT = (319, 131, 1919, 1031)

# 底部 6 个属性槽位（相对坐标）：name, 增量区 x0, x1, 行 cy
BOTTOM_ROWS = [
    ("投射", 0.255, 0.350, 0.795), ("体能", 0.555, 0.650, 0.795),
    ("弹跳", 0.255, 0.350, 0.868), ("防守", 0.555, 0.650, 0.868),
    ("运控", 0.255, 0.350, 0.939), ("意识", 0.555, 0.650, 0.939),
]
THERMO_ROI = (0.15, 0.25, 0.30, 0.65)


def grab(path=None):
    if path:
        return cv2.imread(path)
    img = ImageGrab.grab(bbox=RECT, all_screens=True)
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def to_items(res):
    items = []
    for line in (res[0] if res and isinstance(res[0], list) else res):
        try:
            box, (text, score) = line[0], line[1]
        except Exception:
            continue
        text = (text or "").strip()
        if not text:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        items.append({"t": text, "cx": sum(xs) / 4, "cy": sum(ys) / 4,
                      "x": min(xs), "y": min(ys),
                      "b": type("B", (), {"y": min(ys), "x": min(xs),
                                          "height": max(ys) - min(ys)})()})
    return items


def person_badges(frame, rows):
    """右侧训练项右上角的小人头圆标（紫=营舍 / 橙=餐车 / 绿=球场）。"""
    h, w = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    H, S, V = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    color = (((H >= 115) & (H <= 145) & (S >= 90) & (V >= 150))
             | ((H >= 8) & (H <= 25) & (S >= 170) & (V >= 180))
             | ((H >= 60) & (H <= 95) & (S >= 120) & (V >= 130)))
    white = (S <= 60) & (V >= 195)
    out = {}
    for r in rows:
        x0, x1 = int(0.925 * w), int(0.965 * w)
        y0 = max(int(r["cy"] - 0.075 * h), 0)
        y1 = max(int(r["cy"] - 0.025 * h), 0)
        if y1 <= y0:
            continue
        n_color = int(color[y0:y1, x0:x1].sum())
        n_white = int(white[y0:y1, x0:x1].sum())
        out[r["t"]] = (n_color, n_white, n_color >= 60 and n_white >= 20)
    return out


def _ocr_patch(ocr, frame, box, scale=3):
    x0, y0, x1, y1 = [int(v) for v in box]
    pad = 4
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = max(x0 - pad, 0), max(y0 - pad, 0), min(x1 + pad, w), min(y1 + pad, h)
    patch = frame[y0:y1, x0:x1]
    if patch.size == 0:
        return ""
    patch = cv2.resize(patch, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    patch = cv2.copyMakeBorder(patch, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    res = ocr.ocr(patch) or []
    return " ".join(line[1][0] for line in (res[0] if res and isinstance(res[0], list) else res))


def _contour_boxes(mask, min_gap=10):
    """把漏闭合成多个字符的连通域按横向间隙合并成数字块。"""
    m = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 3), np.uint8))
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for c in cnts:
        bx, by, bw, bh = cv2.boundingRect(c)
        if bw < 8 or bh < 12 or bw > 130 or bh > 70:
            continue
        boxes.append([bx, by, bx + bw, by + bh])
    boxes.sort(key=lambda b: b[0])
    merged = []
    for b in boxes:
        if merged and b[0] - merged[-1][2] <= min_gap and abs(b[1] - merged[-1][1]) < 16:
            merged[-1][2] = max(merged[-1][2], b[2])
            merged[-1][1] = min(merged[-1][1], b[1])
            merged[-1][3] = max(merged[-1][3], b[3])
        else:
            merged.append(b[:])
    return merged


def signed_blocks(ocr, frame, roi, kind):
    """ROI 内找带符号数字块。plus=橙红 +N，minus=蓝底六边形 -N。"""
    x0f, y0f, x1f, y1f = roi
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = int(x0f * w), int(y0f * h), int(x1f * w), int(y1f * h)
    crop = frame[y0:y1, x0:x1]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    H, S, V = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    if kind == "plus":
        m = (((H >= 165) | (H <= 18)) & (S >= 140) & (V >= 170)).astype(np.uint8) * 255
    else:
        m = ((H >= 92) & (H <= 125) & (S >= 120) & (V >= 150)).astype(np.uint8) * 255
    out = []
    for b in _contour_boxes(m, min_gap=10 if kind == "plus" else 18):
        bx, by, bx2, by2 = b
        box = (x0 + bx, y0 + by, x0 + bx2, y0 + by2)
        txt = _ocr_patch(ocr, frame, box)
        nums = re.findall(r"\d+", txt)
        if not nums:
            continue
        val = int(nums[-1])
        if val > 200:
            continue
        out.append((val if kind == "plus" else -val, txt.strip(), tuple(int(v) for v in box)))
    return out


def main():
    paths = sys.argv[1:] or [None]
    ocr = ONNXPaddleOcr(use_angle_cls=False, use_openvino=True)
    t = AutoTask.__new__(AutoTask)
    for path in paths:
        frame = grab(path)
        if frame is None:
            print("读不到画面", path)
            continue
        h, w = frame.shape[:2]
        res = ocr.ocr(frame) or []
        items = to_items(res)
        rows = t._skill_rows(items, w)
        print(f"=== {path or '当前画面'} {w}x{h} 判页={t._classify_ocr(items, frame)} "
              f"星期={t._read_week(items)}")
        print("  圆标:", {k: v[2] for k, v in person_badges(frame, rows).items()})
        total = 0
        for name, x0, x1, cy in BOTTOM_ROWS:
            roi = (x0, cy - 0.032, x1, cy + 0.032)
            pl = signed_blocks(ocr, frame, roi, "plus")
            mn = signed_blocks(ocr, frame, roi, "minus")
            s = sum(v for v, _, _ in pl) + sum(v for v, _, _ in mn)
            total += s
            if pl or mn:
                print(f"  底部 {name}: {pl} {mn} → {s}")
        tp = signed_blocks(ocr, frame, THERMO_ROI, "plus")
        ts = sum(v for v, _, _ in tp)
        print(f"  温度计: {tp} → {ts} (×3={ts * 3})")
        print(f"  合计 = 底部 {total} + 温度计 {ts}×3 = {total + ts * 3}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
