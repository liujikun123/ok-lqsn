# -*- coding: utf-8 -*-
"""比赛后三选一技能：金色卡面优先（离线）。

玩家 2026-12-12：「每次比赛之后三选一技能，改优先级，先选金色技能」。

现状：_do_action_card 纯按 behavior_card.prefer 关键词选（无惧重围/看破擅长/...），
不看卡面颜色。金色卡（卡面上半部橙黄渐变，普通卡蓝白）应当优先。

本测试验证：
  1) 真实截图上 _card_gold_ratio 能分开金色卡(≈0.86)与普通卡(≈0.02)；
  2) 选卡时金色卡优先于 prefer 关键词命中的普通卡。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_gold_card.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cv2  # noqa: E402
from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, cx, cy, width):
        self.width = width
        self.x1, self.x2 = cx - width / 2, cx + width / 2
        self.y1, self.y2 = cy - 25, cy + 25


def T(t, cx, cy):
    return {"t": t, "cx": cx, "cy": cy, "b": Box(cx, cy, 120)}


def check_ratio():
    print("--- 真实截图金色占比 ---")
    cases = [
        ("logs/survey_cardtry.png", 0.19, True),
        ("logs/survey_cardtry.png", 0.50, True),
        ("logs/survey_cardtry.png", 0.81, True),
        ("logs/survey_cardsel.png", 0.19, False),
        ("logs/survey_cardsel.png", 0.50, False),
        ("logs/survey_cardsel.png", 0.81, False),
    ]
    ok = True
    for fn, cxr, want_gold in cases:
        im = cv2.imread(os.path.join(ROOT, fn))
        ratio = AutoTask._card_gold_ratio(None, im, im.shape[1] * cxr)
        got_gold = ratio >= 0.5
        good = got_gold == want_gold
        ok &= good
        print(f"{'PASS' if good else 'FAIL'} {os.path.basename(fn)} cx={cxr}: "
              f"金色占比={ratio:.3f} → {'金' if got_gold else '普通'}（期望{'金' if want_gold else '普通'}）")
    return ok


class Stub:
    _do_action_card = AutoTask._do_action_card

    def __init__(self, ratios, avoid=None):
        self.ratios = ratios   # cx -> gold ratio
        self.picked_x = None
        self.card_pick_pending = False
        self.avoid = avoid if avoid is not None else ["威力"]

    def _tuning(self):
        return {"behavior_card": {"prefer": ["无惧重围", "看破擅长", "看破", "得分手"],
                                  "gold_threshold": 0.5, "avoid_keywords": self.avoid}}

    def _card_gold_ratio(self, frame, cx):
        # cx 可能是 float，取最近整数键
        return self.ratios.get(round(cx), 0.0)

    def _find(self, items, words, exact=False):
        return None  # 无「确定/下一步」，强制走选卡分支

    def log_info(self, *a, **k):
        pass

    def log_warning(self, *a, **k):
        pass

    def click(self, x, y):
        self.picked_x = x

    def sleep(self, s):
        pass


def check_pick():
    print("--- 选卡：金色优先于 prefer 关键词 ---")
    import numpy as np
    frame = np.zeros((1119, 1936, 3), dtype=np.uint8)  # h,w
    # 三张卡：cx=300 金卡「角色」(不匹配 prefer)；cx=968 普通卡「无惧重围」(prefer 第一名)；
    #        cx=1600 普通卡「防守强化」
    items = [T("角色", 300, 496), T("无惧重围", 968, 496), T("防守强化", 1600, 496)]
    stub = Stub({300: 0.87, 968: 0.03, 1600: 0.02})
    stub._do_action_card(items, frame)
    good = stub.picked_x == 300
    print(f"{'PASS' if good else 'FAIL'} 选中 x={stub.picked_x}（期望 300=金色「角色」，而非 prefer 第一的普通「无惧重围」）")

    # 全普通：仍按 prefer 选「无惧重围」
    stub2 = Stub({300: 0.02, 968: 0.03, 1600: 0.01})
    stub2._do_action_card(items, frame)
    good2 = stub2.picked_x == 968
    print(f"{'PASS' if good2 else 'FAIL'} 全普通时按 prefer 选中 x={stub2.picked_x}（期望 968=「无惧重围」）")
    return good and good2


def check_avoid_power():
    print("--- 金色卡之间：优先不要威力提升 ---")
    import numpy as np
    frame = np.zeros((1119, 1936, 3), dtype=np.uint8)
    # 三张全金：cx=300「进攻技卡威力提升」/ cx=968「看破擅长」(prefer命中) / cx=1600「角色」
    # 期望：排除威力后，命中 prefer 的「看破擅长」胜出（x=968）。
    items = [T("进攻技卡威力提升", 300, 496), T("看破擅长", 968, 496), T("角色", 1600, 496)]
    stub = Stub({300: 0.82, 968: 0.81, 1600: 0.80})
    stub._do_action_card(items, frame)
    good = stub.picked_x == 968
    print(f"{'PASS' if good else 'FAIL'} 全金时排除威力，选中 x={stub.picked_x}（期望 968=「看破擅长」非威力）")

    # 全金且全都威力：不该把池子踢空，按 prefer/首个选。
    items2 = [T("进攻技卡威力提升", 300, 496), T("防守速卡威力提升", 968, 496)]
    stub2 = Stub({300: 0.82, 968: 0.81})
    stub2._do_action_card(items2, frame)
    good2 = stub2.picked_x in (300, 968)
    print(f"{'PASS' if good2 else 'FAIL'} 全金全威力时仍能选中 x={stub2.picked_x}（不空池）")
    return good and good2


def check_plus_tolerance():
    print("--- 偏好写「掌落无声+」、卡面是「掌落无声」（无加号）也要命中 ---")
    import numpy as np
    frame = np.zeros((1119, 1936, 3), dtype=np.uint8)
    items = [T("后段稳固", 300, 496), T("掌落无声", 800, 496), T("快速锁防", 1295, 496)]
    stub = Stub({300: 0.84, 800: 0.87, 1295: 0.80})
    stub._tuning = lambda: {"behavior_card": {"prefer": ["掌落无声+"],
                                              "gold_threshold": 0.5,
                                              "avoid_keywords": ["威力"]}}
    stub._do_action_card(items, frame)
    good = stub.picked_x == 800
    print(f"{'PASS' if good else 'FAIL'} 选中 x={stub.picked_x}（期望 800=「掌落无声」）")
    return good


if __name__ == "__main__":
    a = check_ratio()
    b = check_pick()
    c = check_avoid_power()
    d = check_plus_tolerance()
    ok = a and b and c and d
    print("\nRESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
