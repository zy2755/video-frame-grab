# -*- coding: utf-8 -*-
"""并发曲线：同一批目标帧，不同并发度下的吞吐"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import extractor, probe            # noqa: E402
from core.frame_index import FrameIndex      # noqa: E402

src = sys.argv[1]
m = probe.probe(src)
idx = FrameIndex(m)
N_TARGET = int(sys.argv[2]) if len(sys.argv) > 2 else 48

# 每 5 秒一个目标帧（正是刚才最慢的那一档），铺满全片
step = max(1, (m["nb_frames"] - 1) // N_TARGET)
frames = [i * step for i in range(N_TARGET)]


def run(workers):
    threads = max(1, (os.cpu_count() or 8) // workers)
    t0 = time.perf_counter()

    def one(n):
        return extractor.extract_bytes(src, idx.t_abs_of(n), threads=threads)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, frames))
    el = time.perf_counter() - t0
    return el, N_TARGET / el, threads


print(f"{N_TARGET} 帧（每 {step/idx.fps:.1f}s 一张）")
print(f"{'并发':>4} {'每进程线程':>10} {'耗时':>9} {'吞吐':>10} {'相对单线程':>10}")
print("-" * 52)
base = None
for w in (1, 2, 4, 6, 8, 12, 16):
    el, rate, th = run(w)
    if base is None:
        base = rate
    print(f"{w:>4} {th:>10} {el:>8.2f}s {rate:>9.2f}张/秒 {rate/base:>9.2f}x")
