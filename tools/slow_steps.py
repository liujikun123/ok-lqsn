# -*- coding: utf-8 -*-
"""列出运行日志里最慢的 10 个 step（两次 step 日志之间的间隔）。"""
import re
import sys
from datetime import datetime

path = sys.argv[1] if len(sys.argv) > 1 else "logs/run_1130_r24.out"
pat = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) INFO TaskExecutor AutoTask:--- 第 (\d+) 步 \| 页面：([^ ]+)")
ts = []
for line in open(path, encoding="utf-8", errors="ignore"):
    m = pat.match(line)
    if m:
        ts.append((m.group(1), int(m.group(2)), m.group(3)))

def t(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S,%f")

rows = []
for i in range(len(ts) - 1):
    rows.append(((t(ts[i + 1][0]) - t(ts[i][0])).total_seconds(), ts[i][1], ts[i][2], ts[i][0]))
rows.sort(reverse=True)
print(f"步数 {len(ts)}")
for d, n, pg, at in rows[:12]:
    print(f"{d:6.1f}s  第 {n:4d} 步  {pg:8s} {at}")
