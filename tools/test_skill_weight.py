# -*- coding: utf-8 -*-
"""训练项（角色）额外权重：弹跳/防守 ×1.5（离线）。

玩家 2026-12-15 换队伍后新增：不同训练项有额外乘数，当前弹跳、防守各 ×1.5。
_score_item 打分 = 队友+器材，按失败率打折后，最后乘 skill_weight[训练项名]。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_skill_weight.py
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Stub:
    def log_info(self, msg):
        pass

    def log_warning(self, msg):
        pass


Stub._score_item = AutoTask._score_item

CFG = {"teammate": 1.0, "level_bonus": {"Lv.1": 0.0, "Lv.2": 0.0, "MAX": 0.0},
       "fail_weight": 1.0, "equipment": 0.5, "equipment_tier": {"金": 1.0, "彩": 1.5, "普": 0.5},
       "skill_weight": {"弹跳": 1.5, "防守": 1.5}}


def score(skill, mates=2, pct=0):
    s = Stub()
    return s._score_item([f"队友{i}" for i in range(mates)], "Lv.1", pct, CFG, skill=skill)


def check(title, got, want):
    ok = abs(got - want) < 1e-6
    print(f"{'PASS' if ok else 'FAIL'} {title}: {got}（期望 {want}）")
    return ok


if __name__ == "__main__":
    ok = True
    # 2 队友基础 2.0；弹跳/防守 ×1.5 → 3.0；投射/意识没配 → 仍 2.0
    ok &= check("弹跳 ×1.5", score("弹跳"), 3.0)
    ok &= check("防守 ×1.5", score("防守"), 3.0)
    ok &= check("投射 不变", score("投射"), 2.0)
    ok &= check("意识 不变", score("意识"), 2.0)
    # 先打折再乘权重：2队友 50%失败 → 2.0×0.5=1.0，弹跳 ×1.5 → 1.5
    ok &= check("弹跳 50%失败 先打折再×1.5", score("弹跳", pct=50), 1.5)
    # 不传 skill（老调用）行为不变
    s = Stub()
    ok &= check("不传skill 向后兼容", s._score_item(["a", "b"], "Lv.1", 0, CFG), 2.0)
    print("\nRESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
