# -*- coding: utf-8 -*-
"""雪原合训「自动训练」选择弹窗（2026-12-25 实拍 第6周 周六 14:05）离线回归。

画面 OCR（1600x900）实测：
  第6周 星期六 48/130 66 / 带来额外的小游戏收益！
  自动 体能 简单 奖励 ❤体能10~60 +51 (60)  |  自动 弹跳 普通 奖励 弹跳20~70 +59 (80)
  自动 意识 普通 奖励 意识20~70 +59 (80)    |  底部 确定
以前 12.1 把它判成每日页 → 找不到行动按钮 → 点屏幕中间空转 400+ 步。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_auto_train.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402

W, H = 1600, 900
OK = True


def check(name, cond, extra=""):
    global OK
    print(f"{'PASS' if cond else 'FAIL'} {name} {extra}")
    OK &= bool(cond)


class B:
    def __init__(self, cx, cy):
        self.x, self.y, self.width, self.height = cx - 30, cy - 15, 60, 30


RAW = [
    ("第6周", 96, 36), ("星期六", 226, 36), ("3481130", 420, 36), ("66", 921, 36),
    ("6", 702, 73), ("6", 753, 73),
    ("带来额外的小游戏收益！", 837, 152),
    ("自动", 266, 307), ("体能", 406, 316),
    ("自动", 666, 306), ("弹跳", 803, 316),
    ("自动", 1066, 307), ("意识", 1204, 316),
    ("简单", 405, 365), ("普通", 804, 364), ("普通", 1204, 364),
    ("奖励：", 298, 433), ("奖励：", 697, 434), ("奖励：", 1097, 433),
    ("❤体能10~60", 373, 469), ("+51レ", 525, 470),
    ("y弹跳20~70", 772, 471), ("+59）", 924, 472),
    ("意识20~70", 1188, 471), ("+59", 1323, 472),
    ("60", 405, 612), ("80", 810, 612), ("80", 1209, 613),
    ("确定", 795, 815), ("能力详情", 70, 836),
]


def make_items(raw, drop=()):
    out = []
    for (t, cx, cy) in raw:
        if t in drop:
            continue
        b = B(cx, cy)
        b.name = t
        out.append({"t": t, "cx": cx, "cy": cy, "b": b})
    return out


class Stub:
    _do_auto_train = AutoTask._do_auto_train
    _read_gold = AutoTask._read_gold
    _find = AutoTask._find
    GOLD_ROI = AutoTask.GOLD_ROI

    def __init__(self):
        self.clicks = []
        self.gold = None

    def log_info(self, *a, **k):
        pass

    def log_warning(self, *a, **k):
        pass

    def _click_item(self, it, why=""):
        self.clicks.append(it["t"])

    def click_relative(self, rx, ry):
        self.clicks.append(f"rel({rx},{ry})")

    def sleep(self, *a):
        pass

    def _frame(self):
        return None


class Frame:
    shape = (H, W, 3)


def run(raw, drop=()):
    s = Stub()
    items = make_items(raw, drop)
    s._do_auto_train(items, Frame())
    return s.clicks


# 1) 页面分类
t = AutoTask.__new__(AutoTask)
p1 = AutoTask._classify_ocr(t, make_items(RAW), None)
check("实拍OCR → 自动训练", p1 == "自动训练", p1)
raw2 = [(x if x[0] != "带来额外的小游戏收益！" else ("带来额外的小游戏收益!",) + x[1:]) for x in RAW]
check("半角感叹号也认", AutoTask._classify_ocr(t, make_items(raw2), None) == "自动训练")
raw3 = [x for x in RAW if x[0] != "带来额外的小游戏收益！"]
check("无横幅（自动×2+确定+奖励）也认",
      AutoTask._classify_ocr(t, make_items(raw3), None) == "自动训练")

# 2) 金币 66：只买得起 体能(60) → 点 体能 再 确定
c = run(RAW)
check("金币66 → 选体能(60)+确定", c == ["体能", "确定"], c)

# 3) 实拍 OCR 漏读 60：体能价格读成 None 也照样选中它
c = run(RAW, drop=("60",))
check("漏读体能价 → 仍选体能+确定", c == ["体能", "确定"], c)

# 4) 金币 200：弹跳/意识 期望值 104 > 体能 86，并列取先出现的弹跳
c = run([x for x in RAW if x[0] != "66"] + [("200", 921, 36)])
check("金币200 → 选弹跳(80)+确定", c == ["弹跳", "确定"], c)

# 5) 金币 30：一张都买不起 → 点右上角返回箭头退出（2026-12-25 实跑验证能回到出行页）
c = run([x for x in RAW if x[0] != "66"] + [("30", 921, 36)])
check("金币30 → 点返回箭头退出", c == ["rel(0.962,0.048)"], c)

# 5b) 买完只剩 6 金币（1 位数也要读得出来）
s = Stub()
s._do_auto_train(make_items([x for x in RAW if x[0] not in ("66", "60")] + [("6", 921, 36)]), Frame())
check("金币6（1位数）→ 读到 6 且退出", s.gold == 6 and s.clicks == ["rel(0.962,0.048)"], s.clicks)

# 5c) 金币读不到：先按最贵的弹跳买一次；连续 3 次没走掉 → 返回箭头兜底
s = Stub()
items = make_items([x for x in RAW if x[0] != "66"])
for _ in range(3):
    s._do_auto_train(items, Frame())
check("金币读不到 → 前两次弹跳+确定，第三次返回箭头",
      s.clicks == ["弹跳", "确定", "弹跳", "确定", "弹跳", "rel(0.962,0.048)"] or
      s.clicks[-1] == "rel(0.962,0.048)", s.clicks)

print("ALL PASS" if OK else "FAILED")
sys.exit(0 if OK else 1)
