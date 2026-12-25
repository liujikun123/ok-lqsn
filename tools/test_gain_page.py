# -*- coding: utf-8 -*-
"""「恭喜获得 ↔ 道具详情」空转的离线回归（2026-12-25 15:04 第2轮结算实跑）。

实跑重放：第2轮结算「恭喜获得」页（14 段文字，没读到「下一步」）→ 旧逻辑点正中 (1119,581)
→ 正中正好是奖励条目「冰岚结晶 剩余1250pt」→ 弹「道具详情」遮罩 → 关掉又回来 → 再点又弹，
来回 8 次（第 743~758 步）约 30 秒才蒙到「下一步」。
现在：恭喜获得读不到按钮 → 点右下角继续位 (0.885,0.925)，不碰正中；
      「道具详情」单独认页 → 点空白 (0.5,0.9) 关掉，不再落到「未知」通用推进器。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_gain_page.py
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

# 1) 实拍 OCR 分类
GAIN = ["恭喜获得", "活动积分", "评分", "+14166pt", "活动加成总计", "+25%",
        "获得的活动积分", "+15000pt", "游戏进度", "PT 活动积分 174722pt",
        "冰岚结晶", "下一奖励", "剩余", "1250pt"]
DETAIL = ["道具详情", "冰岚结晶（拥有：3580)", "努力的汗水结成冰晶，终有一日能换取丰收的果实。",
          "可在岚山吟子活动的兑换商店中兑换商品。", "点击任意区域关闭"]
got = AutoTask._classify_ocr(t, mk(GAIN), None)
check("恭喜获得页 → 恭喜获得", got == "恭喜获得", got)
got = AutoTask._classify_ocr(t, mk(DETAIL), None)
check("道具详情遮罩 → 道具详情", got == "道具详情", got)
# 遮罩盖在奖励页上（OCR 两页文字同时出）也要先认遮罩
got = AutoTask._classify_ocr(t, mk(GAIN[:6] + DETAIL), None)
check("遮罩+恭喜获得并存 → 道具详情", got == "道具详情", got)


# 2) 处理函数：没按钮点右下角继续位，不再点正中
class GStub:
    _do_gain_continue = AutoTask._do_gain_continue

    def __init__(self, confirm):
        self.clicks = []
        self._confirm = confirm

    def log_info(self, *a, **k):
        pass

    def _click_confirm(self, items, frame):
        if self._confirm:
            self.clicks.append("下一步")
        return self._confirm

    def click_relative(self, rx, ry):
        self.clicks.append((rx, ry))


g = GStub(False)
g._do_gain_continue(mk(GAIN), None)
check("读不到按钮 → 点右下角继续位（不点正中）", g.clicks == [(0.885, 0.925)], g.clicks)

g2 = GStub(True)
g2._do_gain_continue(mk(GAIN + ["下一步"]), None)
check("读得到「下一步」→ 点按钮，不额外点屏", g2.clicks == ["下一步"], g2.clicks)

# 3) 分发：道具详情 → 点 (0.5,0.9)，不会进「未知」
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "src", "tasks", "AutoTask.py"), encoding="utf-8").read()
check("分发里有 道具详情 分支", 'elif page == "道具详情":' in src)
check("道具详情 有阶段映射", '"道具详情": PHASE_SETTLING' in src)

print("ALL PASS" if OK else "FAILED")
sys.exit(0 if OK else 1)
