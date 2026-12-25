# -*- coding: utf-8 -*-
"""「点击任意区域关闭」弹层（获得奖励 / 道具详情）离线回归（2026-12-25 15:29 第3轮结算）。

实拍 logs/ocr_now/152934.png（1600x900）：
  获得奖励 标题@(798,178) + 中间 2 个奖励图标 20@(732,498) / 380@(966,496)
  + 背景恭喜获得页 下一奖励@(560,693) 剩余278pt@(732,694) 380@(440,713)
  + 底部「点击任意区域关闭」@(798,844)。
以前判「未知」→ 图形未知页点奖励图标 → 弹「道具详情」→ 关掉 → 弹层还在 → 再点图标，
死循环 60+ 步（15:27:59~15:29:xx）。玩家纠正：识别到点击任意区域关闭就点角落，点中间
容易进查看道具页。现在固定点左下角落 (0.06,0.88)（右下角有向日葵浮窗，不点）。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_reward_popup.py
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
        self.x, self.y, self.width, self.height = cx - 20, cy - 12, 40, 24


def mk(raw):
    out = []
    for (t, cx, cy) in raw:
        b = B(cx, cy)
        b.name = t
        out.append({"t": t, "cx": cx, "cy": cy, "b": b})
    return out


t = AutoTask.__new__(AutoTask)

# 1) 实拍 OCR
REWARD = [
    ("获得奖励", 798, 178), ("380", 966, 496), ("20", 732, 498),
    ("下一奖励", 560, 693), ("剩余278pt", 732, 694), ("380", 440, 713),
    ("点击任意区域关闭", 798, 844),
]
got = AutoTask._classify_ocr(t, mk(REWARD), None)
check("实拍获得奖励弹层 → 获得奖励", got == "获得奖励", got)

BARE = [("获得奖励", 798, 178), ("20", 732, 498), ("380", 966, 496), ("点击任意区域关闭", 798, 844)]
got = AutoTask._classify_ocr(t, mk(BARE), None)
check("仅弹层本身文字 → 获得奖励", got == "获得奖励", got)

DETAIL = [
    ("道具详情", 404, 164), ("冰岚结晶（拥有：3960)", 724, 278),
    ("努力的汗水结成冰晶，终有一日能换取丰收的果实。", 860, 332),
    ("可在岚山吟子活动的兑换商店中兑换商品。", 809, 366),
    ("点击任意区域关闭", 798, 844),
]
got = AutoTask._classify_ocr(t, mk(DETAIL), None)
check("道具详情遮罩 → 道具详情", got == "道具详情", got)

ANY = [("提示", 800, 400), ("点击任意区域关闭", 798, 844)]
got = AutoTask._classify_ocr(t, mk(ANY), None)
check("通用点击任意区域关闭 → 获得奖励（点角落关闭）", got == "获得奖励", got)


# 2) 处理函数只点左下角落，绝不点中间
class Stub:
    _do_click_anywhere_close = AutoTask._do_click_anywhere_close

    def __init__(self):
        self.clicks = []

    def log_info(self, *a, **k):
        pass

    def click_relative(self, rx, ry):
        self.clicks.append((rx, ry))


s = Stub()
s._do_click_anywhere_close(mk(BARE), None, "获得奖励")
s._do_click_anywhere_close(mk(DETAIL), None, "道具详情")
check("获得奖励/道具详情都点左下角落", s.clicks == [(0.06, 0.88), (0.06, 0.88)], s.clicks)

# 3) 源码：分发走角落处理，道具详情不再点 (0.5,0.9)
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "src", "tasks", "AutoTask.py"), encoding="utf-8").read()
check("分发有 获得奖励 分支", 'elif page == "获得奖励":' in src)
check("道具详情走角落关闭", 'self._do_click_anywhere_close(items, frame, "道具详情")' in src)
code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
check("不再有 click_relative(0.5, 0.9) 关闭遮罩", "click_relative(0.5, 0.9)" not in code)

print("ALL PASS" if OK else "FAILED")
sys.exit(0 if OK else 1)
