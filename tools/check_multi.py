# -*- coding: utf-8 -*-
"""
check_multi.py —— 验证「多帧一次抽取」的精度

核心断言：从段首帧开始，用 select 一次抽出的第 k 张，
必须和「单帧 seek 抽第 N0+k 帧」逐字节相同。任何一个字节不同都算失败。
"""
from __future__ import annotations

import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import extractor, probe  # noqa: E402
from core.frame_index import FrameIndex  # noqa: E402

SRC = r"D:\Edge\Doenloads\【导演作_官方授权】用半年! 制作「脑洞学生会」片尾影像_1080P.mp4"


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()[:12]


def main():
    meta = probe.probe(SRC)
    idx = FrameIndex(meta)
    print(f"{idx.total} 帧  {meta['fps_str']}fps\n")

    # 三组用例：段首在不同位置，段内间隔有疏有密
    cases = [
        (371, [0, 1, 2, 24, 49, 120]),
        (0, [0, 5, 24, 48]),          # 首帧（t 会被 clamp 到起点）
        (1080, [0, 1, 13, 240]),
        (idx.total - 30, [0, 1, 29]),  # 贴近片尾
    ]

    ok = bad = 0
    for base, offs in cases:
        base = max(0, min(base, idx.total - 1))
        offs = [o for o in offs if base + o <= idx.total - 1]
        t0 = time.perf_counter()
        try:
            many = extractor.extract_many(SRC, idx.t_abs_of(base), offs)
        except extractor.ExtractError as e:
            print(f"段首 {base}: ✗ 多帧抽取失败 {e}")
            bad += len(offs)
            continue
        el = (time.perf_counter() - t0) * 1000

        line = []
        for o, img in zip(offs, many):
            n = base + o
            one = extractor.extract_bytes(SRC, idx.t_abs_of(n))
            same = md5(one) == md5(img)
            ok += same
            bad += (not same)
            line.append(f"n{n}={md5(img)}{'✓' if same else '✗<' + md5(one)}")
        print(f"段首 {base:5d}  一次抽出 {len(many)} 帧 / {el:.0f}ms  " + " ".join(line))

    print(f"\n一致 {ok} 项，不一致 {bad} 项")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
