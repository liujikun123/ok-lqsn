# -*- coding: utf-8 -*-
"""比赛 MVP 页「庆祝方式二选一」的自测（离线）。

2026-12-02 11:16 实跑：第 3 周第 2 天打完比赛，MVP 页抽到
「精美的小蛋糕 精力+10 / 夸张的横幅 获得运控上限」，脚本没有主按钮就点屏幕中间，
连点 15 步画面不动，整轮停机。截图 screenshots/auto/111631_stuck_273.png。

选档必须走 event.priority（笔记 > 技能 > 精力 > 属性 > 零用钱），
只有精力满了才跳过精力档 —— 不再另写一套「属性 > 精力」。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_do_mvp.py
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, x1, y1, x2, y2):
        self.x1, self.y1, self.x2, self.y2 = x1, y1, x2, y2
        self.width = x2 - x1
        self.height = y2 - y1


class Stub:
    _do_mvp = AutoTask._do_mvp
    _event_cfg = AutoTask._event_cfg
    _keywords = AutoTask._keywords
    _gap = AutoTask._gap

    def __init__(self, stamina=60, stamina_max=130):
        self.clicked = []
        self.fallback = 0
        self.stamina = stamina
        self.stamina_max = stamina_max

    def _tuning(self):
        return {"event": {"priority": ["笔记", "技能", "精力", "属性", "零用钱"],
                          "keywords": {
                              "笔记": ["笔记"],
                              "技能": ["技能", "专属", "绝技"],
                              "精力": ["精力"],
                              "属性": ["属性", "体能", "运控", "意识", "弹跳", "防守", "投射"],
                              "零用钱": ["零用钱", "金钱", "金币", "资金", "现金"],
                          }}}

    def _click_item(self, it, tag):
        self.clicked.append((it["t"], tag))
        return True

    def _do_next(self, page):
        def f(items, frame):
            self.fallback += 1
            return True
        return f


FRAME = np.zeros((1080, 1920, 3), dtype=np.uint8)


def T(t, cx, cy, w=340):
    return {"t": t, "cx": cx, "cy": cy,
            "b": Box(cx - w // 2, cy - 50, cx + w // 2, cy + 50)}


def case(name, items, want, want_fallback=False, stamina=60):
    stub = Stub(stamina=stamina)
    stub._do_mvp(items, FRAME)
    if want_fallback:
        ok = stub.fallback == 1 and not stub.clicked
        got = "走兜底" if stub.fallback else "（没兜底）"
    else:
        got = stub.clicked[0][0] if stub.clicked else "（没点）"
        ok = bool(stub.clicked) and got == want
    print(f"{'✅' if ok else '❌'} {name}: {got}" + ("" if ok else f"  期望「{want}」"))
    return ok


OPTIONS = [
    T("精力 130/130", 700, 60, 420),
    T("精美的小蛋糕", 660, 950, 300),
    T("精力+10", 660, 1010, 200),
    T("夸张的横幅", 1240, 950, 300),
    T("获得运控上限", 1240, 1010, 260),
]


def main():
    ok = True
    ok &= case("精力没满 → 按优先级先拿精力", OPTIONS, "精美的小蛋糕 精力+10", stamina=60)
    ok &= case("精力已满 → 跳过精力档，拿属性上限", OPTIONS, "夸张的横幅 获得运控上限",
               stamina=130)
    ok &= case("普通 MVP 页（没有选项）→ 走原兜底", [
        T("MVP", 960, 300),
        T("继续", 960, 980),
    ], "", want_fallback=True)
    ok &= case("只有顶栏精力读数 → 不算选项", [
        T("精力 130/130", 700, 60, 420),
    ], "", want_fallback=True)

    print("\n全部通过" if ok else "\n有用例失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
