"""回归测试：页面卡死时必须在有限步内停机，不再无限重试。

2026-12-19 实跑事故：确认编队页开训按钮无响应，脚本空点 2394 步、卡 1h13m。
根因：通用推进器推不动时返回 True，主循环就 same_count=0+continue，
      每 15 步重来一次，永远走不到停机分支。
修复：同一页累计卡住 N 轮（_stuck_rounds）就硬停机；确认编队页第 1 轮先试
      点 X 退出重走。本测试用桩跑真实 _run_loop，验证有限步内停机。

用法：
  ../ok-bsg/.venv/Scripts/python.exe tools/test_stuck_limit.py
"""
import sys
import types
import importlib.util

sys.path.insert(0, ".")
spec = importlib.util.spec_from_file_location("at_local", "src/tasks/AutoTask.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
AutoTask = mod.AutoTask

import numpy as np

FRAME = np.zeros((900, 1600, 3), dtype=np.uint8)


def make_task(page):
    """构造一个最小任务实例：所有外部依赖打桩，只有 _run_loop 的卡死逻辑是真的。"""
    t = AutoTask.__new__(AutoTask)
    t.max_rounds = 1
    t.rounds_done = 0
    t.logs = []
    # 主循环日志/读资源用到的属性
    t.stamina, t.stamina_max = 94, 130
    t.out_focus, t.out_focus_max = 30, 150
    t.weekday = 1
    t.unknown_texts = []
    t.transition_warns = []
    t.unknown_count = 0
    t.item_checked = False
    t.wheel_spun = False
    t.wheel_waits = 0
    t.shop_picked = False
    t._shop_step = "pick"
    t._shop_try = 0
    t._unknown_prev_frame = None
    t._unknown_waits = 0
    t.stock_tries = 0
    t.stock_picked = False
    t.choice_idx = 0
    t.slots_autofill = 0
    t.slots_empty = 0
    t.slots_checked_page = None
    t.confirm_gray = 0
    t._last_page_hint = None
    t._advance_fails = 0

    def log(level, msg, *a, **k):
        t.logs.append(msg)

    t.log_info = lambda m, *a, **k: log("info", m)
    t.log_warning = lambda m, *a, **k: log("warn", m)
    t.log_error = lambda m, *a, **k: log("error", m)
    t.log_debug = lambda m, *a, **k: None
    t.sleep = lambda *a, **k: None
    t._ensure_foreground = lambda: True
    t._force_visible = lambda: True
    t._frame = lambda *a, **k: FRAME
    t._texts = lambda frame: [{"t": "确认编队", "cx": 800, "cy": 450, "b": None}]
    t._classify = lambda items, frame: page
    t._read_stamina = lambda *a, **k: None
    t._read_gold = lambda *a, **k: None
    t._read_week = lambda items: (1, 1)
    t._check_transition = lambda *a, **k: None
    t._event_cards = lambda *a, **k: []
    t._save_state = lambda *a, **k: None
    t._shot = lambda *a, **k: "shot.png"
    t._print_summary = lambda: None
    t._clear_state = lambda: None
    t._click_close_x = lambda frame: t.logs.append("[桩] 点X退出编队页")
    t._advance_generic = lambda items, frame, page: True   # 最坏情况：永远"重试成功"
    t._tool_detector = None
    t._tuning = lambda: {}

    # 页面处理桩：开训点了没反应，返回 True 让循环继续
    t._do_confirm_team = lambda items, frame: True
    t._do_unknown = lambda items, frame: True
    t._do_next = lambda *a, **k: (lambda items, frame: True)
    t._do_story = lambda items, frame: True
    t._do_choice = lambda items, frame: True
    t._do_event = lambda items, frame, opts: True
    t._yellow_options = lambda frame, items: []

    t.EVENT_CORRECT_PAGES = ()
    t.ADVANCE_WORDS = ()
    return t


def run(page, max_steps=500):
    t = make_task(page)
    t._run_loop(max_steps=max_steps, wait=0.0, max_rounds=1)
    return t


def main():
    ok = True

    # 场景1：确认编队页永远不变 → 第1轮点X退出，最多3轮后停机，步数必须 << 2394
    t = run("确认编队")
    stop = [m for m in t.logs if "停机" in m or "停下看看" in m]
    clicked_x = any("点X退出编队页" in m for m in t.logs)
    print(f"[确认编队卡死] 停机={bool(stop)} 点X重试={clicked_x} 日志数={len(t.logs)}")
    if stop:
        print("  停机日志:", stop[-1])
    if not stop:
        print("  FAIL 没有停机（无限重试）")
        ok = False
    if not clicked_x:
        print("  FAIL 没有尝试点X退出重走")
        ok = False
    # 关键：不能空转几百步。3轮×15步 + 推进器 ≈ 50~70 步
    steps = [int(m.split("第 ")[1].split(" 步")[0]) for m in t.logs if "第 " in m and " 步 |" in m]
    if steps and max(steps) > 120:
        print(f"  FAIL 空转了 {max(steps)} 步，超过 120 步上限")
        ok = False
    else:
        print(f"  最大步数={max(steps) if steps else '?'}（应远小于 2394）")

    # 场景2：普通已知页卡死 → 也要在有限步内停机，且不点X
    t2 = run("每日")
    stop2 = [m for m in t2.logs if "停机" in m or "停下看看" in m]
    x2 = any("点X退出编队页" in m for m in t2.logs)
    print(f"[每日页卡死] 停机={bool(stop2)} 误点X={x2}")
    if not stop2:
        print("  FAIL 没有停机")
        ok = False
    if x2:
        print("  FAIL 非确认编队页误触发点X")
        ok = False

    print("\n结果:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
