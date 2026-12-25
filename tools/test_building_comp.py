# -*- coding: utf-8 -*-
"""建筑等级补偿：温度计三行营地（球场/餐车/营舍）等级差的加权打分（离线）。

玩家 2026-12-24：餐车一直没升过级 → 数值相近时优先升最低级建筑，差距越大权重越大。
玩家 2026-12-25：相差 4 级强制选的规则不要了，只保留加权倾斜。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_building_comp.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402

CFG = {
    "thermo_weight": 3.0,
    "fail_weight": 1.0,
    "building_comp": {"enabled": True, "unit": 3.0},
}


class Stub:
    _score_gain = AutoTask._score_gain
    _lowest_building_inc = AutoTask._lowest_building_inc
    _building_comp_text = AutoTask._building_comp_text
    BLD_NAMES = AutoTask.BLD_NAMES

    def log_info(self, *a, **k):
        pass


ok = True


def check(name, cond, extra=""):
    global ok
    print(f"{'PASS' if cond else 'FAIL'} {name} {extra}")
    ok &= bool(cond)


s = Stub()
lv3 = {"球场": 4, "餐车": 1, "营舍": 2}      # 差 3 级
lv4 = {"球场": 5, "餐车": 1, "营舍": 3}      # 差 4 级

# 1) 差 3 级：餐车 +12（10 + 12×3 + 3×3 = 55）> 球场 +14（10 + 14×3 = 52）
car = {"row": {"t": "体能"}, "score": 0, "pct": 0, "levels": lv3,
       "by_bld": {"球场": 0, "餐车": 12, "营舍": 0}}
court = {"row": {"t": "投射"}, "score": 0, "pct": 0, "levels": lv3,
         "by_bld": {"球场": 14, "餐车": 0, "营舍": 0}}
for r in (car, court):
    r["score"] = s._score_gain(10, sum(r["by_bld"].values()), 0, CFG, by_bld=r["by_bld"],
                               levels=r["levels"])
check("差3级 补偿后 餐车项 55 / 球场项 52", car["score"] == 55.0 and court["score"] == 52.0,
      f"{car['score']} / {court['score']}")

# 2) 差 4 级：不再强制，只按加权打分
car4 = {"row": {"t": "体能"}, "score": 50, "pct": 0, "levels": lv4,
        "by_bld": {"球场": 0, "餐车": 12, "营舍": 0}}
court4 = {"row": {"t": "投射"}, "score": 60, "pct": 0, "levels": lv4,
          "by_bld": {"球场": 14, "餐车": 0, "营舍": 0}}
check("差4级 不再有强制选最低级建筑的方法",
      not hasattr(AutoTask, "_force_lowest_building"))
check("差4级 餐车项加权 = 10+12×3+4×3 = 58",
      s._score_gain(10, 12, 0, CFG, by_bld=car4["by_bld"], levels=lv4) == 58.0)
check("差4级 比分仍由加权后的得分决定（60 > 50）",
      sorted([car4, court4], key=lambda d: -d["score"])[0] is court4)

# 3) 等级没读全 → 不补偿
lv_part = {"球场": 5, "餐车": 1}
no = {"row": {"t": "体能"}, "score": 50, "pct": 0, "levels": lv_part,
      "by_bld": {"球场": 0, "餐车": 12, "营舍": 0}}
check("等级读不全 无补偿", s._score_gain(10, 0, 0, CFG, by_bld=no["by_bld"],
                                   levels=lv_part) == 10.0)

# 4) 旧配置不传 by_bld/levels → 行为不变
check("不传 by_bld/levels → 与原打分一致",
      s._score_gain(10, 12, 0, CFG) == 10.0 + 12 * 3.0)
off = dict(CFG, building_comp={"enabled": False, "unit": 3.0})
check("关闭补偿 → 不加分", s._score_gain(10, 12, 0, off, by_bld=car["by_bld"],
                                   levels=lv3) == 46.0)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
