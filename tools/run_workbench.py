"""从计划任务等「不在项目目录里」的上下文拉起工作台（等价于 python -m workbench）。

工作台平时用 `python -m workbench` 起；但 `-m` 需要当前目录在项目根，
计划任务的命令行没有「起始位置」可设，所以用它中转：切到项目根再调 main。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from workbench.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
