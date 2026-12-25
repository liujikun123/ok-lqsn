# -*- coding: utf-8 -*-
"""比赛进行中（战斗画面）与赛前准备「跳过无效改打」的离线回归（2026-12-25 实跑）。

战斗画面 OCR 样例取自 run_142344 第 271~278 步（第7周 周日 决赛，跳过不可用被推进去）：
  都立北空之丘 / 北空 / 20 / 1:55 / 26 / 雪之虹梦 / 指导 …
以前判「未知」→ 通用推进器乱点 15 步停机；现在判「比赛中」→ 一直点左下角快进 (0.052,0.932)。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_match_live.py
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
    def __init__(self, t, i):
        self.name = t
        self.x, self.y, self.width, self.height = 100 + i * 10, 100, 10, 10


def mk(texts):
    return [{"t": t, "cx": 100 + i * 10, "cy": 100, "b": B(t, i)} for i, t in enumerate(texts)]


t = AutoTask.__new__(AutoTask)

# 1) 战斗画面各帧 → 比赛中
LIVE = [
    ["都立北空之丘", "北空", "20", "0 1:55", "26", "雪之虹梦", "'", "指导"],
    ["都立北空之丘", "北X", "20", "01:45", "26", "雪之虹梦", "C4Y555", "★"],
    ["都立北空之丘", "北空", "01:05", "二分", "28", "雪之虹梦", "ı", "C041555"],
    ["都立北空之丘", "北空", "24", "30", "雪之虹梦", "二分", "真崎", "助攻精英"],
    ["都立北空之丘北空", "22", "01:12", "28", "雪之虹梦", "佐久i", "直崎", "力竭！!"],
]
for i, texts in enumerate(LIVE):
    got = AutoTask._classify_ocr(t, mk(texts), None)
    check(f"战斗帧{i + 1} → 比赛中", got == "比赛中", got)

# 2) 比赛结果页（失败/得分表/好的）不能被当战斗画面
res = ["失败", "28", "32", "指导", "控卫", "分卫", "MVP", "得分", "篮板", "好的", "灯崎雪乃"]
check("失败结算页 ≠ 比赛中", AutoTask._classify_ocr(t, mk(res), None) != "比赛中",
      AutoTask._classify_ocr(t, mk(res), None))

# 3) 赛前准备仍然认得（含 OCR 把「跳过比赛」读成「跳过北赛」）
pre = ["赛前准备", "跳过北赛", "前往比赛", "都立北空之丘", "雪之虹梦"]
got = AutoTask._classify_ocr(t, mk(pre), None)
check("赛前准备（跳过北赛）→ 赛前准备", got == "赛前准备", got)


# 4) _do_pretrain：跳过点两次没反应 → 第三次改点「前往比赛」
class PStub:
    _do_pretrain = AutoTask._do_pretrain
    _find = AutoTask._find

    def __init__(self):
        self.clicks = []
        self._pretrain_n = 0

    def log_info(self, *a, **k):
        pass

    def log_warning(self, *a, **k):
        pass

    def _click_btn(self, it, why="", frame=None):
        self.clicks.append(it["t"])

    def _click_item(self, it, why=""):
        self.clicks.append(it["t"])

    def click_relative(self, rx, ry):
        self.clicks.append(f"rel({rx},{ry})")


items = mk(["赛前准备", "跳过比赛", "前往比赛"])
p = PStub()
for _ in range(3):
    p._do_pretrain(items, None)
check("跳过无效 → 第三次改打比赛", p.clicks == ["跳过比赛", "跳过比赛", "前往比赛"], p.clicks)

# 5) 正常可跳过：一直点跳过
p2 = PStub()
p2._do_pretrain(items, None)
p2._pretrain_n = 0
p2._do_pretrain(items, None)
check("正常情况点跳过比赛", p2.clicks == ["跳过比赛", "跳过比赛"], p2.clicks)

# 6) _do_match_live：每步点左下角快进 (0.052, 0.932)
class MStub:
    _do_match_live = AutoTask._do_match_live

    def __init__(self):
        self.clicks = []

    def log_info(self, *a, **k):
        pass

    def click_relative(self, rx, ry):
        self.clicks.append((rx, ry))

    def sleep(self, s):
        pass


m = MStub()
m._do_match_live([], None)
m._do_match_live([], None)
check("战斗中连点快进", m.clicks == [(0.052, 0.932), (0.052, 0.932)], m.clicks)

print("ALL PASS" if OK else "FAILED")
sys.exit(0 if OK else 1)
