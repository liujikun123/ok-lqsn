# -*- coding: utf-8 -*-
"""2026-12-25 17:16 实跑停机复盘回归：

1) 自动训练弹窗换个日子 OCR 只剩「请选择一个小游戏/自动/弹跳/意识/简单/困难」（横幅、奖励、
   价格、确定全没读出来）→ 旧判据落空被判每日页 → 连点中间 15 步 → 通用推进器乱点进拼图。
2) 拼图「游戏结束」结算页（本次得分/历史最高分，无按钮）→ 旧逻辑按 ESC 5 次不动 → 停机。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_minigame_result.py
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


def items_of(raw):
    out = []
    for (t, cx, cy) in raw:
        b = B(cx, cy)
        b.name = t
        out.append({"t": t, "cx": cx, "cy": cy, "b": b})
    return out


# ---- 1) 17:16:16 实跑 OCR（自动训练弹窗缺横幅/确定版） ----
STUCK = [
    ("第3周", 96, 36), ("星期日", 226, 36), ("3 130/130", 434, 36), ("458", 921, 36),
    ("战艮三", 1306, 39), ("请选择一个小游戏", 800, 152),
    ("自动", 266, 307), ("弹跳", 406, 316),
    ("意识", 666, 316), ("弹跳", 806, 316),
    ("简单", 405, 365), ("困难", 804, 364), ("困难", 1204, 364),
]

t = AutoTask.__new__(AutoTask)
got = AutoTask._classify_ocr(t, items_of(STUCK), None)
check("17:16 实跑弹窗 → 自动训练（不再判每日页）", got == "自动训练", got)

# 带行动按钮的每日页不能被抢
DAILY = [
    ("第3周", 96, 36), ("星期日", 226, 36), ("3 130/130", 434, 36), ("458", 921, 36),
    ("训练", 1300, 500), ("比赛", 1300, 700),
]
got = AutoTask._classify_ocr(t, items_of(DAILY), None)
check("每日页（有训练/比赛按钮）仍判每日页", got == "每日页", got)

# 训练项页带属性列表不能被抢
TRAINPAGE = [
    ("第3周", 96, 36), ("星期日", 226, 36), ("3 130/130", 434, 36), ("458", 921, 36),
    ("投射", 1330, 300), ("弹跳", 1330, 400), ("失败率0%", 900, 500), ("决定", 1525, 306),
]
got = AutoTask._classify_ocr(t, items_of(TRAINPAGE), None)
check("训练项页（决定/失败率）不误判自动训练", got != "自动训练", got)


# ---- 2) 自动训练缺价/缺确定：点第一张卡 + 固定位确定 ----
class Stub:
    _do_auto_train = AutoTask._do_auto_train
    _do_minigame = AutoTask._do_minigame
    _read_gold = AutoTask._read_gold
    _find = AutoTask._find
    GOLD_ROI = AutoTask.GOLD_ROI

    def __init__(self):
        self.clicks = []
        self.gold = None
        self.minigame_tries = 0
        self.logs = []

    def log_info(self, *a, **k):
        self.logs.append(" ".join(str(x) for x in a))

    def log_warning(self, *a, **k):
        self.logs.append(" ".join(str(x) for x in a))

    def log_error(self, *a, **k):
        self.logs.append("ERR " + " ".join(str(x) for x in a))

    def _click_item(self, it, why=""):
        self.clicks.append(it["t"])

    def click_relative(self, rx, ry):
        self.clicks.append(f"rel({rx},{ry})")

    def sleep(self, *a):
        pass

    def _frame(self):
        return None

    def _shot(self, *a, **k):
        pass


class Frame:
    shape = (900, 1600, 3)


s = Stub()
s._do_auto_train(items_of(STUCK), Frame())
check("缺价/缺确定 → 点第一张卡 + 固定位确定 (0.5,0.906)",
      s.clicks == ["弹跳", "rel(0.5,0.906)"], s.clicks)

# ---- 3) 拼图「游戏结束」结算页：点 (0.5,0.72) 继续，不计失败 ----
RESULT = [
    ("得分", 112, 30), ("00:27", 700, 50), ("300", 114, 106), ("游戏结束", 800, 135),
    ("拼图碎片", 1328, 92), ("本次得分", 649, 531), ("历史最高分", 948, 532),
    ("300", 652, 584), ("1350", 948, 585), ("投射", 440, 712), ("S+", 514, 716),
]
got = AutoTask._classify_ocr(t, items_of(RESULT), None)
check("游戏结束结算页 → 小游戏", got == "小游戏", got)

s = Stub()
s.minigame_tries = 2
s._do_minigame(items_of(RESULT), None)
check("结算页点 (0.5,0.72) 且清零失败计数",
      s.clicks == ["rel(0.5,0.72)"] and s.minigame_tries == 0, (s.clicks, s.minigame_tries))

# 进行中的拼图页（有放弃）：仍走放弃
RUNNING = [
    ("得分", 112, 30), ("00:12", 700, 50), ("拼图碎片", 1328, 92),
    ("放弃", 1224, 818), ("收回碎片", 1460, 820),
]
got = AutoTask._classify_ocr(t, items_of(RUNNING), None)
check("进行中的拼图页 → 小游戏", got == "小游戏", got)
s = Stub()
s._do_minigame(items_of(RUNNING), None)
check("进行中拼图 → 点「放弃」并计数 +1",
      s.clicks and s.clicks[0] == "放弃" and s.minigame_tries == 1, (s.clicks, s.minigame_tries))

print("ALL PASS" if OK else "FAILED")
sys.exit(0 if OK else 1)
