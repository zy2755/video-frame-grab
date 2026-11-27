# -*- coding: utf-8 -*-
"""
bench4.py —— 分块并行解码（我认为的最优解）

思路：把 [start, end] 切成 K 段，每段一个 ffmpeg 进程，
     用 fps 滤镜在该段内按间隔出图，K 个进程并发。
     - 相比「每帧一个进程」：省掉 K 倍的进程启动和解码重复
     - 相比「一个进程解全片」：能吃满多核

关键要确认：分块后总耗时是否真的接近 1/K，以及出图是否和逐帧一致。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import ffmpeg_bin, probe  # noqa: E402
from core.frame_index import FrameIndex  # noqa: E402

SRC = r"D:\Edge\Doenloads\【导演作_官方授权】用半年! 制作「脑洞学生会」片尾影像_1080P.mp4"
NO_WIN = 0x08000000
FF = ffmpeg_bin.find("ffmpeg")


def chunk_decode(start, end, interval, k, threads=2):
    """把 [start,end] 切成 k 段并发解码，返回 (耗时, 产出张数)"""
    span = (end - start) / k
    out_root = os.path.join(os.environ.get("TEMP", "."), "bench_chunk")
    os.makedirs(out_root, exist_ok=True)

    def one(i):
        sub = os.path.join(out_root, f"c{i:03d}")
        os.makedirs(sub, exist_ok=True)
        for f in os.listdir(sub):
            try:
                os.remove(os.path.join(sub, f))
            except OSError:
                pass
        s0 = start + i * span
        # 每段起点对齐到 interval 的整数倍，避免接缝处漏图/重图
        s0 = round(s0 / interval) * interval
        seg_len = span
        cmd = [
            FF, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-threads", str(threads),
            "-seek_timestamp", "1", "-ss", f"{s0:.6f}", "-t", f"{seg_len + interval:.6f}",
            "-i", SRC,
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"fps=1/{interval},scale=960:-2:flags=bicubic",
            "-f", "image2", "-c:v", "mjpeg", "-q:v", "4",
            os.path.join(sub, "f%04d.jpg"),
        ]
        subprocess.run(cmd, capture_output=True, creationflags=NO_WIN)
        return len(os.listdir(sub))

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=k) as ex:
        counts = list(ex.map(one, range(k)))
    el = time.perf_counter() - t0

    # 清理
    for i in range(k):
        sub = os.path.join(out_root, f"c{i:03d}")
        for f in os.listdir(sub):
            try:
                os.remove(os.path.join(sub, f))
            except OSError:
                pass
        try:
            os.rmdir(sub)
        except OSError:
            pass
    try:
        os.rmdir(out_root)
    except OSError:
        pass
    return el, sum(counts)


def main():
    meta = probe.probe(SRC)
    idx = FrameIndex(meta)
    dur = idx.duration
    print(f"{idx.total} 帧 / {dur:.0f}s，按每 1 秒一张，目标 90 张\n")

    print("分块数 K 的影响：")
    base = None
    for k in (1, 2, 3, 4, 6, 8):
        # 跑两次取第二次（避开磁盘缓存冷启动）
        chunk_decode(0, dur, 1.0, k)
        el, n = chunk_decode(0, dur, 1.0, k)
        if base is None:
            base = el
        print(f"  K={k:2d}: {el:5.2f}s  产出 {n:3d} 张  "
              f"加速 {base/el:4.2f}x  ({n/el:5.1f} 帧/秒)")


if __name__ == "__main__":
    main()
