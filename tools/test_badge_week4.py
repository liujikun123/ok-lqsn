# -*- coding: utf-8 -*-
"""角标识别回归（真实帧，按周分组）。

玩家 2026-11-29：「应该是整个第四周都没有去看训练选项，因为第四周的背景和其他周
不一样，是不是它的右上角小人识别不到呀？」——对，就是角标识别不到。

真因：第 4 周的训练项胶囊是**橙色**的（H≈16 / S≈143），旧掩码按 BGR 判橙色
（r>195, 105<g<195, b<95），胶囊边缘 b≈95~110 也过线，和角标（满饱和 S≈255）
连成一坨，轮廓超尺寸被丢掉。实拍 W4D2 那一帧：全图 5 个橙色团里只有 1 个能对上
训练项，等于整周只评估了一个选项。

跑法： ../ok-bsg/.venv/Scripts/python.exe tools/test_badge_week4.py
"""
import glob
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2  # noqa: E402

from src.tasks.AutoTask import AutoTask  # noqa: E402

inst = object.__new__(AutoTask)

# 「训练项列」的横向范围：角标实测落在 0.888~0.966w（1600 宽）
COL_X = 0.85


def right_col_blobs(path):
    frame = cv2.imread(path)
    if frame is None:
        return None, []
    h, w = frame.shape[:2]
    blobs = inst._badge_blobs(frame)
    return frame, [(x, y) for x, y in blobs if x > COL_X * w]


def sample(week, limit=8):
    """每周取前 limit 张训练项页证据帧（logs/audit/W<周>D*/...）。"""
    out = []
    for p in sorted(glob.glob(f"logs/audit/*/W{week}D*/*before*.png")):
        out.append(p)
        if len(out) >= limit:
            break
    return out


def main():
    print("== 按周统计「训练项列里的角标个数」==")
    stats = {}
    for week in range(1, 8):
        counts, files = [], sample(week)
        for p in files:
            _f, bl = right_col_blobs(p)
            counts.append(len(bl))
        if counts:
            stats[week] = counts
            print(f"  第{week}周: 帧 {len(counts)} 张  角标 {counts}  中位 {statistics.median(counts):.1f}")

    fails = []
    if 4 not in stats:
        print("\n⚠️ 没有第 4 周的证据帧（logs/audit/ 里没有 W4D*）→ 跳过第 4 周断言")
    else:
        c4 = stats[4]
        if statistics.median(c4) < 2:
            fails.append(f"第4周角标中位数只有 {statistics.median(c4)}（应 ≥2）")
        if max(c4) < 3:
            fails.append(f"第4周最好的一帧也只有 {max(c4)} 个角标（应 ≥3）")

    for week, counts in stats.items():
        if week == 4:
            continue
        if max(counts) < 2:
            fails.append(f"第{week}周每帧最多只有 {max(counts)} 个角标（应 ≥2，改坏了）")

    # 浅橙胶囊 / 橙色商品图标不能被当成「这行有人」：让图标正好落在某一行的纵向阈值内，
    # 匹配结果仍必须是空（横向 0.85w 的门槛要挡住它）
    for week in (1, 4):
        for p in sample(week, 3):
            frame, _ = right_col_blobs(p)
            if frame is None:
                continue
            for x, y in inst._badge_blobs(frame):
                h, w = frame.shape[:2]
                if x > COL_X * w:
                    continue
                # 只喂这一个候选，行心特意贴近它的纵向阈值
                hit = inst._badges_for_rows(frame, [{"cy": y + 44}], blobs=[(x, y)])
                if hit:
                    fails.append(f"{os.path.basename(p)} 把 x={int(x)} 的橙色图标"
                                 f"当成了角标（{hit}）")

    print()
    if fails:
        for f in fails:
            print("❌", f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
