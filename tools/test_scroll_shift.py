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

    def click_relative(self, *a, **kw):
        self.logs.append(f"click_relative {a}")

    def _yellow_rect_center(self, frame, roi=None):
        """桩里没有黄按钮 —— 详情与否只靠 _texts 里的「购买」。"""
        return None

    # ---- 被测方法 ----
    _shelf_shift = AutoTask._shelf_shift
    _scroll_shelf = AutoTask._scroll_shelf
    _shop_detail_open = AutoTask._shop_detail_open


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


class ScanStub(Stub):
    """给 `_shop_scan` 打桩：滚动结果按脚本给，不看真图。"""

    def __init__(self, shifts):
        super().__init__([])
        self.shifts = list(shifts)

    def _tuning(self):
        return {"shop": {"scroll_scan": True, "scan_pages": 3, "min_shift": 8}}

    def _scroll_shelf(self, frame, direction=1, min_shift=8.0, allow_drag=True):
        self.wheel_calls.append(direction)      # 借这个计数器记「滚了几次」
        if not self.shifts:
            return 0.0, None
        if not allow_drag:
            # 滚回顶部只走滚轮：桩里直接把「没动」当到顶
            self.shifts.pop(0)
            return 0.0, make_frame()
        return self.shifts.pop(0)

    def _frame(self):
        return make_frame()

    def _shot(self, *a, **kw):
        pass

    def _shop_offers(self, items, frame):
        return []

    def _shop_zero_names(self, items):
        return []

    _shop_scan = AutoTask._shop_scan


@case("_shop_scan：一帧都滚不动（返回 None）也不能崩")
def _():
    s = ScanStub([])
    assert s._shop_scan([], make_frame()) == []


@case("_shop_scan：向上滚回顶部后再逐屏下滚，全程 ndarray 不参与真假判断")
def _():
    # 向上：30px（真动了）→ 5px（到顶了）；向下：200px → 0px（到底了）
    s = ScanStub([(30, make_frame()), (5, make_frame()),
                  (200, make_frame(shift_px=200)), (0, make_frame())])
    out = s._shop_scan([], make_frame())
    assert out == [], out
    assert any(d == 1 for d in s.wheel_calls), "应该尝试过往下滚"


class DetailStub(Stub):
    """拖拽会弹出商品详情：_texts 里带「购买」。"""

    def __init__(self, frames, detail_frames=()):
        super().__init__(frames)
        self.detail_frames = set(id(f) for f in detail_frames)

    def _texts(self, frame):
        if frame is not None and id(frame) in self.detail_frames:
            return [{"t": "购买"}]
        return []


@case("拖拽弹出详情：关掉 X 后再量，位移够就不重拖（修实跑连弹 9 次）")
def _():
    a = make_frame()
    stalled = make_frame(shift_px=2)       # 滚轮后：没动
    covered = make_frame(shift_px=200)     # 拖拽后：货架确实滚了，但被详情面板盖住
    after = make_frame(shift_px=200)       # 关掉面板后：同一位置
    s = DetailStub([stalled, covered, after], detail_frames=[covered])
    shift, f = s._scroll_shelf(a, 1)
    assert len(s.drag_calls) == 1, f"关了面板就该收工，实际拖了 {len(s.drag_calls)} 次"
    assert abs(shift) >= 8, f"应报关面板后的真实位移，实际 {shift:.1f}"
    assert any("关掉再量" in m for m in s.logs), s.logs
    assert f is after


@case("拖拽两次都只弹详情 → 关掉拖拽，本次进店只用滚轮")
def _():
    a = make_frame()
    d1, d2 = make_frame(), make_frame()
    s = DetailStub([d1, make_frame(), d2, make_frame()], detail_frames=[d1, d2])
    shift, _f = s._scroll_shelf(a, 1)
    assert shift == 0, shift
    assert getattr(s, "shop_drag_off", False) is True, "两次失败后应关掉拖拽"
    # 再滚一次：不该再拖
    before = len(s.drag_calls)
    s._scroll_shelf(a, 1)
    assert len(s.drag_calls) == before, "已关掉拖拽还在拖"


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
