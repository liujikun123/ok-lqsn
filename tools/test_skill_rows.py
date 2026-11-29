# -*- coding: utf-8 -*-
"""训练项行识别自测（离线）。

玩家 2026-11-29：「第四周根本没去看训练选项，直接点了默认的第一个」。

两个真因，这里各验一遍：
1. 第 4 周胶囊是橙色的，和角标撞色 → 角标漏检（见 test_badge_week4.py）；
2. 「防守」被 OCR 切成「防」+「守」，整词匹配失败 → 六项只认到五项，
   防守整项不参与评比（本文件）。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_skill_rows.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402

inst = object.__new__(AutoTask)
W = 1600

CASES = []


def case(title):
    def deco(fn):
        CASES.append((title, fn))
        return fn
    return deco


class Box:
    def __init__(self, x, y, width, height):
        self.x, self.y, self.width, self.height = x, y, width, height


def it(t, x, y, box_w=70, box_h=40):
    return {"t": t, "cx": x, "cy": y, "b": Box(x - box_w / 2, y - box_h / 2, box_w, box_h)}


@case("六项整齐 → 读出 6 行，顺序按 y")
def _():
    items = [it(n, 1380, y) for n, y in
             zip(AutoTask.SKILLS, (202, 311, 423, 533, 639, 752))]
    rows = inst._skill_rows(items, W)
    assert [r["t"] for r in rows] == AutoTask.SKILLS, [r["t"] for r in rows]


@case("「防」+「守」被切开 → 拼回「防守」，且不重复")
def _():
    items = [it("投射", 1280, 202), it("弹跳", 1381, 311),
             it("防", 1361, 422, 32, 40), it("守", 1396, 423, 32, 40),
             it("体能", 1368, 533), it("运控", 1347, 639), it("意识", 1312, 752)]
    rows = inst._skill_rows(items, W)
    names = [r["t"] for r in rows]
    assert names == ["投射", "弹跳", "防守", "体能", "运控", "意识"], names
    assert len(names) == 6, names


@case("两段不同行 → 不拼")
def _():
    items = [it("防", 1361, 300, 32, 40), it("守", 1396, 520, 32, 40)]
    rows = inst._skill_rows(items, W)
    assert rows == [], [r["t"] for r in rows]


@case("「投射」+「MAX」→ 不拼（不是训练项名）")
def _():
    items = [it("投射", 1280, 202), it("MAX", 1382, 201, 60, 24)]
    rows = inst._skill_rows(items, W)
    assert [r["t"] for r in rows] == ["投射"], [r["t"] for r in rows]


@case("左边球场上的字不算（x < 0.70w）")
def _():
    items = [it("防守", 400, 423), it("体能", 1368, 533)]
    rows = inst._skill_rows(items, W)
    assert [r["t"] for r in rows] == ["体能"], [r["t"] for r in rows]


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
