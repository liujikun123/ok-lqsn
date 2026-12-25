# -*- coding: utf-8 -*-
"""步进模式「自动放行 + 关键页停下」辅助。

用途：步进开着跑一轮时，常规页面（确认编队/训练项/训练结果/点击继续…）自动按计划
approve，遇到要人工核对的页面（每日页、出行、扭蛋、商店、选项、未知…）停下来把
请求和 OCR 打出来，等人用 stepctl.py ok / pick / xy 决定。

用法：
    python tools/step_auto.py            # 从当前 seq 往后跑，遇到关键页停
    python tools/step_auto.py --after 12 # 只处理 seq > 12 的请求
    python tools/step_auto.py --idle 90  # 90s 没新请求就退出（默认 120）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STEP = os.path.join(ROOT, ".state", "step")
REQ = os.path.join(STEP, "request.json")
RESP = os.path.join(STEP, "response.json")

# 常规页面：机器直接放行（这些点错了也基本能看出来，但风险很低）
ROUTINE = {
    "确认编队", "训练项页", "训练确认", "训练结果", "点击继续", "训练结束",
    "本周总结", "训练评分", "剧情事件", "目标达成", "训练剧本", "训练提议",
    "开始训练确认", "恭喜获得", "结算", "行程结果",
}
# OCR 里出现这些词就停下来（哪怕页面名是常规页）
STOP_WORDS = ("商店", "扭蛋", "步行街", "商业街", "湖边步道", "雪见", "便当",
              "休息", "林中小屋", "渔港食堂", "后山鹿道", "雾湖泛舟")


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_resp(seq: int, action: str) -> None:
    data = {"seq": seq, "action": action, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = RESP + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, RESP)


def show_detail(r) -> None:
    print(f"seq={r.get('seq')} 第 {r.get('step')} 步 页面「{r.get('page')}」 "
          f"计划点击 ({r.get('x')},{r.get('y')}) ≈「{(r.get('target') or {}).get('t', '?')}」")
    print(f"截图：{r.get('shot')}")
    items = r.get("items") or []
    for it in items:
        print(f"  [{it.get('i'):>2}] 「{it.get('t')}」 @({it.get('cx')},{it.get('cy')})")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--after", type=int, default=None)
    ap.add_argument("--idle", type=float, default=120.0)
    ap.add_argument("--max", type=int, default=60)
    args = ap.parse_args()

    r = load(REQ)
    last = args.after if args.after is not None else (int(r.get("seq") or 0) if r else 0)
    idle_since = time.time()
    n = 0
    while n < args.max:
        r = load(REQ)
        seq = int(r.get("seq") or 0) if r else 0
        if not r or seq <= last:
            if time.time() - idle_since > args.idle:
                print(f"[超时] {args.idle:.0f}s 没有新请求（seq 还停在 {last}）")
                return 2
            time.sleep(0.3)
            continue
        last = seq
        idle_since = time.time()
        n += 1
        page = str(r.get("page") or "")
        texts = " ".join(str(it.get("t") or "") for it in (r.get("items") or []))
        print(f"#{seq} step={r.get('step')} 「{page}」→({r.get('x')},{r.get('y')})"
              f" 「{(r.get('target') or {}).get('t', '?')}」", flush=True)
        tgt = str((r.get("target") or {}).get("t") or "")
        daily_train = page == "每日页" and ("训练" in tgt)
        # 每日页的过场动画/结算动画：只认到中间几个字，脚本点画面中心跳过 → 直接放行
        daily_anim = page == "每日页" and not any(k in tgt for k in ("商店", "休息", "出行", "训练", "比赛", "迎战"))
        tap_continue = tgt in ("点击屏幕继续",)
        if (daily_train or daily_anim or tap_continue
                or (page in ROUTINE and not any(w in texts for w in STOP_WORDS))):
            write_resp(seq, "approve")
            continue
        print(">>> 关键页，停手等人确认", flush=True)
        show_detail(r)
        return 0
    print("[达到 --max 上限]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
