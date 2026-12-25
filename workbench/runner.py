"""后台进程管理：把 ok / start_game 当成子进程跑，输出实时转到界面。

只依赖 PySide6 的 QProcess，不另开线程 —— 免得 GUI 卡死或被强杀时留下孤儿进程。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass

import yaml
from PySide6.QtCore import QObject, QTimer, Signal


# ---------------------------------------------------------------- 子进程环境

# 沙箱会话变量：工作台是被起它的那条命令会话拉起来的，连带继承了那次的
# LSBOX_* / SANDBOX_* 沙箱会话变量。那条命令会话结束后，这些变量指向的
# 沙箱会话已经销毁；之后工作台再起子进程，子进程带着陈旧的会话变量启动，
# 会在解释器启动阶段就被直接结束（退出码 5、零输出产不出任何日志），
# 表现就是「点了训练没反应 / 一直 idle」。
# 所以起子进程（以及拉工作台）时一律把这类变量剔干净。
_SANDBOX_ENV_PREFIXES = ("LSBOX_", "SANDBOX_", "CODEBUDDY_", "WORKBUDDY_")
_SANDBOX_ENV_EXACT = ("TRACEPARENT", "BAGGAGE", "__PYVENV_LAUNCHER__",
                      "PYSIDE6_OPTION_PYTHON_ENUM")


def clean_sandbox_env(base: dict | None = None) -> dict:
    """剔掉沙箱会话变量的环境副本（给工作台拉子进程 / wbctl 拉工作台用）。"""
    src = os.environ if base is None else base
    return {k: v for k, v in src.items()
            if k not in _SANDBOX_ENV_EXACT and not k.startswith(_SANDBOX_ENV_PREFIXES)}


def child_env(extra: dict | None = None) -> dict:
    env = clean_sandbox_env()
    env["PYTHONIOENCODING"] = "utf-8"   # 不然中文日志会炸
    env["PYTHONUTF8"] = "1"             # 子进程写日志文件也按 UTF-8
    env["PYTHONUNBUFFERED"] = "1"
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------- 路径与配置

def project_root() -> str:
    """本文件在 <项目>/workbench/runner.py，往上两级就是项目根。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_workbench_cfg(root: str | None = None) -> dict:
    root = root or project_root()
    path = os.path.join(root, "config", "workbench.yaml")
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def list_rule_files(root: str | None = None) -> list[str]:
    """config 目录下的「规则文件」（带 tuning 段的 yaml）。

    不能把 workbench.yaml / states.yaml 也列进来 —— 那两份不是玩法规则，
    选错会让人以为改了规则其实没生效。
    """
    root = root or project_root()
    d = os.path.join(root, "config")
    if not os.path.isdir(d):
        return []
    out = []
    for n in sorted(os.listdir(d)):
        if not n.endswith((".yaml", ".yml")):
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception:
            continue
        if isinstance(data, dict) and ("tuning" in data or "rules" in data):
            out.append(n)
    return out


def summarize_rule(path: str) -> list[tuple[str, str]]:
    """把规则文件压成几行关键信息，给界面上的摘要表用。

    TODO: 规则项变多以后，这里应该改成「按角色分组」展示，
          并且支持在界面上直接改值再回写 yaml。
    """
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except Exception as e:
        return [("读取失败", str(e))]

    t = cfg.get("tuning") or {}
    core = t.get("core_score") or {}
    stock = t.get("stock") or {}
    loop = t.get("loop") or {}
    slots = t.get("pick_slots") or {}
    trip = t.get("trip") or {}
    shop = t.get("shop") or {}

    rows = [
        ("主训角色", str(core.get("main_char") or "-")),
        ("循环轮次", f"{loop.get('max_rounds', '-')} 轮"),
        ("空槽检查", "开启" if slots.get("check", True) else "关闭"),
        ("空槽处理", str(slots.get("on_empty") or "暂停提示")),
        ("炒股模式", str(stock.get("mode") or "-")),
        ("出行优先", " > ".join(trip.get("priority") or []) or "-"),
        ("出行排除", "、".join(trip.get("exclude") or []) or "-"),
        ("经理增益", str((t.get("enhance") or {}).get("strategy") or "-")),
        ("商店自动买", "是" if shop.get("auto_buy") else "否"),
    ]
    routes = cfg.get("routes") or {}
    if routes:
        filled = [k for k, v in routes.items() if v]
        rows.append(("角色分支", ("已配置 " + "、".join(filled)) if filled else "全部为空（走默认）"))
    return rows


# ---------------------------------------------------------------- 运行记录

def read_run_log(root: str | None = None, path: str | None = None) -> list[dict]:
    """读 logs/runs.jsonl，按 run_id 聚合成一条条运行记录（新的在前）。

    每条返回：
        id, start, end, status, rounds_done, rounds, trains,
        stamina_start/end, focus_start/end, drinks,
        items: [{round, skill, score, fail, mates, equips, stamina, focus, at}, ...]
    坏行跳过（文件被强停写坏的半行不能让整个面板打不开）。
    """
    import json
    root = root or project_root()
    path = path or os.path.join(root, "logs", "runs.jsonl")
    runs: dict[str, dict] = {}
    order: list[str] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    rid = ev.get("run")
                    if not rid:
                        continue
                except Exception:
                    continue
                if rid not in runs:
                    runs[rid] = {"id": rid, "start": "", "end": "", "status": "进行中/中断",
                                 "rounds_done": 0, "rounds": 0, "trains": 0,
                                 "stamina_start": None, "stamina_end": None,
                                 "focus_start": None, "focus_end": None, "drinks": 0,
                                 "items": []}
                    order.append(rid)
                r = runs[rid]
                kind = ev.get("event")
                if kind == "start":
                    r["start"] = ev.get("at") or ""
                    r["rounds"] = int(ev.get("rounds") or 0)
                elif kind == "resume":
                    r["resumed"] = True
                elif kind == "train":
                    r["items"].append({
                        "round": ev.get("round"), "skill": ev.get("skill") or "-",
                        "score": ev.get("score"), "fail": ev.get("fail"),
                        "mates": ev.get("mates"), "equips": ev.get("equips"),
                        "stamina": ev.get("stamina"), "focus": ev.get("focus"),
                        "at": ev.get("at") or "",
                    })
                elif kind == "end":
                    r["end"] = ev.get("at") or ""
                    r["status"] = ev.get("status") or "正常"
                    r["rounds_done"] = int(ev.get("rounds_done") or 0)
                    r["rounds"] = int(ev.get("rounds") or r["rounds"])
                    r["trains"] = int(ev.get("trains") or len(r["items"]))
                    r["stamina_start"] = ev.get("stamina_start")
                    r["stamina_end"] = ev.get("stamina_end")
                    r["focus_start"] = ev.get("focus_start")
                    r["focus_end"] = ev.get("focus_end")
                    r["drinks"] = int(ev.get("drinks") or 0)
    except FileNotFoundError:
        return []
    except Exception:
        pass
    return [runs[rid] for rid in reversed(order)]


# ---------------------------------------------------------------- 环境自检

@dataclass
class CheckItem:
    name: str
    ok: bool
    detail: str


def preflight(root: str | None = None) -> list[CheckItem]:
    """开机自检。任何一项失败都能在界面上看到具体原因，不用猜。"""
    root = root or project_root()
    cfg = load_workbench_cfg(root)
    game = cfg.get("game") or {}
    out: list[CheckItem] = []

    out.append(CheckItem("Python", True, f"{sys.version.split()[0]}  ({sys.executable})"))

    try:
        import PySide6
        out.append(CheckItem("界面库 PySide6", True, PySide6.__version__))
    except Exception as e:
        out.append(CheckItem("界面库 PySide6", False, str(e)))

    # 注意：这里绝不能在「工作台进程里」真的 import ok！
    # ok 包 import 时会自动建全局实例并抢占按 cwd 命名的互斥锁，工作台的工作目录
    # 和训练子进程一样（bsg-auto）→ 工作台自己把锁占了，之后所有 `python -m ok`
    # 子进程启动后立刻以 exit code 5 退出（日志里只显示「训练已启动」然后秒变 idle）。
    # 2026-12-24 13:29 实跑踩坑。这里只用 find_spec 静态探测包是否已安装。
    try:
        import importlib.util
        spec = importlib.util.find_spec("ok")
        out.append(CheckItem("ok 框架", spec is not None,
                             (spec.origin if spec else "未安装（venv 里 pip install ok）")))
    except Exception as e:
        out.append(CheckItem("ok 框架", False, f"没装：{e}"))

    for key, label in (("exe", "游戏本体"), ("launcher", "游戏启动器")):
        p = game.get(key) or ""
        if not p:
            out.append(CheckItem(label, False, "workbench.yaml 里没配路径"))
        elif os.path.exists(p):
            out.append(CheckItem(label, True, p))
        else:
            out.append(CheckItem(label, False, f"路径不存在：{p}"))

    rule = os.path.join(root, game.get("default_rule") or "config/strategy.yaml")
    out.append(CheckItem("规则文件", os.path.exists(rule),
                         os.path.relpath(rule, root) if os.path.exists(rule) else f"找不到 {rule}"))
    return out


def game_running(root: str | None = None) -> tuple[bool, str]:
    """游戏进程在不在跑。优先用 psutil，没有就退回 tasklist。"""
    cfg = load_workbench_cfg(root)
    name = ((cfg.get("game") or {}).get("process") or "k3_windows_ob.exe").lower()
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            n = (p.info.get("name") or "").lower()
            if n == name:
                return True, f"PID {p.pid}"
    except Exception:
        pass
        # 没有 psutil：用 tasklist 兜底
    try:
        import subprocess
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}"],
                           capture_output=True, text=True, timeout=8,
                           errors="ignore")
        if name in (r.stdout or "").lower():
            return True, "运行中"
    except Exception:
        pass
    return False, "未运行"


def game_window(root: str | None = None) -> tuple[bool, str]:
    """游戏窗口在不在（进程有但不一定有窗口，比如还在启动器阶段）。"""
    cfg = load_workbench_cfg(root)
    kw = ((cfg.get("game") or {}).get("window_keyword") or "k3_windows").lower()
    try:
        import psutil
        import win32gui
        import win32process
        hits = []

        def cb(h, _):
            if not win32gui.IsWindowVisible(h):
                return
            try:
                _, pid = win32process.GetWindowThreadProcessId(h)
                if kw in psutil.Process(pid).name().lower():
                    hits.append((h, win32gui.GetWindowText(h)))
            except Exception:
                return

        win32gui.EnumWindows(cb, None)
        if not hits:
            return False, "没找到窗口"
        r = win32gui.GetWindowRect(hits[0][0])
        return True, f"{r[2] - r[0]}x{r[3] - r[1]}"
    except Exception as e:
        return False, f"检测不可用：{e}"


# ---------------------------------------------------------------- 子进程

class Runner(QObject):
    """跑一条命令，输出按行发信号。同一时间只允许一条（避免两个脚本抢鼠标）。

    2026-12-24：QProcess 启 `-m ok run_task` 时会无任何输出地退出码 5
    （同样的 QProcess 代码在独立脚本 / DETACHED / GUI 进程里都正常，找不到根因），
    改为 subprocess.Popen：stdout/stderr 直接写文件，定时读文件增量转成信号。
    稳定、可回看原始输出（logs/run_HHMMSS_pid.log）。
    """

    log = Signal(str, str)        # (级别, 文本)  级别: info / warn / error / raw
    state = Signal(str)           # idle / running / stopping
    done = Signal(int, str)       # (退出码, 说明)

    def __init__(self, root: str | None = None, parent=None):
        super().__init__(parent)
        self.root = root or project_root()
        self._popen = None
        self._out_path = ""
        self._out_pos = 0
        self._partial = ""
        self._fh = None
        self._py_used = "?"
        self.label = ""
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._poll)

    # -- 状态
    def busy(self) -> bool:
        return self._popen is not None and self._popen.poll() is None

    # -- 启动
    def run(self, args: list[str], label: str, python: str | None = None) -> None:
        if self.busy():
            self.log.emit("warn", f"「{self.label}」还在跑，先等它结束或点停止")
            return
        py = python or sys.executable
        self._py_used = py
        self.label = label
        self._diag(f"[runner] start {label}: {py} {args} cwd={self.root}")
        env = child_env()
        os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
        self._out_path = os.path.join(self.root, "logs",
                                      f"run_{time.strftime('%H%M%S')}_{os.getpid()}.log")
        self._out_pos = 0
        self._partial = ""
        try:
            self._fh = open(self._out_path, "wb")
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._popen = subprocess.Popen(
                [py] + list(args), cwd=self.root, env=env,
                stdin=subprocess.DEVNULL, stdout=self._fh, stderr=subprocess.STDOUT,
                creationflags=flags)
        except Exception as e:
            self._diag(f"[runner] spawn error {e}")
            self.log.emit("error", f"子进程起不来：{e}")
            self._popen = None
            try:
                if self._fh:
                    self._fh.close()
            except Exception:
                pass
            self.state.emit("idle")
            return
        # 退出码 5 诊断：启动后 1s 看还在不在；不在就补一条环境快照，方便定位
        # （延后到事件循环里查，不能在 GUI 线程里 sleep）
        _p = self._popen
        QTimer.singleShot(1000, lambda p=_p, py=py: self._spawn_diag(py, p))
        self.log.emit("info", f"▶ {label}：{py} {' '.join(args)}")
        self.state.emit("running")
        self._timer.start()

    def _spawn_diag(self, py: str, proc=None) -> None:
        """Popen 之后 1s 探一次；若子进程秒退，把关键环境写进 wb_runner.log。"""
        try:
            p = proc or self._popen
            if p is None or p is not self._popen:
                return
            rc = p.poll()
            if rc is None:
                return
            import hashlib
            import ctypes
            cwd = os.getcwd()
            info = {
                "parent_pid": os.getpid(), "child_pid": p.pid, "py": py,
                "py_exists": os.path.exists(py),
                "cwd": cwd, "exe": sys.executable, "rc": rc,
                "PYVENV": os.environ.get("__PYVENV_LAUNCHER__"),
                "PYTHONHOME": os.environ.get("PYTHONHOME"),
                "PYTHONPATH": os.environ.get("PYTHONPATH"),
            }
            try:
                name = hashlib.md5(cwd.encode()).hexdigest()
                k = ctypes.windll.kernel32.CreateMutexW
                k.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
                k.restype = ctypes.c_void_p
                ctypes.windll.kernel32.SetLastError(0)
                h = k(None, False, name)
                info["mutex_exists"] = ctypes.windll.kernel32.GetLastError() == 183
                # 必须立刻关掉：不关的话工作台进程自己就永久持有这个互斥锁，
                # 之后所有 `-m ok` 子进程启动即 exit 5（2026-12-24 13:47 踩到）。
                if h:
                    _ch = ctypes.windll.kernel32.CloseHandle
                    _ch.argtypes = [ctypes.c_void_p]
                    _ch.restype = ctypes.c_int
                    _ch(ctypes.c_void_p(h))
            except Exception as e:
                info["mutex_err"] = str(e)
            self._diag(f"[runner] EARLY EXIT {info}")
        except Exception:
            pass

    def stop(self) -> None:
        if not self.busy():
            return
        self.state.emit("stopping")
        self.log.emit("warn", f"正在停止「{self.label}」…")
        # 连子进程树一起砍（ok 有时会再起子进程）
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self._popen.pid)],
                           capture_output=True, timeout=8)
        except Exception:
            pass
        try:
            self._popen.kill()
        except Exception:
            pass

    # -- 内部
    def _diag(self, text: str) -> None:
        """把子进程输出/事件落一份到 logs/wb_runner.log（GUI 日志框外另存，方便排障）。"""
        try:
            p = os.path.join(self.root, "logs", "wb_runner.log")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(text.rstrip("\n") + "\n")
        except Exception:
            pass

    def _read_new(self) -> str:
        """读输出文件的新增部分（按字节偏移）。"""
        try:
            with open(self._out_path, "rb") as f:
                f.seek(self._out_pos)
                data = f.read()
                self._out_pos = f.tell()
            if data:
                self._diag(data.decode("utf-8", "replace"))
            return data.decode("utf-8", "replace")
        except Exception:
            return ""

    def _poll(self) -> None:
        if self._popen is None:
            self._timer.stop()
            return
        chunk = self._read_new()
        if chunk:
            self._partial += chunk.replace("\r\n", "\n").replace("\r", "\n")
            lines = self._partial.split("\n")
            self._partial = lines.pop()
            for line in lines:
                self._emit_line(line)
        if self._popen.poll() is not None:
            self._finish(self._popen.returncode)

    def _emit_line(self, line: str) -> None:
        line = line.rstrip()
        if not line:
            return
        low = line.lower()
        if "error" in low or " traceback" in low or line.startswith("!!"):
            level = "error"
        elif "warning" in low or "warn" in low or "暂停" in line:
            level = "warn"
        elif "onnxocr - info" in low:
            level = "raw"
        else:
            level = "info"
        self.log.emit(level, line)

    def _finish(self, code) -> None:
        if self._popen is None:
            return
        chunk = self._read_new()
        if chunk:
            self._partial += chunk.replace("\r\n", "\n").replace("\r", "\n")
        if self._partial.strip():
            self._emit_line(self._partial)
        self._partial = ""
        self._timer.stop()
        self._diag(f"[runner] finished code={code} py={self._py_used!r} out={self._out_path}")
        self.log.emit("info" if code == 0 else "error",
                      f"■ 「{self.label}」结束，退出码 {code}")
        try:
            if self._fh:
                self._fh.close()
        except Exception:
            pass
        self._fh = None
        self._popen = None
        self.state.emit("idle")
        self.done.emit(0 if code is None else int(code), self.label)
