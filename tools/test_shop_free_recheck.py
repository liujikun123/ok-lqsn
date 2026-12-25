# -*- coding: utf-8 -*-
"""商店 0 元馈赠「购买阶段漏买」复现/回归测试（离线）。

玩家 2026-12-14 抽查：第 6 周某天商店里 0 元「白神的笔记」没买。

根因：0 元商品（白神的笔记/训练手册/馈赠…）名字不在 SHOP_CATS 里，
完全靠 `_shop_price()==0` 才被 `_shop_offers` 归为 free。
  - 扫描帧价格 OCR 成 0   → 进购买名单（日志「本次计划 白神的笔记(0元/free)」）
  - 购买帧 `_shop_screen()` 重新抓帧，价格 OCR 成 None → 被当 other 丢弃
    → `_shop_match` 在当前屏找不到 → 跳过笔记去买下一件 → 名单清完，笔记漏买。

特征：计划里有 free 商品，但实际只买了别的；日志无「点击「白神的笔记」」。

修法：`_shop_buy_step` 匹配不到名单里的 free 商品时，用名字直接去当前帧 OCR
文本里找（构造临时 offer），让 0 元馈赠不因价格读丢而漏买。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_shop_free_recheck.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, h):
        self.height = h


def it(t, cx, cy, h=28):
    return {"t": t, "cx": cx, "cy": cy, "b": Box(h)}


def card(name, price, cx, cy=300):
    return [it(name, cx, cy), it("剩余：1", cx, cy + 174), it(str(price), cx, cy + 217)]


class Stub:
    SHOP_CATS = AutoTask.SHOP_CATS
    SHOP_NON_ITEM = AutoTask.SHOP_NON_ITEM
    _shop_core = staticmethod(AutoTask._shop_core)
    _shop_name_bad = AutoTask._shop_name_bad
    SHOP_BAD_PUNCT = AutoTask.SHOP_BAD_PUNCT
    _shop_match = AutoTask._shop_match
    _shop_kind = AutoTask._shop_kind
    _shop_price = AutoTask._shop_price
    _shop_offers = AutoTask._shop_offers
    _shop_on_shelf = AutoTask._shop_on_shelf
    _shop_sold_out = AutoTask._shop_sold_out

    def __init__(self):
        self.logs = []
        self.current_items = []
        self.bought = []

    def log_info(self, m):
        self.logs.append(str(m))

    def log_warning(self, m):
        self.logs.append("W:" + str(m))

    def _frame(self):
        return object()   # 非 None 即可；_texts 下面用桩替换

    def _texts(self, frame):
        return list(self.current_items)

    def _shop_screen(self):
        return self._shop_offers(self._texts(None), None), object()

    @property
    def shop_plan_queue(self):
        return self._plan

    @shop_plan_queue.setter
    def shop_plan_queue(self, v):
        self._plan = v

    shop_tried_names = {}
    shop_plan_pages = 0

    def _shop_try_buy(self, o, why, hit):
        self.bought.append(o["name"])
        return True

    # 供被测的 _shop_buy_step 用
    def _scroll_shelf(self, frame, n):
        return 0, None     # 翻不动 → 收工（正是漏买的收尾）


CASES = []


def case(title):
    def deco(fn):
        CASES.append((title, fn))
        return fn
    return deco


# 把被测方法挂到 Stub 上（用真实实现，避免测试写出与源码不一致的假逻辑）
Stub._shop_buy_step = AutoTask._shop_buy_step
if hasattr(AutoTask, "_shop_free_name_offer"):
    Stub._shop_free_name_offer = AutoTask._shop_free_name_offer


@case("购买帧价格读丢(None)时，名单里的 0 元笔记仍能被定位并买下")
def _():
    s = Stub()
    # 计划阶段：笔记(0元/free) + 专属饮料(60元/sway)，笔记排第一
    s._plan = [{"name": "白神的笔记", "price": 0, "kind": "free", "why": "free"},
               {"name": "摇摆专属饮料", "price": 60, "kind": "sway", "why": "sway"}]
    # 购买帧：货架上「白神的笔记」价格 OCR 成 None（被 _shop_offers 丢弃），
    #         只有「摇摆专属饮料」价格正常=60
    s.current_items = (card("白神的笔记", None, 400)
                       + card("摇摆专属饮料", 60, 800))
    # None 会让它落在 _shop_offers 的 other 分支被丢；确认笔记确实不在 offers 里
    offers = s._shop_offers(s.current_items, None)
    assert all(o["name"] != "白神的笔记" for o in offers), offers
    # 执行一步购买：应优先把笔记救回来买掉，而不是跳过去买饮料
    s._shop_buy_step()
    assert s.bought and s.bought[0] == "白神的笔记", (s.bought, s.logs)


@case("名字都不在当前帧 → 正常翻页收工，不误造商品")
def _():
    s = Stub()
    s._plan = [{"name": "白神的笔记", "price": 0, "kind": "free", "why": "free"}]
    s.current_items = card("弹跳秘籍", 60, 400)
    s._shop_buy_step()
    assert s.bought == [], (s.bought, s.logs)


@case("0 元兜底按名字模糊匹配（OCR 把白神读成自神也能定位）")
def _():
    s = Stub()
    s._plan = [{"name": "白神的笔记", "price": 0, "kind": "free", "why": "free"}]
    s.current_items = card("自神的笔记", None, 400)   # OCR 混淆：白→自，且价格读丢
    s._shop_buy_step()
    assert s.bought and s.bought[0] == "白神的笔记", (s.bought, s.logs)


@case("名字毫不相干的 0 元项不会被兜底误认")
def _():
    s = Stub()
    s._plan = [{"name": "白神的笔记", "price": 0, "kind": "free", "why": "free"}]
    s.current_items = card("器材手册", 80, 400)
    s._shop_buy_step()
    assert s.bought == [], (s.bought, s.logs)


def main():
    passed = failed = 0
    for title, fn in CASES:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"[CASE] {title}\n    ❌ {exc}")
        except Exception as exc:                       # noqa: BLE001
            failed += 1
            print(f"[CASE] {title}\n    💥 {type(exc).__name__}: {exc}")
        else:
            passed += 1
            print(f"[CASE] {title}\n    ✅")
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
