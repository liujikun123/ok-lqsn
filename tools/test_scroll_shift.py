# -*- coding: utf-8 -*-
"""商店货架滚动自测（离线）。

玩家 2026-11-29：「逛商店的时候，我看有滚轮上下翻但是距离很短，就几个像素。
根本没有完全看完那个里面的项目」。

实拍复核：连翻 4 屏，画面只位移 1.6px（相位相关 0.997）—— 滚轮压根没拉动货架，
而旧代码只看「文字指纹变没变」，OCR 抖个标点就算翻了新的一屏，于是把同一批货
读了 4 遍还打「翻了 3 屏」。

这里验三件事：
1. `_shelf_shift` 能量出真实位移（合成图平移 40px → 应报 ~40px）；
2. 画面没动时不能谎报位移（同一张图 → 0）；
3. `_scroll_shelf` 滚轮拉不动时会自动转拖拽，并把拖拽后的位移报出来。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_scroll_shift.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

from src.tasks.AutoTask import AutoTask  # noqa: E402

CASES = []


def case(title):
    def deco(fn):
        CASES.append((title, fn))
        return fn
    return deco


def make_frame(seed=7, shift_px=0):
    """造一张「货架」假帧：随机噪点 + 几条横线，平移 shift_px 像素。"""
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 60, (900, 1600, 3), dtype=np.uint8)
    for y in range(100, 900, 60):
        img[y:y + 8, 160:1060] = 230
    if shift_px:
        img = np.roll(img, shift_px, axis=0)
    return img


class Stub:
    """只带上 `_shelf_shift` / `_scroll_shelf` 用到的那几个方法。"""

    SHELF_BOX = AutoTask.SHELF_BOX

    def __init__(self, frames, wheel_moves=0, drag_moves=None):
        self.frames = list(frames)
        self.wheel_moves = wheel_moves
        self.drag_moves = drag_moves
        self.logs = []
        self.wheel_calls = []
        self.drag_calls = []

    # ---- 框架接口打桩 ----
    def _tuning(self):
        return {"shop": {"wheel_notches": 6, "min_shift": 8}}

    def _frame(self):
        return self.frames.pop(0) if self.frames else None

    def _texts(self, frame):
        return []

    def log_info(self, msg):
        self.logs.append(msg)

    def log_warning(self, msg):
        self.logs.append(msg)

    # ---- 输入打桩 ----
    def _wheel(self, rx, ry, notches):
        self.wheel_calls.append(notches)
        return True

    def _drag_rel(self, *a, **kw):
        self.drag_calls.append(a)
        return True

    # ---- 被测方法 ----
    _shelf_shift = AutoTask._shelf_shift
    _scroll_shelf = AutoTask._scroll_shelf


@case("画面真的滚了 40px → 量出 ~40px")
def _():
    a, b = make_frame(shift_px=0), make_frame(shift_px=40)
    s = Stub([])
    d = s._shelf_shift(a, b)
    assert 30 <= abs(d) <= 50, f"量到 {d:.1f}px，期望 40 上下"


@case("同一张图 → 位移 0（不能谎报）")
def _():
    a = make_frame()
    s = Stub([])
    d = s._shelf_shift(a, a.copy())
    assert abs(d) < 2, f"同一帧报了 {d:.1f}px"


@case("帧尺寸不一致 → 0，不崩")
def _():
    s = Stub([])
    assert s._shelf_shift(np.zeros((900, 1600, 3), np.uint8), None) == 0.0
    assert s._shelf_shift(None, None) == 0.0


@case("滚轮拉得动 → 不拖拽")
def _():
    a, b = make_frame(), make_frame(shift_px=180)
    s = Stub([b])
    shift, f = s._scroll_shelf(a, 1)
    assert s.drag_calls == [], "滚轮已经拉动，不该再拖拽"
    assert abs(shift) >= 8, shift
    assert f is b


@case("滚轮只挪 1.6px（本周实况）→ 自动转拖拽，位移按拖拽后算")
def _():
    a = make_frame()
    stalled = make_frame(shift_px=2)      # 滚轮后的帧：几乎没动
    moved = make_frame(shift_px=260)      # 拖拽后的帧：真滚了
    s = Stub([stalled, moved])
    shift, f = s._scroll_shelf(a, 1)
    assert len(s.drag_calls) == 1, f"应该拖一次，实际 {s.drag_calls}"
    assert abs(shift) >= 8, f"位移应报拖拽后的值，实际 {shift:.1f}"
    assert any("拖拽" in m for m in s.logs), s.logs
    assert f is moved


@case("滚轮和拖拽都拉不动 → 位移≈0（调用方据此判「到底了」）")
def _():
    a = make_frame()
    s = Stub([make_frame(shift_px=1), make_frame(shift_px=1)])
    shift, _f = s._scroll_shelf(a, 1)
    assert abs(shift) < 8, f"没动却报了 {shift:.1f}px"


def main():
    passed = failed = 0
    for title, fn in CASES:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"[CASE] {title}\n    ❌ {exc}")
        except Exception as exc:                       # noqa: BLE001
            failed += 1
            print(f"[CASE] {title}\n    💥 {type(exc).__name__}: {exc}")
        else:
            passed += 1
            print(f"[CASE] {title}\n    ✅")
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
