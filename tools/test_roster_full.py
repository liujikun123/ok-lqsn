"""单测：注册球员满导致开训被拒的识别与报错（2026-12-19）。

运行：python tools/test_roster_full.py
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tasks.AutoTask import AutoTask


def test_keywords():
    """游戏真实文案必须能抓到；不误伤球员卡/笔记卡。"""
    assert AutoTask._roster_full_hint([{"t": "注册球员"}]) is False, "不应误伤球员卡"
    assert AutoTask._roster_full_hint([{"t": "投射上限+148"}]) is False, "不应误伤笔记卡"
    # 游戏真实文案（ok-hacking 2026-12-16 实拍）——昨天漏掉的就是这两个
    assert AutoTask._roster_full_hint([{"t": "注册球员达到上限"}]) is True
    assert AutoTask._roster_full_hint([{"t": "无法开始新的训练"}]) is True
    assert AutoTask._roster_full_hint([{"t": "注册球员达到上限无法开始新的训练"}]) is True
    # 旧措辞兜底
    assert AutoTask._roster_full_hint([{"t": "注册球员数量上限"}]) is True
    assert AutoTask._roster_full_hint([{"t": "无法进行新的训练"}]) is True
    assert AutoTask._roster_full_hint([]) is False
    print("OK: _roster_full_hint 关键词判定（含游戏真实文案）")


def test_stop():
    """_stop_roster_full 报错 + 弹窗，不抛异常。"""
    o = AutoTask.__new__(AutoTask)
    o.calls = []
    o.log_error = lambda *a, **k: o.calls.append(("error", a))
    o._alert_popup = lambda *a, **k: o.calls.append(("popup", a))
    o._shot = lambda *a, **k: None
    o._stop_roster_full(None)
    assert any(c[0] == "error" and "注册球员数量上限" in str(c[1]) for c in o.calls), o.calls
    assert any(c[0] == "popup" for c in o.calls), o.calls
    print("OK: _stop_roster_full 报错+弹窗")


if __name__ == "__main__":
    test_keywords()
    test_stop()
    print("全部通过")
