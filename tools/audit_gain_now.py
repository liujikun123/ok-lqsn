"""中途抽查：抓当前画面 → 判训练项页 → 输出增量识别结果 + 保存放大裁剪供人工核对。

只读截图，不点击、不影响正在跑的工作台。
"""
import os
import sys
import cv2
import numpy as np
from PIL import ImageGrab

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.tasks.AutoTask import AutoTask  # noqa: E402
from onnxocr.onnx_paddleocr import ONNXPaddleOcr  # noqa: E402


class B:
    def __init__(self, y, x=0, height=30, width=60):
        self.y, self.x, self.height, self.width = y, x, height, width


def items_of(ocr, im):
    res = ocr.ocr(im) or []
    out = []
    for l in (res[0] if res and isinstance(res[0], list) else res):
        xs = [p[0] for p in l[0]]
        ys = [p[1] for p in l[0]]
        out.append({"t": l[1][0], "cx": sum(xs) / 4, "cy": sum(ys) / 4,
                    "x": min(xs), "y": min(ys),
                    "b": B(min(ys), min(xs), max(ys) - min(ys), max(xs) - min(xs))})
    return out


def main():
    rect = (319, 131, 1919, 1031)
    img = ImageGrab.grab(bbox=rect, all_screens=True)
    frame = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    ocr = ONNXPaddleOcr(use_angle_cls=False, use_openvino=True)
    items = items_of(ocr, frame)
    t = AutoTask.__new__(AutoTask)
    t._gain_ocr_inst = ocr
    page = t._classify_ocr(items, frame)
    print("页面:", page, "星期:", t._read_week(items))
    if page != "训练项页":
        print("非训练项页，当前文字:", " | ".join(i["t"] for i in items)[:200])
        return
    h, w = frame.shape[:2]
    rows = t._skill_rows(items, w)
    badges = [r["t"] for r, _ in t._person_badge_targets(frame, rows)]
    pct = t._read_pct(items)
    if pct is None:
        pct = t._read_pct_visual(frame, items)
    gain, thermo, parts, tdet = t._read_gain_details(frame)
    print("圆标候选:", badges)
    print("失败率:", pct, "底部增量:", gain, "温度计增量:", thermo, "明细:", parts)
    print("营地增量:", (tdet or {}).get("by_bld"), "建筑等级:", (tdet or {}).get("levels"))
    os.makedirs("logs/gain_audit", exist_ok=True)
    tag = cv2.__version__[:0] + "%04d" % (int(__import__("time").time()) % 100000)
    cv2.imwrite(f"logs/gain_audit/{tag}_bottom.png",
                cv2.resize(frame[int(0.74 * h):int(0.98 * h), int(0.04 * w):int(0.70 * w)],
                           None, fx=2, fy=2))
    cv2.imwrite(f"logs/gain_audit/{tag}_thermo.png",
                cv2.resize(frame[int(0.24 * h):int(0.68 * h), 0:int(0.30 * w)],
                           None, fx=3, fy=3))
    cv2.imwrite(f"logs/gain_audit/{tag}_pct.png",
                cv2.resize(frame[int(0.10 * h):int(0.20 * h), int(0.68 * w):int(0.84 * w)],
                           None, fx=4, fy=4))
    print("裁剪已存 logs/gain_audit/", tag)


if __name__ == "__main__":
    main()
