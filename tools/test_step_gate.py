# -*- coding: utf-8 -*-
"""步进模式闸门离线测试（不碰游戏、不点鼠标）。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_step_gate.py
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask, StepStopRequested  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TDIR = os.path.join(ROOT, "logs", "_step_test")


class Box:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.width, self.height = x, y, w, h


class Stub:
    _step_on = AutoTask._step_on
    _step_gate = AutoTask._step_gate
    _item_landing = AutoTask._item_landing

    def __init__(self):
        self.logs = []

    def _step_dir(self):
        return TDIR

    def log_info(self, m):
        self.logs.append(m)

    def log_warning(self, m):
        self.logs.append("WARN " + m)


ITEMS = [
    {"t": "湖边步道", "cx": 1370, "cy": 511, "b": Box(1330, 500, 80, 22)},
    {"t": "雾湖泛舟", "cx": 806, "cy": 527, "b": Box(766, 516, 80, 22)},
    {"t": "雪见便当", "cx": 1300, "cy": 420, "b": Box(1260, 409, 80, 22)},
]

ok = True


def check(name, cond, extra=""):
    global ok
    print(f"{'PASS' if cond else 'FAIL'} {name} {extra}")
    ok &= bool(cond)


def reset():
    os.makedirs(TDIR, exist_ok=True)
    for f in ("ON", "request.json", "response.json", "request.json.tmp", "response.json.tmp"):
        p = os.path.join(TDIR, f)
        if os.path.exists(p):
            os.remove(p)


def start_gate(s, x=1370, y=511):
    out = {}

    def w():
        try:
            out["ret"] = s._step_gate(x, y)
        except BaseException as e:  # noqa: BLE001
            out["exc"] = e
    t = threading.Thread(target=w, daemon=True)
    t.start()
    return t, out


def wait_req(seq_want=1, timeout=5.0):
    p = os.path.join(TDIR, "request.json")
    dl = time.time() + timeout
    while time.time() < dl:
        try:
            with open(p, encoding="utf-8") as f:
                r = json.load(f)
            if int(r.get("seq") or 0) == seq_want:
                return r
        except Exception:
            pass
        time.sleep(0.05)
    return None


def respond(seq, **kw):
    p = os.path.join(TDIR, "response.json")
    d = {"seq": seq}
    d.update(kw)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, p)


# 1) 开关 ON + approve → 原坐标
reset()
open(os.path.join(TDIR, "ON"), "w").close()
s = Stub()
s._step_ctx = {"step": 7, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
r = wait_req(1)
check("写出 request.json", r is not None and r.get("page") == "出行" and r.get("step") == 7)
check("request 含全部 OCR 项", r and len(r.get("items") or []) == 3)
check("request 标出计划点击的最近文字", r and (r.get("target") or {}).get("t") == "湖边步道")
respond(1, action="approve")
t.join(3)
check("approve → 返回原坐标", out.get("ret") == (1370.0, 511.0), str(out.get("ret")))

# 2) pick index → 改点该文字（box 中心）
reset(); open(os.path.join(TDIR, "ON"), "w").close()
s = Stub(); s._step_ctx = {"step": 8, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
r = wait_req(1)
respond(1, action="pick", index=2)
t.join(3)
check("pick index=2 → 雪见便当 box 中心", out.get("ret") == (1300.0, 420.0), str(out.get("ret")))

# 3) pick text
reset(); open(os.path.join(TDIR, "ON"), "w").close()
s = Stub(); s._step_ctx = {"step": 9, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
wait_req(1)
respond(1, action="pick", text="雾湖")
t.join(3)
check("pick text=雾湖 → 雾湖泛舟", out.get("ret") == (806.0, 527.0), str(out.get("ret")))

# 4) skip → None
reset(); open(os.path.join(TDIR, "ON"), "w").close()
s = Stub(); s._step_ctx = {"step": 10, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
wait_req(1)
respond(1, action="skip")
t.join(3)
check("skip → 返回 None（不点）", out.get("ret", "X") is None and "exc" not in out, str(out))

# 5) xy → 自定义坐标
reset(); open(os.path.join(TDIR, "ON"), "w").close()
s = Stub(); s._step_ctx = {"step": 11, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
wait_req(1)
respond(1, action="xy", x=640, y=360)
t.join(3)
check("xy → 返回自定义坐标", out.get("ret") == (640.0, 360.0), str(out.get("ret")))

# 6) stop → 抛 StepStopRequested
reset(); open(os.path.join(TDIR, "ON"), "w").close()
s = Stub(); s._step_ctx = {"step": 12, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
wait_req(1)
respond(1, action="stop")
t.join(3)
check("stop → 抛 StepStopRequested", isinstance(out.get("exc"), StepStopRequested), str(out.get("exc")))

# 7) 等确认期间把 ON 删掉 → 自动放行
reset(); open(os.path.join(TDIR, "ON"), "w").close()
s = Stub(); s._step_ctx = {"step": 13, "page": "出行", "items": ITEMS, "frame": None}
t, out = start_gate(s, 1370, 511)
wait_req(1)
os.remove(os.path.join(TDIR, "ON"))
t.join(3)
check("等待中关闭开关 → 放行原坐标", out.get("ret") == (1370.0, 511.0), str(out.get("ret")))

# 8) 开关 OFF → _step_on False
s = Stub()
check("开关关闭时 _step_on=False", s._step_on() is False)

reset()
try:
    os.rmdir(TDIR)
except OSError:
    pass
sys.exit(0 if ok else 1)
