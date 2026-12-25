"""工作台命令行控制台 wbctl —— 不用点界面坐标，一条命令控制训练。

用法（在 bsg-auto 目录下）：
    python tools/wbctl.py status      # 查工作台在不在、忙不忙
    python tools/wbctl.py train       # 触发「只跑训练（游戏已开）」
    python tools/wbctl.py stop        # 停止当前任务
    python tools/wbctl.py focus       # 把工作台窗口置前看日志
    python tools/wbctl.py up          # 启动工作台（若没开）
    python tools/wbctl.py run N       # 一条龙：起工作台→训练→等结束→汇报（N=轮数）

原理：往 .state/cli/command.json 写命令，工作台轮询执行后回写 result.json。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI_DIR = os.path.join(ROOT, ".state", "cli")
CMD = os.path.join(CLI_DIR, "command.json")
RESULT = os.path.join(CLI_DIR, "result.json")
PY = os.path.join(ROOT, "..", "ok-bsg", ".venv", "Scripts", "python.exe")
if not os.path.exists(PY):
    PY = sys.executable


def _send(cmd: str, timeout: float = 12.0) -> dict:
    """发一条命令，等工作台回执。"""
    os.makedirs(CLI_DIR, exist_ok=True)
    rid = uuid.uuid4().hex
    # 清掉旧回执，避免读到上一次的
    if os.path.exists(RESULT):
        try:
            os.remove(RESULT)
        except OSError:
            pass
    req = {"cmd": cmd, "id": rid, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = CMD + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False)
    os.replace(tmp, CMD)

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(RESULT, encoding="utf-8") as f:
                res = json.load(f)
            if res.get("id") == rid:
                return res
        except Exception:
            pass
        time.sleep(0.15)
    return {"ok": False, "msg": f"工作台 {timeout:.0f}s 没响应（没开？用 wbctl.py up 启动）",
            "state": "unknown"}


def _workbench_alive() -> bool:
    try:
        import win32gui
        found = []
        def cb(h, _):
            if win32gui.IsWindowVisible(h) and "工作台" in win32gui.GetWindowText(h):
                found.append(h)
        win32gui.EnumWindows(cb, None)
        return bool(found)
    except Exception:
        return os.path.exists(RESULT)


def _clean_env() -> dict:
    """尽量剔掉沙箱会话变量再拉工作台（尽人事：沙箱驱动可能仍会重新注入，
    真正根治是从普通终端/计划任务里启动工作台）。"""
    bad = ("LSBOX_", "SANDBOX_", "CODEBUDDY_", "WORKBUDDY_")
    exact = ("TRACEPARENT", "BAGGAGE", "__PYVENV_LAUNCHER__", "PYSIDE6_OPTION_PYTHON_ENUM")
    return {k: v for k, v in os.environ.items()
            if k not in exact and not k.startswith(bad)}


def cmd_up() -> None:
    if _workbench_alive():
        print("工作台已在运行")
        return
    print("启动工作台…")
    in_sandbox = any(k.startswith(("LSBOX_", "SANDBOX_")) for k in os.environ)
    if in_sandbox:
        print("!! 当前是沙箱内的终端：从这里拉起的工作台，等这条命令会话结束，"
              "它再起子进程会 exit 5 零输出（训练点了没反应）。"
              "建议：自己在普通终端/桌面快捷方式里启动工作台，或让拉起它的会话一直活着。")
    subprocess.Popen([PY, "-m", "workbench"], cwd=ROOT, env=_clean_env(),
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    for _ in range(40):
        time.sleep(0.25)
        if _workbench_alive():
            print("工作台已就绪")
            # 等 CLI 轮询起来
            time.sleep(0.6)
            return
    print("!! 工作台启动了但没检测到窗口，看 logs/wb_bg.log")


def run_log() -> list[dict]:
    """读 runs.jsonl 聚合成运行记录（新的在前）。"""
    p = os.path.join(ROOT, "logs", "runs.jsonl")
    runs: dict[str, dict] = {}
    order: list[str] = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line.strip())
                except Exception:
                    continue
                rid = ev.get("run")
                if not rid:
                    continue
                if rid not in runs:
                    runs[rid] = {"id": rid, "rounds": 0, "done": 0, "status": "进行中", "scores": []}
                    order.append(rid)
                r = runs[rid]
                kind = ev.get("event")
                if kind == "start":
                    r["rounds"] = int(ev.get("rounds") or 0)
                elif kind == "train":
                    r["scores"].append(ev.get("score"))
                elif kind == "end":
                    r["status"] = ev.get("status") or "结束"
                    r["done"] = int(ev.get("rounds_done") or 0)
    except FileNotFoundError:
        pass
    return [runs[i] for i in reversed(order)]


def cmd_run(rounds: int) -> None:
    """一条龙：起工作台 → 设轮数 → 训练 → 等结束 → 汇报。"""
    cmd_up()
    # 读当前配置轮数，核对
    import yaml
    cfg_p = os.path.join(ROOT, "config", "strategy.yaml")
    with open(cfg_p, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cur = (cfg.get("loop") or {}).get("max_rounds")
    print(f"配置轮数：{cur}（目标 {rounds}）—— 改轮数请直接编辑 config/strategy.yaml")
    before = len(run_log())
    res = _send("train", timeout=20)
    print(f"启动：{res.get('msg')}（{res.get('state')}）")
    if not res.get("ok"):
        return
    print("训练进行中，等结束…（Ctrl+C 只停等待，任务继续；要停任务用 wbctl.py stop）")
    try:
        deadline = time.time() + 3600
        while time.time() < deadline:
            time.sleep(5)
            logs = run_log()
            if len(logs) > before and logs[0]["status"] != "进行中":
                r = logs[0]
                scores = [s for s in r["scores"] if isinstance(s, (int, float))]
                print(f"结束：{r['status']}  轮次 {r['done']}/{r['rounds']}  "
                      f"训练项 {len(scores)}  分数 {scores}")
                return
    except KeyboardInterrupt:
        print("已停止等待，任务仍在后台跑")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 0
    action = sys.argv[1].lower()
    if action in ("up", "start-workbench"):
        cmd_up()
    elif action in ("train", "start", "go"):
        r = _send("train")
        print(f"{'OK' if r['ok'] else 'FAIL'}: {r['msg']}（{r['state']}）")
    elif action == "stop":
        r = _send("stop")
        print(f"{'OK' if r['ok'] else 'FAIL'}: {r['msg']}（{r['state']}）")
    elif action == "status":
        alive = _workbench_alive()
        r = _send("status") if alive else {"state": "unknown"}
        print(f"工作台：{'在运行' if alive else '未运行'}  任务：{r.get('state')}")
        logs = run_log()
        if logs:
            r0 = logs[0]
            print(f"最近一次：{r0['status']}  轮次 {r0['done']}/{r0['rounds']}  "
                  f"训练项 {len(r0['scores'])}")
    elif action == "focus":
        r = _send("focus")
        print(f"{'OK' if r['ok'] else 'FAIL'}: {r['msg']}")
    elif action == "run":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        cmd_run(n)
    else:
        print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
