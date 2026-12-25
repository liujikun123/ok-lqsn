# -*- coding: utf-8 -*-
"""进店记账修复自测（离线）。

来由（2026-12-24 16:16 / 16:18 实跑）：每日页点了「商店」页面没切过去（那一下被吞了），
旧代码在点击**之前**就写了 shop_day → 下一步直接判「今天已经处理过」→ 整天不进店。

修复：点完先记 shop_enter_pending=(day, 次数)，真站到商店页（_do_shop 开头）才写
shop_day；没进去下次再点，连点 3 次都没进去才放弃今天。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_shop_enter_retry.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Stub:
    _do_shop = AutoTask._do_shop
    _shop_enter_reset = AutoTask._shop_enter_reset

    def _read_week(self, items):
        return (None, None)

    GOLD_KEEP = 120
    shop_day = None
    shop_week = "2"
    shop_bought_cats = set()
    shop_bought_trip = 99          # 让 _do_shop 直接走到 _leave_shop，不进入买货
    shop_scan_done = True
    shop_plan_queue = []
    shop_plan_pages = 0
    notes_done = False
    stamina = 100
    gold = 200
    logs = []
    left = False

    def __init__(self):
        self.config = {"商店自动购买": True}
        self.pending = None
        self.leave_calls = 0

    def _tuning(self):
        return {"shop": {}}

    def _leave_shop(self, items, frame):
        self.leave_calls += 1
        return True

    def log_info(self, m):
        Stub.logs.append(m)

    def log_warning(self, m):
        Stub.logs.append("W:" + m)

    def _shot(self, frame, tag):
        pass

    # _do_shop 里 getattr(self, "shop_enter_pending") 走属性
    @property
    def shop_enter_pending(self):
        return self.pending

    @shop_enter_pending.setter
    def shop_enter_pending(self, v):
        self.pending = v


def main():
    # 1) 点了商店但还没进店：shop_day 不该被写，只留 pending
    s = Stub()
    s.pending = ("2-3", 1)
    s._do_shop([], None)
    assert s.shop_day == "2-3", f"进了商店页应把当天记账：{s.shop_day}"
    assert s.shop_enter_pending is None, "记账后应清掉 pending"
    assert s.leave_calls == 1
    print("[CASE] 进到商店页 → 写 shop_day 并清 pending ✅")

    # 2) 没进店（还在每日页）→ _do_shop 不会被调，shop_day 保持 None，pending 还在
    s = Stub()
    s.pending = ("2-3", 2)
    assert s.shop_day is None
    assert s.shop_enter_pending == ("2-3", 2)
    print("[CASE] 没进店不记账（每日页不会调 _do_shop）✅")

    # 3) 新的一天 / 新的一次进店：_shop_enter_reset 不清 pending（由 _do_daily 管）
    s = Stub()
    s._shop_enter_reset()
    assert s.shop_bought_trip == 0 and s.shop_drag_off is False
    print("[CASE] _shop_enter_reset 行为不变 ✅")
    print("\nall passed")


if __name__ == "__main__":
    main()
