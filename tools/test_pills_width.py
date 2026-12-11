# -*- coding: utf-8 -*-
"""「跳过」无效的竖排三选一：短文字选项不能被宽度比判废（离线）。

真实卡点 2026-12-05 07:56（截图 screenshots/auto/075645_stuck_147.png）：
「一整套测绘工具(305px) / 带保暖功能的特攻服(400px) / 金钱(100px)」
比值 4.0 被旧的 3.0 阈值挡掉 → 脚本一直点右上角「跳过」（无效）→ 15 步停机。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_pills_width.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, cx, cy, width):
        self.width = width
        self.x1, self.x2 = cx - width / 2, cx + width / 2
        self.y1, self.y2 = cy - 25, cy + 25


class Stub:
    _pills = AutoTask._pills


def T(t, cx, cy, width):
    return {"t": t, "cx": cx, "cy": cy, "b": Box(cx, cy, width)}


def check(name, items, want_n):
    stub = Stub()
    import numpy as np
    frame = np.zeros((900, 1600, 3), dtype=np.uint8)
    got = stub._pills(items, frame)
    ok = len(got) == want_n
    print(f"{'PASS' if ok else 'FAIL'} {name}: 识别 {len(got)} 项，期望 {want_n}")
    if not ok:
        print("  got:", [x["t"] for x in got])
    return ok


ok = True
# 真实 OCR：三个选项宽度 305 / 400 / 100，比值 4.0
ok &= check("短文字选项（金钱 100px）不被判废", [
    T("跳过", 1469, 120, 72),
    T("一整套测绘工具", 800, 301, 305),
    T("带保暖功能的特攻服", 798, 418, 400),
    T("金钱", 799, 534, 100),
], 3)
# 纯英文水印仍要被挡在外面（放宽宽度比不能误收）
ok &= check("英文水印不误收", [
    T("跳过", 1469, 120, 72),
    T("See you", 800, 301, 305),
    T("money", 798, 418, 400),
], 0)
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
