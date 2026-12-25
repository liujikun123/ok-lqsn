# -*- coding: utf-8 -*-
"""小人头圆标检测回归测试：2026-12-24 实拍 134119 帧（第6周周3 训练项页）。
该帧紫色选中行(弹跳)圆标被特效遮住，其余 5 项(投射/防守/体能/运控/意识)可见。
旧颜色掩膜算法在这帧 0 检出导致坏帧停机；白脸种子算法应检出 5 项且归属正确。
跑法：../ok-bsg/.venv/Scripts/python.exe tools/test_badge.py
"""
import os, sys
import cv2
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.tasks.AutoTask import AutoTask

FRAME = 'screenshots/auto/134119_read_fail_core.png'

def rows_from_y():
    names = [('投射', 198), ('弹跳', 309), ('防守', 415), ('体能', 528), ('运控', 635), ('意识', 721)]
    return [{'t': n, 'cx': 1450, 'cy': cy, 'b': None} for n, cy in names]

def main():
    f = cv2.imread(FRAME)
    assert f is not None, FRAME
    got = AutoTask._person_badge_targets(None, f, rows_from_y())
    names = [r['t'] for r, _ in got]
    print('检出:', [(r['t'], int(p[0]), int(p[1])) for r, p in got])
    ok = True
    for want in ('投射', '防守', '体能', '运控', '意识'):
        if want not in names:
            print('FAIL 缺', want); ok = False
    if '弹跳' in names:
        print('FAIL 弹跳本帧无圆标却检出'); ok = False
    print('PASS' if ok else 'FAIL')
    return 0 if ok else 1

if __name__ == '__main__':
    sys.exit(main())
