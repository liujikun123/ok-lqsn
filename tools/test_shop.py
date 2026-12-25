# -*- coding: utf-8 -*-
"""商店白名单离线自测（不需要游戏在跑）。

用实机商店截图 OCR 出来的真实布局做样本：
  每行 3 张卡 —— 名字在上（可带 +/++），价格是**纯数字**在名字下方，
  再下面是「剩余:N」；顶部「上新时间 7天后」，底部 tab「比赛/商店/能力详情」。
跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_shop.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Box:
    def __init__(self, h=30):
        self.height = h


class Stub:
    stamina = 80
    last_equip_count = 0
    shop_has_stamina = None
    gold = 500          # 顶栏金币，留底逻辑需要；500 表示钱够，不影响原选货用例
    weekday = None      # 1~7（周一到周日），周六买精力药有特例

    def log_info(self, m):
        print(f"    info | {m}")

    def log_warning(self, m):
        print(f"    warn | {m}")

    def _tuning(self):
        import yaml
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "config", "strategy.yaml"), encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("tuning", {}) or {}


def it(t, x, y, h=30):
    return {"t": t, "cx": x, "cy": y, "b": Box(h)}


def shelf(goods, tab=True):
    """goods = [(名字, x, y, 价格)]，价格 None 表示 OCR 没读到。"""
    items = [it("上新时间 7天后", 300, 200)]
    if tab:
        items += [it("比赛", 700, 1030), it("商店", 960, 1030), it("能力详情", 1220, 1030)]
    # 布局按实机 1920x1080 截图逐字量出来的间距：
    #   名字 y → 「剩余：1」y+79 → 价格 y+124（价格在剩余下面约 43px）
    for name, x, y, price in goods:
        items.append(it(name, x, y))
        items.append(it("剩余：1", x, y + 79))
        if price is not None:
            items.append(it(str(price), x, y + 124))
    return items


CASES = []


def case(title):
    def deco(fn):
        CASES.append((title, fn))
        return fn
    return deco


SHOP = Stub()
SHOP._shop_kind = __import__("importlib").import_module("src.tasks.AutoTask").AutoTask._shop_kind
from src.tasks.AutoTask import AutoTask  # noqa: E402

for m in ("_shop_kind", "_shop_price", "_shop_offers", "_shop_plan",
          "_shop_core", "_shop_name_bad", "_shop_on_shelf", "_shop_sold_out"):
    setattr(Stub, m, getattr(AutoTask, m))
Stub.SHOP_CATS = AutoTask.SHOP_CATS
Stub.SHOP_NON_ITEM = AutoTask.SHOP_NON_ITEM
Stub.SHOP_BAD_PUNCT = AutoTask.SHOP_BAD_PUNCT
Stub.GOLD_KEEP = AutoTask.GOLD_KEEP


import copy


def plan(goods, stamina=80, equip=0, gold=500, enable=None, notes=False, weekday=None,
         bought=None, week=None):
    """enable: 要临时打开的白名单类别（如 ['stat','crit']）；notes: 本轮笔记已拿到；
    weekday: 1~7（周一到周日），不传就是读不到星期几；
    week: 第几周（收尾期/第 7 周起才开始买属性道具）；
    bought: 本次进店已经买过的类别（如 {'stamina'}），用来验「只买一件」。"""
    Stub.stamina = stamina
    Stub.last_equip_count = equip
    Stub.gold = gold
    Stub.notes_done = notes
    Stub.weekday = weekday
    Stub.shop_week = str(week) if week is not None else None
    Stub.shop_tried_names = {}
    Stub.shop_bought_cats = set(bought or ())
    s = Stub()
    cfg = copy.deepcopy(s._tuning().get("shop") or {})
    for cat in (enable or []):
        (cfg.setdefault("rules", {}).setdefault(cat, {}))["enabled"] = True
    offers = s._shop_offers(shelf(goods), None)
    o, why = s._shop_plan(offers, cfg)
    return (o["name"] if o else None), why, offers


@case("0 元馈赠必买（哪怕精力满）")
def _():
    name, why, offers = plan([
        ("老板的馈赠+", 420, 420, 0),
        ("特训牛奶", 900, 420, 50),
    ], stamina=130)
    assert name == "老板的馈赠+", (name, offers)
    assert len(offers) == 2, offers


@case("没馈赠时：精力低 → 买 50 元以下的精力饮料")
def _():
    name, _, _ = plan([
        ("怪味饮料+", 420, 420, 40),
        ("特训牛奶", 900, 420, 50),
    ], stamina=30)
    assert name == "怪味饮料+", name


@case("精力够（>=50）→ 牛奶和饮料都不买（都是精力低了再买）")
def _():
    name, why, _ = plan([
        ("怪味饮料+", 420, 420, 40),
        ("特训牛奶", 900, 420, 50),
    ], stamina=80)
    assert name is None, (name, why)


@case("精力饮料 130 元 > 上限 50 → 跳过（wiki：只买 50 以下）")
def _():
    name, why, _ = plan([
        ("特调专属饮料", 420, 420, 130),
    ], stamina=20)
    assert name is None, (name, why)


@case("器材暴击：上一场没器材 → 不买")
def _():
    name, why, _ = plan([("器材暴击符", 420, 420, 90)], stamina=10, equip=0)
    assert name is None, (name, why)


@case("器材暴击：玩家 2026-12-25 明确不买了（哪怕显式开启、有器材）")
def _():
    name, why, _ = plan([("器材暴击符", 420, 420, 90)], stamina=10, equip=2, enable=["crit"])
    assert name is None, (name, why)


@case("价格是纯数字也能读到（不是只认「N元」）")
def _():
    s = Stub()
    items = shelf([("投射秘籍", 420, 420, 60)])
    offers = s._shop_offers(items, None)
    assert offers[0]["price"] == 60, offers


@case("「剩余:N」「上新时间」「tab」不会被当商品")
def _():
    s = Stub()
    offers = s._shop_offers(shelf([("投射秘籍", 420, 420, 60)]), None)
    names = [o["name"] for o in offers]
    assert names == ["投射秘籍"], names


@case("认不出的杂项不买")
def _():
    name, why, offers = plan([("白色杂项", 420, 420, 20)])
    assert name is None and not offers, (name, offers)


@case("属性秘籍 60 元 → 收尾期（第 7 周）能买")
def _():
    name, _, _ = plan([("弹跳秘籍", 420, 420, 60)], enable=["stat"], week=7)
    assert name == "弹跳秘籍", name


@case("第 6 周前属性秘籍不买（第 1 周第一天 100 元只剩 90 的教训）")
def _():
    name, why, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=500, enable=["stat"], week=1)
    assert name is None, (name, why)


@case("2026-12-25：属性秘籍从第 6 周起可以买（不用手动 enable，走规则限价）")
def _():
    name, _, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=500, week=6)
    assert name == "弹跳秘籍", name


@case("第 6 周起不限价：100 元秘籍+ 也买（80 上限取消）")
def _():
    name, why, _ = plan([("弹跳秘籍+", 420, 420, 100)], gold=500, week=6)
    assert name == "弹跳秘籍+", (name, why)


@case("第 6 周起不留底：金币 130 买 60 秘籍剩 70 也买（120 留底取消）")
def _():
    name, why, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=130, week=6)
    assert name == "弹跳秘籍", (name, why)


@case("教科书也是第 6 周起可以买（第 5 周仍不买）")
def _():
    name, _, _ = plan([("体能教科书", 420, 420, 100)], gold=500, week=6)
    assert name == "体能教科书", name
    n6, why6, _ = plan([("体能教科书", 420, 420, 100)], gold=500, week=5)
    assert n6 is None, (n6, why6)


@case("三明治 / 补给箱（随机刷出）看到就买：早期、金币 0、价格读不到也买")
def _():
    n1, _, _ = plan([("三明治", 420, 420, 50)], gold=0, week=2, stamina=80)
    assert n1 == "三明治", n1
    n2, _, _ = plan([("神秘补给箱", 420, 420, 99)], gold=0, week=2, stamina=80)
    assert n2 == "神秘补给箱", n2
    n3, _, _ = plan([("三明治", 420, 420, None)], gold=0, week=3, stamina=80)
    assert n3 == "三明治", n3


@case("第 5 周属性秘籍仍不买（阈值是第 6 周）")
def _():
    name, why, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=500, week=5)
    assert name is None, (name, why)


@case("收尾期不留底：金币 130 买 60 秘籍剩 70 也买")
def _():
    name, _, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=130, week=7)
    assert name == "弹跳秘籍", name


@case("收尾期不卡 max_price：100 元秘籍也买")
def _():
    name, _, _ = plan([("弹跳秘籍+", 420, 420, 100)], gold=300, week=7)
    assert name == "弹跳秘籍+", name


@case("2026-12-25：教科书第 6 周起可买，收尾期也照买")
def _():
    name, why, _ = plan([("体能教科书", 420, 420, 100)], gold=300, week=7)
    assert name == "体能教科书", (name, why)


@case("收尾期不买护符（表情一致加成，不加属性）")
def _():
    name, why, _ = plan([("表情提升护符", 420, 420, 80)], gold=300, week=7)
    assert name is None, (name, why)


@case("收尾期不买「精力上限+」（加的是精力条，不是属性）")
def _():
    name, why, _ = plan([("精力上限+", 420, 420, 60)], gold=300, week=7)
    assert name is None, (name, why)


@case("收尾期不买精力药（哪怕精力见底也不在清钱清单里）")
def _():
    name, why, _ = plan([("怪味饮料+", 420, 420, 40)], gold=300, week=7, stamina=80)
    assert name is None, (name, why)


@case("收尾期买摇摆专属饮料（推荐属性 +25~35，算加属性）")
def _():
    name, _, _ = plan([("摇摆专属饮料", 420, 420, 60)], gold=300, week=7)
    assert name == "摇摆专属饮料", name


@case("价格超出上限的课本不买")
def _():
    name, why, _ = plan([("投射秘籍", 420, 420, 200)], enable=["book"])
    assert name is None, (name, why)


# --- 玩家 2026-11-23 16:25：留 120 给笔记 + 默认不买秘籍类 ---

@case("默认规则下：属性秘籍不买（玩家16:25质问为何买秘籍）")
def _():
    name, why, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=500)
    assert name is None, (name, why, "stat 默认 on:false")


@case("金币 155：第 7 周前买 60 元秘籍会剩 95<120 → 不买（哪怕显式开启 stat）")
def _():
    name, why, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=155, enable=["stat"], week=3)
    assert name is None, (name, why)


@case("金币 200：买 60 元秘籍剩 140≥120 → 可以买（显式开启 stat，第 7 周）")
def _():
    name, _, _ = plan([("弹跳秘籍", 420, 420, 60)], gold=200, enable=["stat"], week=7)
    assert name == "弹跳秘籍", name


@case("留底不拦 0 元馈赠：金币 0 也白拿")
def _():
    name, _, _ = plan([("老板的馈赠+", 420, 420, 0)], gold=0)
    assert name == "老板的馈赠+", name


@case("摇摆专属饮料 130 元 → 买（跟精力饮料区分开）")
def _():
    name, why, offers = plan([("摇摆专属饮料++", 420, 420, 130)], stamina=130)
    assert name == "摇摆专属饮料++", (name, why, [(o["name"], o["kind"]) for o in offers])
    assert [o["kind"] for o in offers] == ["sway"], offers


@case("摇摆专属饮料 40 元（低档）也能买")
def _():
    name, _, _ = plan([("摇摆专属饮料", 420, 420, 40)], stamina=130)
    assert name == "摇摆专属饮料", name


@case("金币 200 买 130 摇摆 → 剩 70 < 120，不买")
def _():
    name, why, _ = plan([("摇摆专属饮料++", 420, 420, 130)], stamina=130, gold=200)
    assert name is None, (name, why)


@case("笔记已拿到 → 不留 120，金币 130 正好能买摇摆")
def _():
    name, why, _ = plan([("摇摆专属饮料++", 420, 420, 130)], stamina=130, gold=130, notes=True)
    assert name == "摇摆专属饮料++", (name, why)


@case("器材手册 100 元 → 买")
def _():
    name, _, offers = plan([("器材手册+", 420, 420, 100)], stamina=130)
    assert name == "器材手册+", (name, [(o["name"], o["kind"]) for o in offers])


@case("器材手册 100 元、金币 200 → 剩 100 < 120，不买")
def _():
    name, why, _ = plan([("器材手册+", 420, 420, 100)], stamina=130, gold=200)
    assert name is None, (name, why)


@case("金币读不到(None)：付费项不买，0元仍买")
def _():
    name, why, _ = plan([("特训牛奶", 900, 420, 50)], stamina=30, gold=None)
    assert name is None, (name, why)
    s = Stub(); s.gold = None
    cfg = s._tuning().get("shop") or {}
    offers = s._shop_offers(shelf([("老板的馈赠+", 420, 420, 0)]), None)
    o, _ = s._shop_plan(offers, cfg)
    assert o and o["name"] == "老板的馈赠+", offers


# --- 玩家 2026-11-27：牛奶也是精力低了才买；周六不囤精力药；看买完的金币 ---

@case("精力 45 < 50 → 买特训牛奶（不再是精力充裕也买）")
def _():
    name, why, _ = plan([("特训牛奶", 900, 420, 50)], stamina=45)
    assert name == "特训牛奶", (name, why)


@case("精力 50 = 门槛 → 不买牛奶（要用「低于」）")
def _():
    name, why, _ = plan([("特训牛奶", 900, 420, 50)], stamina=50)
    assert name is None, (name, why)


@case("周六 精力 20 ≥10 → 饮料和牛奶都不买（明天公园能补）")
def _():
    name, why, _ = plan([
        ("怪味饮料+", 420, 420, 40),
        ("特训牛奶", 900, 420, 50),
    ], stamina=20, weekday=6)
    assert name is None, (name, why)


@case("周六 精力 5 <10（见底）→ 可以买精力饮料")
def _():
    name, why, _ = plan([("怪味饮料+", 420, 420, 40)], stamina=5, weekday=6)
    assert name == "怪味饮料+", (name, why)


@case("周六 5→买过一瓶后顶栏还显示 5 → 不再买第二瓶（2026-11-28 实跑：7 买成 47 还接着买）")
def _():
    name, why, _ = plan([
        ("怪味饮料+", 420, 420, 40),
        ("精力饮料", 900, 420, 30),
    ], stamina=5, weekday=6, bought={"stamina"})
    assert name is None, (name, why)


@case("周六 精力 20：不买精力药，但摇摆专属饮料照买（不是整店不进）")
def _():
    name, _, _ = plan([
        ("怪味饮料+", 420, 420, 40),
        ("摇摆专属饮料++", 900, 420, 130),
    ], stamina=20, weekday=6)
    assert name == "摇摆专属饮料++", name


@case("紧急档也要看买完的金币：精力 30、饮料 30 元、金币 140 → 剩 110 <120 不买")
def _():
    name, why, _ = plan([("怪味饮料+", 420, 420, 30)], stamina=30, gold=140)
    assert name is None, (name, why)


@case("紧急档：金币 150 买 30 元饮料剩 120 = 留底 → 买")
def _():
    name, why, _ = plan([("怪味饮料+", 420, 420, 30)], stamina=30, gold=150)
    assert name == "怪味饮料+", (name, why)


def main():
    ok = fail = 0
    for title, fn in CASES:
        print(f"[CASE] {title}")
        try:
            fn()
            print("    ✅")
            ok += 1
        except AssertionError as e:
            print(f"    ❌ {e}")
            fail += 1
    print(f"\n{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
