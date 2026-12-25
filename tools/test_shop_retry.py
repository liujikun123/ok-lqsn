# -*- coding: utf-8 -*-
"""商店「点开卡片没生效 → 补点一次」回归自测（离线）。

来由（2026-12-24 实跑）：步进阻塞 9 秒后放行的那次点击「点了等于没点」，
点「白神的训练手册」后详情面板还停在上一件「投射秘籍+」。
现在 `_shop_try_buy` 在详情没切过来时会补点一次卡片；两次都对不上就绝不买。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_shop_retry.py
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Stub:
    _shop_try_buy = AutoTask._shop_try_buy
    _shop_core = AutoTask._shop_core
    _shop_wait_detail = AutoTask._shop_wait_detail
    _shop_detail_ok = AutoTask._shop_detail_ok
    _shop_mark_frozen = AutoTask._shop_mark_frozen

    def __init__(self, titles_by_attempt):
        self.titles_by_attempt = list(titles_by_attempt)
        self.attempt = 0
        self.polls = 0
        self.item_clicks = []
        self.clicks = []
        self.yellow_calls = 0
        self.logs = []
        self.shop_tried_names = {}
        self.shop_bought = 0
        self.shop_bought_trip = 0
        self.shop_bought_cats = set()
        self.stat = {"buy": []}
        self.extra = []

    # --- 桩 ---
    def log_info(self, m):
        self.logs.append(("I", m))

    def log_warning(self, m):
        self.logs.append(("W", m))

    def sleep(self, _s):
        pass

    def _click_item(self, it, why=""):
        self.item_clicks.append((it["t"], why))

    def click(self, x, y):
        self.clicks.append((x, y))

    def _frame(self):
        self.polls += 1
        if self.polls % 6 == 1 and self.polls > 1:
            self.attempt += 1
        return np.zeros((900, 1600, 3), np.uint8)

    def _shop_detail_open(self, _frame):
        return True

    def _texts(self, _frame):
        idx = self.polls - 1
        if idx < 0:
            return []
        title = self.titles_by_attempt[min(idx // 6, len(self.titles_by_attempt) - 1)]
        items = [{"t": title, "cx": 1200, "cy": 120, "b": None}] if title else []
        return items + list(self.extra)

    def _yellow_rect_center(self, frame, roi=None):
        self.yellow_calls += 1
        return None

    def _frame_diff(self, a, b):
        return 0.0


def run(titles, label, expect_yellow):
    s = Stub(titles)
    hit = {"item": {"t": "白神的训练手册"}, "name": "白神的训练手册", "price": 0,
           "kind": "free"}
    ret = s._shop_try_buy({"name": "白神的训练手册", "price": 0, "kind": "free"},
                          "list", hit)
    assert ret is False, f"{label}: 不应购买成功"
    assert len(s.item_clicks) == 2, f"{label}: 应点卡片 2 次，实际 {len(s.item_clicks)}"
    assert s.clicks == [], f"{label}: 不应点击购买按钮，实际 {s.clicks}"
    assert (s.yellow_calls == 1) is expect_yellow, \
        f"{label}: 核对通过后应进入购买按钮定位（yellow_calls={s.yellow_calls}）"
    print(f"[CASE] {label} ✅")


def main():
    # 6 次轮询（一次等待）始终是旧面板标题 → 补点一次仍不匹配 → 放弃
    run(["投射秘籍+", "投射秘籍+"], "两次都是旧面板 → 补点一次后仍放弃，不买", False)
    # 第一次 6 帧全是旧标题，第二次 6 帧切到新标题 → 补点后核对通过
    run(["投射秘籍+", "白神的训练手册"], "第一次没切过来、补点后对上 → 继续购买流程", True)
    # 第一次就对上 → 只点一次卡片
    s = Stub(["白神的训练手册"])
    hit = {"item": {"t": "白神的训练手册"}, "name": "白神的训练手册", "price": 0,
           "kind": "free"}
    s._shop_try_buy({"name": "白神的训练手册", "price": 0, "kind": "free"}, "list", hit)
    assert len(s.item_clicks) == 1, f"一次对上不应补点：{len(s.item_clicks)}"
    print("[CASE] 第一次就对上 → 只点一次卡片 ✅")

    # 货架上有别的商品「已售罄」→ 不能把正常商品误判成冻结
    s = Stub(["怪味饮料"])
    s.extra = [{"t": "已售罄", "cx": 560, "cy": 560}, {"t": "白神的笔记", "cx": 571, "cy": 529}]
    hit = {"item": {"t": "怪味饮料"}, "name": "怪味饮料", "price": 25, "kind": "stamina"}
    s._shop_try_buy({"name": "怪味饮料", "price": 25, "kind": "stamina"}, "stamina", hit)
    assert not any("详情提示" in m for _lv, m in s.logs), \
        f"货架已售罄把正常商品误判冻结：{s.logs}"
    assert s.yellow_calls == 1, "应进入购买按钮定位"
    print("[CASE] 货架别的商品「已售罄」不误伤正常商品 ✅")
    print("\nall passed")


if __name__ == "__main__":
    main()
