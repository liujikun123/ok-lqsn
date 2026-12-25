# -*- coding: utf-8 -*-
"""周日出行：玩家 2026-12-24 纠正：
  「不是强制偏好，和之前公园子页模式一样：中间 = 少量精力+属性，右边 = 大量精力，
    要根据实际精力值规划。」

场景（第1周 周日，每日页只有「出行」）：
  第一屏：林中小屋(属性+) / 湖边步道(精力+) / 渔港食堂(零用钱+) / 商业街(随机增益+)
  → 选 湖边步道
  子页：  后山鹿道(零用钱+) / 雾湖泛舟(精力+30 属性+20) / 雪见便当(精力+90)
  → 缺口大(97) 选 雪见便当；缺口小(20) 选 雾湖泛舟（不溢出还带属性）；满精力也选 雾湖泛舟

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_sunday_trip.py
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Stub:
    TRIP_NAMES = AutoTask.TRIP_NAMES
    TRIP_FALLBACK = AutoTask.TRIP_FALLBACK
    PARK_FALLBACK = AutoTask.PARK_FALLBACK
    GAIN_KEYS = AutoTask.GAIN_KEYS
    SYMBOL_GAIN = AutoTask.SYMBOL_GAIN
    config = {"排除地点": "游戏厅,林中小屋"}

    _read_week = AutoTask._read_week
    _day_key = AutoTask._day_key
    _tuning = AutoTask._tuning
    _event_cfg = AutoTask._event_cfg
    _keywords = AutoTask._keywords
    _gain = AutoTask._gain
    _reward_key = AutoTask._reward_key
    _key_value = AutoTask._key_value
    _place_tag = AutoTask._place_tag
    _gap = AutoTask._gap
    _excluded_place = AutoTask._excluded_place
    _do_trip = AutoTask._do_trip

    def __init__(self, stamina=33):
        self.stamina = stamina
        self.stamina_max = 130
        self.logs = []
        self.picked = None
        self.trip_probe = False
        self.trip_probe_done = None
        self.trip_probe_back = 0
        self.trip_picked = False
        self.trip_back_tries = 0

    def log_info(self, msg):
        self.logs.append(str(msg))

    def log_warning(self, msg):
        self.logs.append("WARN " + str(msg))

    def _shot(self, frame, name):
        return "fake/" + name

    def _click_item(self, it, msg=""):
        self.picked = (it["t"], msg)
        return True

    def _find(self, items, words):
        return None

    def _leave_top_right(self, *a, **k):
        return True

    def _audit_save(self, *a, **k):
        pass


def it(t, cx, cy):
    return {"t": t, "cx": cx, "cy": cy, "b": (cx - 20, cy - 10, cx + 20, cy + 10)}


FRAME = np.zeros((900, 1600, 3), dtype=np.uint8)
HDR = [it("第1周", 97, 36)]

PAGE1 = HDR + [it("星期日", 226, 36), it("3 33/130", 420, 36),
               it("林中小屋", 665, 384), it("属性+", 644, 442),
               it("湖边步道", 1370, 511), it("精力+", 1388, 569),
               it("渔港食堂", 312, 700), it("零用钱+", 312, 758),
               it("商业街", 1000, 700), it("随机增益+", 1000, 758)]

# 子页：中间 雾湖泛舟 = 少量精力 + 属性（两行标签），右边 雪见便当 = 大量精力
PAGE2 = HDR + [it("星期日", 226, 36), it("3 33/130", 420, 36),
               it("后山鹿道", 400, 420), it("零用钱+", 400, 478),
               it("雾湖泛舟", 806, 527), it("精力+30", 806, 585), it("属性+20", 806, 623),
               it("雪见便当", 1300, 420), it("精力+90", 1300, 478)]

# 子页：便当只写「精力+」（没数字）也应按符号档位 30 处理 → 和中间比要看属性
PAGE2_SYM = HDR + [it("星期日", 226, 36), it("3 33/130", 420, 36),
                   it("后山鹿道", 400, 420), it("零用钱+", 400, 478),
                   it("雾湖泛舟", 806, 527), it("精力+30", 806, 585), it("属性+20", 806, 623),
                   it("雪见便当", 1300, 420), it("精力++", 1300, 478)]

# 周六同一屏（已探过笔记 → 走普通打分）
PAGE2_SAT = [it("第1周", 97, 36), it("星期六", 226, 36), it("3 33/130", 420, 36),
             it("后山鹿道", 400, 420), it("零用钱+", 400, 478),
             it("雾湖泛舟", 806, 527), it("精力+30", 806, 585), it("属性+20", 806, 623),
             it("雪见便当", 1300, 420), it("精力+90", 1300, 478)]

ok = True


def check(name, cond, extra=""):
    global ok
    print(f"{'PASS' if cond else 'FAIL'} {name} {extra}")
    ok &= bool(cond)


def run(items, stamina=33, sat_done=True):
    s = Stub(stamina=stamina)
    if sat_done:
        s.trip_probe_done = "1-6"
    s._do_trip(items, FRAME)
    return s


s = run(PAGE1)
check("周日第一屏 选湖边步道", s.picked and s.picked[0] == "湖边步道", str(s.picked))

# 2026-12-25 玩家：周日满精力 → 林中小屋（属性+，自动训练=拼图小游戏）已排除；
#   顶层 湖边步道 卡只写「精力+」满精力被截成 0 分，给属性档兜底 → 仍进子页选中间雾湖泛舟。
s = run(PAGE1, stamina=130)
check("满精力第一屏 仍选湖边步道(不去林中小屋)", s.picked and s.picked[0] == "湖边步道", str(s.picked))
check("排除地点日志含林中小屋", any("排除地点" in x and "林中小屋" in x for x in s.logs), str(s.logs[:3]))
check("满精力第一屏 湖边步道带兜底档(1,0,1,0)",
      any("湖边步道" in x and "档位(1, 0, 1, 0)" in x for x in s.logs), str(s.logs))

s = run(PAGE2, stamina=33)       # 缺口 97 → 便当 +90 吃满
check("缺口97 选雪见便当", s.picked and s.picked[0] == "雪见便当", str(s.picked))

s = run(PAGE2, stamina=105)      # 缺口 25 → 中间 30 就够，还能拿属性+20
check("缺口25 选雾湖泛舟(少量精力+属性)", s.picked and s.picked[0] == "雾湖泛舟", str(s.picked))

s = run(PAGE2, stamina=130)      # 满精力 → 精力档都不要，选带属性的中间项
check("满精力 选雾湖泛舟(属性)", s.picked and s.picked[0] == "雾湖泛舟", str(s.picked))

s = run(PAGE2_SYM, stamina=130)  # 满精力时符号档位不误选
check("满精力(符号档位) 不选便当", s.picked and s.picked[0] == "雾湖泛舟", str(s.picked))

s = run(PAGE2, stamina=60)       # 缺口 70 → 便当 90 能吃到 70，中间 30 吃不满 → 便当
check("缺口70 选雪见便当", s.picked and s.picked[0] == "雪见便当", str(s.picked))

s = run(PAGE2_SAT, stamina=33)   # 周六已探过：普通打分同样按缺口规划
check("周六子页 按缺口选雪见便当", s.picked and s.picked[0] == "雪见便当", str(s.picked))

sys.exit(0 if ok else 1)
