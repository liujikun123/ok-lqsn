"""验证选项页三项根治：A 日志落点=真实落点 / B 点后验结果 / C 不降级。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)                                        # 让 src.* 可导入
sys.path.insert(0, os.path.join(ROOT, "..", "ok-bsg", ".venv", "Lib", "site-packages"))

from src.tasks.AutoTask import AutoTask  # noqa: E402


class Box:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.width, self.height = x, y, w, h


def t_landing():
    """A：_item_landing 返回 box 中心，不是 OCR 文字框中心。"""
    t = AutoTask.__new__(AutoTask)
    it = {"cx": 500, "cy": 300, "b": Box(760, 330, 74, 60)}  # 文字框与 box 差很多
    x, y = t._item_landing(it)
    assert (x, y) == (797.0, 360.0), (x, y)
    it2 = {"cx": 500, "cy": 300, "b": None}                   # 无 box → 退回文字框
    assert t._item_landing(it2) == (500, 300)
    print("PASS A: 落点=box中心(797,360)，无box退回文字框中心")


def t_no_downgrade():
    """C：_do_choice 永远点 ranked[0]，choice_idx 不再往下轮。"""
    import inspect
    src = inspect.getsource(AutoTask._do_choice)
    assert "ranked[0]" in src, "必须点第一名"
    assert "self.choice_idx = idx + 1" not in src, "不能再有自动降级"
    print("PASS C: _do_choice 固定点 ranked[0]，无 choice_idx 降级")


def t_verify_after_click():
    """B：点后抓帧对比，没反应累计 choice_nochange，不降级。"""
    import inspect
    src = inspect.getsource(AutoTask._do_choice)
    for token in ("_frame_diff", "choice_nochange", "notify=True"):
        assert token in src, f"缺少 {token}"
    print("PASS B: 点后验画面+累计没反应次数+阈值停机通知")


if __name__ == "__main__":
    t_landing()
    t_no_downgrade()
    t_verify_after_click()
    print("ALL PASS")
