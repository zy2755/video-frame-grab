# -*- coding: utf-8 -*-
"""
bench2.py —— 找导出真正的瓶颈

三个变量分开测：
  1. 纯进程启动开销（ffmpeg -version）
  2. PNG vs JPG 的编码成本差
  3. 并发度对吞吐的影响
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import extractor, ffmpeg_bin, probe  # noqa: E402
from core.frame_index import FrameIndex  # noqa: E402

SRC = r"D:\Edge\Doenloads\【导演作_官方授权】用半年! 制作「脑洞学生会」片尾影像_1080P.mp4"
NO_WIN = 0x08000000


def bench_proc_start(n=40):
    ff = ffmpeg_bin.find("ffmpeg")
    t0 = time.perf_counter()
    for _ in range(n):
        subprocess.run([ff, "-version"], capture_output=True, creationflags=NO_WIN)
    el = time.perf_counter() - t0
    print(f"1) 进程启动开销: {el/n*1000:.1f} ms/次  （{n} 次 {el:.2f}s）")
    return el / n


def bench_format(meta, idx, frames, q):
    for label, kw in (
        ("PNG 原图  ", dict()),
        ("JPG q=2   ", dict(jpg_quality=2)),
        ("JPG q=4 96", dict(jpg_quality=4, width=960)),
        ("PNG 960   ", dict(width=960)),
    ):
        t0 = time.perf_counter()
        total = 0
        for n in frames:
            d = extractor.extract_bytes(SRC, idx.t_abs_of(n), **kw)
            total += len(d)
        el = time.perf_counter() - t0
        print(f"2) {label}: {el/len(frames)*1000:6.1f} ms/帧  "
              f"{len(frames)/el:5.2f} 帧/秒  平均 {total/len(frames)/1024:.0f} KB/张")


def bench_workers(meta, idx, frames, q):
    def one(n):
        return len(extractor.extract_bytes(SRC, idx.t_abs_of(n), jpg_quality=4, width=960))

    for w in (1, 2, 3, 4, 6, 8, 12):
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=w) as ex:
            list(ex.map(one, frames))
        el = time.perf_counter() - t0
        print(f"3) 并发 {w:2d}: {el:5.2f}s  {len(frames)/el:5.2f} 帧/秒")


def main():
    meta = probe.probe(SRC)
    idx = FrameIndex(meta)
    print(f"{meta['display_width']}x{meta['display_height']} {meta['fps_str']}fps "
          f"{idx.total} 帧\n")

    per = bench_proc_start()
    print()

    fps = idx.fps
    frames = [min(idx.total - 1, int(i * fps)) for i in range(24)]
    bench_format(meta, idx, frames, 4)
    print()

    frames30 = [min(idx.total - 1, int(i * fps)) for i in range(30)]
    bench_workers(meta, idx, frames30, 4)
    print(f"\n结论参考：单帧耗时若 ≈ 进程启动({per*1000:.0f}ms) + 解码，说明启动开销是硬成本")


if __name__ == "__main__":
    main()
