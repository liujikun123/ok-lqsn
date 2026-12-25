# -*- coding: utf-8 -*-
"""步进调试控制台 stepctl —— 开启后脚本每次点击前都会等你确认。

用法（在 bsg-auto 目录下，python 用 ../ok-bsg/.venv/Scripts/python.exe）：
    python tools/stepctl.py on              # 开启步进模式（运行中的任务立即生效，下一次点击开始拦）
    python tools/stepctl.py off             # 关闭步进模式（正在等的请求直接放行）
    python tools/stepctl.py status          # 开关状态 + 当前待确认请求摘要
    python tools/stepctl.py show            # 看当前待确认请求：页面、计划点击、全部 OCR 文字列表
    python tools/stepctl.py show --wait 60  # 等最多 60s 直到出现下一个待确认请求再显示
    python tools/stepctl.py ok              # 同意原计划 -> 点击
    python tools/stepctl.py pick 12         # 改点 OCR 列表里第 12 项
    python tools/stepctl.py pick 雾湖泛舟   # 改点含该文字的 OCR 项（取第一项匹配）
    python tools/stepctl.py xy 800 500      # 改点绝对坐标 (x, y)
    python tools/stepctl.py skip            # 这一步不点
    python tools/stepctl.py stop            # 停止本轮（保留断点，之后可续跑）

原理：脚本把请求写到 .state/step/request.json（含 seq），这里读它并写
.state/step/response.json（带同一个 seq）；seq 对不上脚本会忽略。
"""
from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STEP_DIR = os.path.join(ROOT, ".state", "step")
ON = os.path.join(STEP_DIR, "ON")
REQ = os.path.join(STEP_DIR, "request.json")
RESP = os.path.join(STEP_DIR, "response.json")


def _load_req():
    try:
        with open(REQ, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_resp(seq, action, **extra):
    os.makedirs(STEP_DIR, exist_ok=True)
    data = {"seq": seq, "action": action, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    data.update(extra)
    tmp = RESP + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, RESP)
    print(f"已回执 seq={seq} action={action} {extra if extra else ''}")


def cmd_on():
    os.makedirs(STEP_DIR, exist_ok=True)
    open(ON, "w", encoding="utf-8").close()
    print("步进模式：已开启（下一次点击开始需要确认）")


def cmd_off():
    try:
        os.remove(ON)
    except OSError:
        pass
    print("步进模式：已关闭（正在等待的请求会直接放行）")


def cmd_show(wait=0.0, last_seq=None):
    """显示待确认请求；last_seq 用来等「比它更新」的请求。"""
    deadline = time.time() + max(0.0, wait)
    while True:
        r = _load_req()
        if r and (last_seq is None or int(r.get("seq") or 0) > int(last_seq)):
            break
        if time.time() >= deadline:
            if r and last_seq is None:
                break
            print("等待超时：没有新的待确认请求（脚本在跑吗？步进开了吗？）")
            return None
        time.sleep(0.25)
    seq = r.get("seq")
    print(f"seq={seq} 时间={r.get('at')} 开关={'ON' if os.path.exists(ON) else 'OFF'}")
    print(f"第 {r.get('step')} 步 | 页面「{r.get('page')}」")
    tgt = r.get("target") or {}
    print(f"计划点击：({r.get('x')},{r.get('y')}) ≈「{tgt.get('t', '?')}」 距 {r.get('dist')}px"
          f"（该文字中心 {tgt.get('cx', '?')},{tgt.get('cy', '?')}）")
    print(f"截图：{r.get('shot')}")
    items = r.get("items") or []
    print(f"---- 画面 OCR（{len(items)} 段，index 供 pick 用）----")
    for it in items:
        print(f"  [{it.get('i'):>2}] 「{it.get('t')}」 @({it.get('cx')},{it.get('cy')})")
    return r


def _need_req():
    r = _load_req()
    if not r:
        print("没有请求：脚本还没拦到点击（步进开了吗？任务在跑吗？）")
        sys.exit(1)
    stale = time.time() - os.path.getmtime(REQ)
    if stale > 600:
        print(f"注意：请求已 {stale:.0f}s 没更新，可能是旧的（可先 show 确认）")
    return r


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "on":
        cmd_on()
    elif cmd == "off":
        cmd_off()
    elif cmd == "status":
        r = _load_req()
        print("步进开关：", "ON" if os.path.exists(ON) else "OFF")
        if r:
            print(f"最近请求：seq={r.get('seq')} {r.get('at')} 第{r.get('step')}步 "
                  f"页面「{r.get('page')}」→ ({r.get('x')},{r.get('y')}) "
                  f"≈「{(r.get('target') or {}).get('t', '?')}」")
            try:
                if os.path.exists(RESP):
                    with open(RESP, encoding="utf-8") as f:
                        resp = json.load(f)
                    if int(resp.get("seq") or 0) == int(r.get("seq") or 0):
                        print("该请求已回执：", resp)
                    else:
                        print("该请求尚未回执")
            except Exception:
                pass
        else:
            print("最近请求：无（还没拦到点击）")
    elif cmd == "show":
        wait = 0.0
        last = None
        i = 1
        while i < len(argv):
            if argv[i] == "--wait" and i + 1 < len(argv):
                wait = float(argv[i + 1]); i += 2
            elif argv[i] == "--after" and i + 1 < len(argv):
                last = int(argv[i + 1]); i += 2
            elif argv[i] == "--last":
                r = _load_req()
                last = int(r.get("seq") or 0) if r else 0; i += 1
            else:
                i += 1
        cmd_show(wait, last)
    elif cmd in ("ok", "approve"):
        r = _need_req()
        _write_resp(int(r["seq"]), "approve")
    elif cmd == "skip":
        r = _need_req()
        _write_resp(int(r["seq"]), "skip")
    elif cmd == "stop":
        r = _need_req()
        _write_resp(int(r["seq"]), "stop")
    elif cmd == "pick":
        if len(argv) < 2:
            print("用法：stepctl.py pick <index|文字>"); return 1
        r = _need_req()
        arg = argv[1]
        try:
            idx = int(arg)
        except ValueError:
            idx = None
        # 本地先校验一下目标存在，避免写进无效回执
        items = r.get("items") or []
        if idx is not None:
            if not (0 <= idx < len(items)):
                print(f"index {idx} 越界（共 {len(items)} 项）"); return 1
            _write_resp(int(r["seq"]), "pick", index=idx)
        else:
            hit = next((it for it in items if arg in str(it.get("t") or "")), None)
            if not hit:
                print(f"OCR 里没找到包含「{arg}」的文字，先 show 看看"); return 1
            _write_resp(int(r["seq"]), "pick", index=int(hit["i"]), text=arg)
    elif cmd == "xy":
        if len(argv) < 3:
            print("用法：stepctl.py xy <x> <y>"); return 1
        r = _need_req()
        _write_resp(int(r["seq"]), "xy", x=float(argv[1]), y=float(argv[2]))
    else:
        print(f"未知命令：{cmd}"); print(__doc__); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
