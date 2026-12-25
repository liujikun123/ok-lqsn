# -*- coding: utf-8 -*-
"""扭蛋三选一必须按页面结构认，不能靠顶部奖励横幅文字（2026-12-25 15:17 玩家纠正）。

「带来额外的扭蛋收益」「带来额外的小游戏收益」其实是**升级结算奖励名**（横幅），
别的结算/奖励提示也可能出现，拿它当页面标志会把结算页误判成扭蛋/自动训练页。
实拍（logs/audit/20261225_143911/W6D6/150117_NOTE_EGG.png，1600x900）结构：
  3 张属性选项卡标题 y≈351（「弹跳专注」「体能增加」「投射增加++」）
  + 3 个价格 y≈599（60/60/100）+ 底部「确定」@(798,822) + 左下「能力详情」@(71,839)。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_egg_struct.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402

OK = True


def check(name, cond, extra=""):
    global OK
    print(f"{'PASS' if cond else 'FAIL'} {name} {extra}")
    OK &= bool(cond)


class B:
    def __init__(self, cx, cy):
        self.x, self.y, self.width, self.height = cx - 30, cy - 15, 60, 30


def mk(raw):
    out = []
    for (t, cx, cy) in raw:
        b = B(cx, cy)
        b.name = t
        out.append({"t": t, "cx": cx, "cy": cy, "b": b})
    return out


t = AutoTask.__new__(AutoTask)

# 实拍 OCR（W6D6 150117_NOTE_EGG.png，含横幅文字）
EGG_RAW = [
    ("第6周", 95, 36), ("星期六", 227, 36), ("B 88/130", 420, 36), ("372", 922, 37), ("6", 754, 72),
    ("带来额外的扭蛋收益", 832, 157),
    ("弹跳专注", 391, 351), ("体能增加", 800, 351), ("投射增加++", 1207, 351),
    ("消耗所有精力，训练主力", 388, 405), ("主力体能+30（+28，", 773, 401),
    ("主力投射+72（+61，", 1184, 401), ("队", 926, 404), ("队", 1331, 404),
    ("获得弹跳+48（+45", 359, 439), ("友属性小幅提升", 742, 438), ("友属性大幅提升", 1150, 440),
    ("队友属性中幅提升", 349, 476),
    ("60", 411, 599), ("60", 819, 599), ("100", 1226, 598),
    ("确定", 798, 822), ("能力详情", 71, 839),
]
got = AutoTask._classify_ocr(t, mk(EGG_RAW), None)
check("实拍扭蛋页 → 扭蛋选择", got == "扭蛋选择", got)

# 没识别到横幅那句（OCR 漏读/横幅已消失）也必须照样认出来
got = AutoTask._classify_ocr(t, mk([x for x in EGG_RAW if "扭蛋收益" not in x[0]]), None)
check("无横幅文字仍 → 扭蛋选择", got == "扭蛋选择", got)

# 升级结算奖励提示里出现「带来额外的扭蛋收益」→ 不能误判成扭蛋页
SETTLE = [("第6周", 95, 36), ("星期六", 227, 36), ("升级结算", 800, 300),
          ("带来额外的扭蛋收益", 832, 157), ("获得奖励", 500, 500), ("确认", 800, 820)]
got = AutoTask._classify_ocr(t, mk(SETTLE), None)
check("只有奖励名没有卡片 → 不是扭蛋选择", got != "扭蛋选择", got)

# 自动训练页同理：只有「带来额外的小游戏收益」不算数
AUTO = [("第6周", 96, 36), ("星期六", 226, 36), ("3481130", 420, 36), ("66", 921, 36),
        ("带来额外的小游戏收益", 837, 152),
        ("自动", 266, 307), ("体能", 406, 316), ("自动", 666, 306), ("弹跳", 803, 316),
        ("自动", 1066, 307), ("意识", 1204, 316),
        ("奖励：", 298, 433), ("奖励：", 697, 434), ("奖励：", 1097, 433),
        ("60", 405, 612), ("80", 810, 612), ("80", 1209, 613),
        ("确定", 795, 815), ("能力详情", 70, 836)]
got = AutoTask._classify_ocr(t, mk(AUTO), None)
check("自动训练页（含横幅结构全）→ 自动训练", got == "自动训练", got)
got = AutoTask._classify_ocr(t, mk([x for x in AUTO if x[0] in ("第6周", "星期六", "带来额外的小游戏收益",
                                                              "获得奖励")] + [("确认", 800, 820)]), None)
check("只有奖励横幅 → 不是自动训练", got != "自动训练", got)

# 源码里不该再拿那两句横幅当分类条件
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "src", "tasks", "AutoTask.py"), encoding="utf-8").read()
code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
check("分类代码不再引用「带来额外的扭蛋收益」", 'if "带来额外的扭蛋收益" in joined' not in code)
check("分类代码不再引用「带来额外的小游戏收益」", 'if "带来额外的小游戏收益" in joined' not in code)

print("ALL PASS" if OK else "FAILED")
sys.exit(0 if OK else 1)
