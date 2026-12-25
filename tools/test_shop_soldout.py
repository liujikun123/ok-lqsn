# -*- coding: utf-8 -*-
"""商店货架三项修复自测（离线，数据取自 2026-12-25 实跑 frame_0569 / frame_0642 的 OCR 结果）。

1. 已售罄（「已售罄」/「剩余：0」）的卡不再排进名单（之前点开详情停在上一件，空转十几步）；
2. 右侧详情面板的文字（「精力+45」「精力饮料+」）不算货架商品；
3. 价格锚点不跨行：第一行卡片「剩余」被 OCR 拆丢时，不能拿下一行 0 元馈赠的价格当自己的
   （之前把 70 元的「精力饮料++」读成 0 元 free）。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_shop_soldout.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, h=35):
        self.height = h


class F:
    shape = (900, 1600, 3)


class Stub:
    _shop_kind = AutoTask._shop_kind
    _shop_price = AutoTask._shop_price
    _shop_offers = AutoTask._shop_offers
    _shop_on_shelf = AutoTask._shop_on_shelf
    _shop_sold_out = AutoTask._shop_sold_out
    _shop_name_bad = AutoTask._shop_name_bad
    _shop_zero_names = AutoTask._shop_zero_names
    _shop_day_key = AutoTask._shop_day_key
    _shop_day_same = AutoTask._shop_day_same
    SHOP_CATS = AutoTask.SHOP_CATS
    SHOP_NON_ITEM = AutoTask.SHOP_NON_ITEM
    SHOP_BAD_PUNCT = AutoTask.SHOP_BAD_PUNCT

    def _read_week(self, items):
        return (None, None)


def it(t, x, y, h=35):
    return {"t": t, "cx": x, "cy": y, "b": Box(h)}


def _frame_0569():
    """第6周周五：第二行的神秘补给箱/老板的馈赠+ 已售罄。"""
    return [
        it("第6周", 95, 35), it("星期五", 227, 35), it("商店", 273, 139),
        it("精力饮料+", 356, 260), it("偶然饮料", 570, 260), it("弹跳秘籍", 784, 260),
        it("1", 387, 414), it("剩余：2", 569, 414), it("剩余：1", 782, 414),
        it("30", 586, 450), it("60", 805, 452),
        it("意识秘籍", 356, 510), it("神秘补给箱", 570, 510), it("老板的馈赠+", 785, 509),
        it("剩余：2", 356, 666), it("剩余：0", 571, 666), it("剩余：0", 785, 665),
        it("60", 374, 702), it("已售罄", 575, 703), it("已售罄", 789, 702),
        # 右侧详情面板
        it("精力饮料+", 1280, 247), it("精力+45", 1267, 522), it("50", 1291, 732),
    ]


def _frame_0642():
    """第7周周一：第一行精力饮料++ 的「剩余」被 NPC 气泡打断，下一行老板的馈赠 0 元。"""
    return [
        it("第7周", 97, 36), it("星期一", 225, 36),
        it("精力饮料++", 356, 259), it("牧场牛奶", 571, 259), it("全能饮料+", 785, 260),
        it("1", 385, 413), it("剩余：1", 569, 415), it("剩余：2", 785, 414),
        it("70", 377, 450), it("70", 588, 451), it("110", 805, 450),
        it("老板的馈赠", 356, 510), it("特训牛奶", 569, 510), it("运控秘籍", 784, 510),
        it("剩余：1", 355, 666), it("剩余：1", 570, 665), it("剩余：2", 784, 666),
        it("0", 376, 701), it("50", 587, 702), it("60", 801, 702),
        it("精力饮料++", 1279, 247), it("精力+70", 1267, 522), it("70", 1277, 731),
    ]


def main():
    s = Stub()
    # ---- 1: 已售罄剔除 ----
    offs = s._shop_offers(_frame_0569(), F())
    names = [o["name"] for o in offs]
    assert "神秘补给箱" not in names, f"已售罄的补给箱不该进名单: {names}"
    assert "老板的馈赠+" not in names, f"已售罄的馈赠+不该进名单: {names}"
    assert "意识秘籍" in names and "弹跳秘籍" in names, f"正常商品被误杀: {names}"
    print("[CASE] 已售罄（已售罄/剩余：0）不进名单 ✅")

    # ---- 2: 右侧详情面板不算货架 ----
    assert not any(o["item"]["cx"] > 960 for o in offs), f"右侧面板混进来了: {names}"
    print("[CASE] 右侧详情面板的文字不算货架商品 ✅")

    # ---- 3: 价格锚点不跨行 ----
    offs = s._shop_offers(_frame_0642(), F())
    d = {o["name"]: o for o in offs}
    assert d["精力饮料++"]["price"] == 70, f"精力饮料++ 应为 70: {d['精力饮料++']}"
    assert d["老板的馈赠"]["price"] == 0 and d["老板的馈赠"]["kind"] == "free"
    assert d["牧场牛奶"]["price"] == 70 and d["运控秘籍"]["price"] == 60
    print("[CASE] 价格锚点不跨行（70 元饮料不再读成 0 元 free）✅")

    # ---- 4: 账单日键对不上（转场帧星期丢失） ----
    assert s._shop_day_same("6-7", "6-?") is True
    assert s._shop_day_same("7-?", "7-?") is True
    assert s._shop_day_same("7-?", "7-2") is False, "账上是 ?，当前读到明确星期 → 不能算同一天"
    assert s._shop_day_same("7-2", "7-3") is False
    assert s._shop_day_same("6-?", "7-?") is False
    print("[CASE] 商店记账键同天判定（星期读不到时同周算同一天）✅")

    print("\nall passed")


if __name__ == "__main__":
    main()
