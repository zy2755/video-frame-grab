# -*- coding: utf-8 -*-
"""
bench_multi.py —— 分块并行解码 vs 逐帧 seek 的端到端对比

用真实的多帧抽取函数，量「导出一批图」到底要多久。
"""
from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import extractor, probe  # noqa: E402
from core.frame_index import FrameIndex  # noqa: E402

SRC = r"D:\Edge\Doenloads\【导演作_官方授权】用半年! 制作「脑洞学生会」片尾影像_1080P.mp4"


def by_seek(idx, frames, workers=8):
    def one(n):
        return len(extractor.extract_bytes(SRC, idx.t_abs_of(n), jpg_quality=4))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, frames))


def by_chunk(idx, frames, k=6):
    # 按顺序切成 k 段，每段用一次多帧抽取
    per = max(1, (len(frames) + k - 1) // k)
    groups = [frames[i:i + per] for i in range(0, len(frames), per)]
    groups = [g for g in groups if g]

    def one(g):
        offs = [n - g[0] for n in g]
        imgs = extractor.extract_many(SRC, idx.t_abs_of(g[0]), offs, jpg_quality=4)
        return sum(len(x) for x in imgs)

    with ThreadPoolExecutor(max_workers=len(groups)) as ex:
        return list(ex.map(one, groups))


def main():
    meta = probe.probe(SRC)
    idx = FrameIndex(meta)
    gap = probe.keyframe_gap(SRC)
    print(f"{idx.total} 帧 / {idx.duration:.0f}s  关键帧间隔 {gap:.1f}s\n")

    for secs in (3, 1):
        frames = [min(idx.total - 1, int(i * idx.fps)) for i in range(int(idx.duration / secs) + 1)]
        print(f"每 {secs} 秒一张（{len(frames)} 张）：")
        for label, fn in (("逐帧 seek 8并发", lambda: by_seek(idx, frames)),
                          ("分块解码 6段  ", lambda: by_chunk(idx, frames))):
            t0 = time.perf_counter()
            fn()
            el = time.perf_counter() - t0
            print(f"  {label}  {el:5.2f}s  {len(frames)/el:5.1f} 张/秒")
        print()


if __name__ == "__main__":
    main()
