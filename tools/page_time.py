# -*- coding: utf-8 -*-
"""统计一份 ok-script 运行日志里各页面的步数与耗时，找出时间花在哪。"""
import collections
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

agg = collections.defaultdict(lambda: [0, 0.0])
total = 0.0
for i in range(len(ts) - 1):
    d = (t(ts[i + 1][0]) - t(ts[i][0])).total_seconds()
    pg = ts[i][2]
    agg[pg][0] += 1
    agg[pg][1] += d
    total += d

print(f"步数 {len(ts)}  覆盖 {total / 60:.1f} 分")
for pg, (n, d) in sorted(agg.items(), key=lambda x: -x[1][1])[:15]:
    print(f"{pg:10s} {n:5d} 步 {d / 60:6.1f} 分  均 {d / n:5.1f}s")
