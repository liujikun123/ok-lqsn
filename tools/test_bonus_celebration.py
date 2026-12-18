# -*- coding: utf-8 -*-
"""「初始加成庆祝过场」误判成选择队友 → 误暂停 的回归自测（离线）。

2026-12-18 根因：球星卡/器材「初始加成!!」「战胜XX学园」这类庆祝过场，
右侧竖排一堆带 A/S 等级牌的卡 + 半透明立绘，被 12.2 视觉兜底
`_right_card_count>=2` 认成「选择队友」；找不到黄色「下一步」→
confirm_gray 累计 3 次 → 误弹「配队没满，已暂停」。每轮新周目开头出现，
所以连续两天都卡在第 3 轮。

修复：判 12.2 前先用 `_is_bonus_celebration()` 拦这类过场（顶部橙黄描边
大横幅），归到「点击继续」类，点一下就过。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_bonus_celebration.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402

try:
    import cv2
except ImportError:
    cv2 = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.path.join(ROOT, "screenshots", "auto")

# 误判截图（真实存档）→ 期望判为「点击继续」，不再进选人分支
BAD = [("164603_confirm_gray_pick_1335.png", "球星卡初始加成过场")]
# 真选人页存档 → 期望仍是「选择队友」
GOOD = [("164541_slots_pick.png", "真选人页"),
        ("162133_slots_pick.png", "真选人页2"),
        ("182431_slots_pick.png", "真选人页3")]


def main():
    t = AutoTask.__new__(AutoTask)
    ok = True

    if cv2 is None:
        print("cv2 不可用，跳过图像测试")
        return 1

    for fn, desc in BAD:
        p = os.path.join(SHOTS, fn)
        if not os.path.exists(p):
            print(f"[SKIP] 缺图 {fn}")
            continue
        frame = cv2.imread(p)
        hit = t._is_bonus_celebration(frame)
        page = t._classify_ocr([], frame=frame)
        good = hit and page == "点击继续"
        ok &= good
        print(f"[{'PASS' if good else 'FAIL'}] {desc}: 过场检测={hit} 判页={page}")

    for fn, desc in GOOD:
        p = os.path.join(SHOTS, fn)
        if not os.path.exists(p):
            print(f"[SKIP] 缺图 {fn}")
            continue
        frame = cv2.imread(p)
        hit = t._is_bonus_celebration(frame)
        items = [{"t": "额外队友", "cx": 900, "cy": 60},
                 {"t": "筛选", "cx": 1400, "cy": 60},
                 {"t": "下一步", "cx": 1300, "cy": 790}]
        page = t._classify_ocr(items, frame=frame)
        good = (not hit) and page == "选择队友"
        ok &= good
        print(f"[{'PASS' if good else 'FAIL'}] {desc}: 过场检测={hit} 判页={page}")

    print("== 全部通过 ==" if ok else "== 有失败项 ==")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
