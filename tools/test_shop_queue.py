# -*- coding: utf-8 -*-
"""商店「扫一遍 → 排名单 → 照着名单买」离线自测（不需要游戏在跑）。

玩家 2026-11-29 的两条要求，就是这两个用例：
  ① 进店只扫一次货架，把这次要买的**一次排完**（而不是买一件扫一遍）；
  ② 买完卡片会消失、后面的整体上移，位置不固定 → 每次买之前按 **OCR 名字**
     在当前这一屏重新定位，不能拿扫描时的坐标直接点。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_shop_queue.py
"""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, h=30):
        self.height = h


def it(t, x, y, h=30):
    return {"t": t, "cx": x, "cy": y, "b": Box(h)}


def shelf(goods):
    """goods = [(名字, x, y, 价格)]；价格 None = OCR 没读到。"""
    items = [it("上新时间 7天后", 300, 200)]
    for name, x, y, price in goods:
        items.append(it(name, x, y))
        items.append(it("剩余：1", x, y + 79))
        if price is not None:
            items.append(it(str(price), x, y + 124))
    return items


class Stub:
    _shop_kind = AutoTask._shop_kind
    _shop_price = AutoTask._shop_price
    _shop_offers = AutoTask._shop_offers
    _shop_on_shelf = AutoTask._shop_on_shelf
    _shop_sold_out = AutoTask._shop_sold_out
    _shop_plan = AutoTask._shop_plan
    _shop_plan_all = AutoTask._shop_plan_all
    _shop_core = staticmethod(AutoTask._shop_core)
    _shop_name_bad = AutoTask._shop_name_bad
    SHOP_BAD_PUNCT = AutoTask.SHOP_BAD_PUNCT
    _shop_match = AutoTask._shop_match
    _shop_screen = AutoTask._shop_screen
    _shop_buy_step = AutoTask._shop_buy_step
    SHOP_CATS = AutoTask.SHOP_CATS
    SHOP_NON_ITEM = AutoTask.SHOP_NON_ITEM
    GOLD_KEEP = AutoTask.GOLD_KEEP

    stamina = 80
    last_equip_count = 0
    gold = 500
    notes_done = False
    weekday = None
    shop_week = "7"          # 收尾期：只买加属性的
    shop_weekday = 1
    shop_tried_names = {}
    shop_bought_cats = set()
    shop_scan_done = False
    shop_plan_queue = []
    shop_plan_pages = 0
    logs = []

    def log_info(self, m):
        Stub.logs.append(m)

    def log_warning(self, m):
        Stub.logs.append("W:" + m)

    def _tuning(self):
        import yaml
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "config", "strategy.yaml"), encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("tuning", {}) or {}

    # 画面：用例里换 self.items_now 就当「货架已经变过（买掉一件/整体上移）」
    items_now = []

    def _frame(self):
        return "frame"

    def _texts(self, frame=None):
        return self.items_now

    def _scroll_shelf(self, frame, direction=1, min_shift=8.0, allow_drag=True):
        return 0.0, frame        # 到底了

    def _shop_try_buy(self, o, why, hit):
        self.bought.append((o["name"], hit["item"]["cx"], hit["item"]["cy"]))
        return True


Stub.bought = []

CASES = []


def case(title):
    def deco(fn):
        CASES.append((title, fn))
        return fn
    return deco


def make(week="7", gold=1000, stamina=80, items=None):
    s = Stub()
    s.logs = []
    s.bought = []
    s.shop_week = week
    s.gold = gold
    s.stamina = stamina
    s.shop_bought_cats = set()
    s.shop_tried_names = {}
    s.shop_scan_done = False
    s.shop_plan_queue = []
    s.shop_plan_pages = 0
    s.items_now = items if items is not None else shelf([
        ("防守秘籍+", 420, 300, 100),
        ("投射秘籍", 420, 560, 100),
        ("摇摆专属饮料", 900, 300, 130),
        ("精力饮料", 900, 560, 30),
    ])
    return s


def cfg_of(s, **rules):
    cfg = copy.deepcopy(s._tuning().get("shop") or {})
    for k, v in rules.items():
        cfg.setdefault("rules", {}).setdefault(k, {}).update(v)
    return cfg


@case("收尾期：一次把名单排完（属性道具全要，精力药不要）")
def _():
    s = make(week="7", gold=1000)
    offers = s._shop_offers(s.items_now, None)
    plan = s._shop_plan_all(offers, cfg_of(s), 99)
    names = [o["name"] for o, _ in plan]
    assert names == ["防守秘籍+", "投射秘籍", "摇摆专属饮料"], names
    assert "精力饮料" not in names, names


@case("名单按钱递减：金币只够两件时不会排出第三件")
def _():
    s = make(week="7", gold=230)     # 100 + 130 = 230，正好两件
    offers = s._shop_offers(s.items_now, None)
    plan = s._shop_plan_all(offers, cfg_of(s), 99)
    assert len(plan) == 2, [o["name"] for o, _ in plan]


@case("买完布局变了：按 OCR 名字重新定位，点的是新坐标")
def _():
    s = make(week="7", gold=1000)
    offers = s._shop_offers(s.items_now, None)
    s.shop_plan_queue = [{"name": o["name"], "price": o["price"], "kind": o["kind"], "why": why}
                         for o, why in s._shop_plan_all(offers, cfg_of(s), 99)]
    # 第一件「防守秘籍+」在 (420,300)
    s._shop_buy_step()
    assert s.bought[0][0] == "防守秘籍+", s.bought
    assert (s.bought[0][1], s.bought[0][2]) == (420, 300), s.bought

    # 买掉之后整排上移：第二行那件跑到第一行的位置，(420,300) 现在换成别的商品
    s.items_now = shelf([
        ("投射秘籍", 420, 300, 100),          # 上移到第一行
        ("摇摆专属饮料", 900, 300, 130),
    ])
    s._shop_buy_step()
    assert s.bought[1][0] == "投射秘籍", s.bought
    assert (s.bought[1][1], s.bought[1][2]) == (420, 300), s.bought


@case("本屏没有名单里的东西 → 清空名单收工（不硬点）")
def _():
    s = make(week="7", gold=1000)
    s.shop_plan_queue = [{"name": "防守秘籍+", "price": 100, "kind": "stat", "why": "stat"}]
    s.items_now = shelf([("精力饮料", 900, 560, 30)])
    s._shop_buy_step()
    assert s.bought == [], s.bought
    assert s.shop_plan_queue == [], s.shop_plan_queue


@case("「精力饮料」和「精力饮料+」不能混为一谈（原名全等优先）")
def _():
    s = make(week="2", gold=500, stamina=20,
             items=shelf([("精力饮料+", 420, 300, 50), ("精力饮料", 900, 300, 30)]))
    offers = s._shop_offers(s.items_now, None)
    hit = s._shop_match(offers, "精力饮料")
    assert hit and hit["price"] == 30, hit
    hit2 = s._shop_match(offers, "精力饮料+")
    assert hit2 and hit2["price"] == 50, hit2


@case("2026-12-24 16:04：NPC 气泡碎片「一个神秘补余：」不当商品；真·神秘补给箱(0元)仍按 free 收")
def _():
    s = make(week="2", gold=300, stamina=80)
    items = shelf([("神秘补给箱", 420, 300, 0), ("精力饮料", 900, 560, 30)])
    # 气泡「再买1件我就送你一个神秘补给箱啦！」被 OCR 切出的碎片，附近恰好有 0
    items += [it("一个神秘补余：", 279, 443), it("0", 279, 480)]
    offers = s._shop_offers(items, None)
    names = [o["name"] for o in offers]
    assert "一个神秘补余：" not in names, names
    hit = [o for o in offers if o["name"] == "神秘补给箱"]
    assert hit and hit[0]["kind"] == "free", offers


@case("2026-12-24 15:52：点击前复核帧里目标位置变了 → 用复核帧的新坐标点（防点到别件）")
def _():
    s = make(week="7", gold=1000)
    frames = {
        "f1": shelf([("防守秘籍+", 420, 300, 100)]),
        "f2": shelf([("防守秘籍+", 500, 310, 100)]),     # 复核时卡片已被重排挪走
    }
    seq = ["f1", "f2", "f2"]
    state = {"i": 0}

    def _frame():
        v = seq[min(state["i"], len(seq) - 1)]
        state["i"] += 1
        return v
    s._frame = _frame
    s._texts = lambda frame=None: frames[frame] if frame in frames else s.items_now
    s.shop_plan_queue = [{"name": "防守秘籍+", "price": 100, "kind": "stat", "why": "stat"}]
    s._shop_buy_step()
    assert s.bought and (s.bought[0][1], s.bought[0][2]) == (500, 310), s.bought


@case("点击前复核帧里目标已经没了 → 本次不点，名单保留等下一步重扫")
def _():
    s = make(week="7", gold=1000)
    frames = {
        "f1": shelf([("防守秘籍+", 420, 300, 100)]),
        "f2": shelf([("精力饮料", 900, 560, 30)]),
    }
    seq = ["f1", "f2", "f2"]
    state = {"i": 0}

    def _frame():
        v = seq[min(state["i"], len(seq) - 1)]
        state["i"] += 1
        return v
    s._frame = _frame
    s._texts = lambda frame=None: frames[frame] if frame in frames else s.items_now
    s.shop_plan_queue = [{"name": "防守秘籍+", "price": 100, "kind": "stat", "why": "stat"}]
    s._shop_buy_step()
    assert s.bought == [], s.bought
    assert [q["name"] for q in s.shop_plan_queue] == ["防守秘籍+"], s.shop_plan_queue


def main():
    bad = 0
    for title, fn in CASES:
        print(f"[CASE] {title}")
        try:
            fn()
        except AssertionError as e:
            bad += 1
            print(f"    💥 {e}")
        else:
            print("    ✅")
    print(f"\n{len(CASES) - bad} passed, {bad} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
