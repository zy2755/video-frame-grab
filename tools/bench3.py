# -*- coding: utf-8 -*-
"""
bench3.py —— 两个假设的验证

假设 1：并发上不去是因为每个 ffmpeg 默认吃满所有核（8C16T），
        4 个进程 = 上百个线程互相抢。加 -threads 限制应该能提升吞吐。
假设 2：对「每 N 秒一张」这种间隔导出，与其 seek 60 次，
        不如一趟 fps 滤镜解码全片 —— 短片可能反而更快。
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


def extract_with_threads(t_abs, threads, width=960, q=4):
    cmd = [
        FF, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-threads", str(threads),
        "-seek_timestamp", "1", "-ss", f"{t_abs:.6f}", "-i", SRC,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1",
        "-fps_mode", "passthrough",
        "-vf", f"scale={width}:-2:flags=bicubic",
        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", str(q), "-",
    ]
    r = subprocess.run(cmd, capture_output=True, creationflags=NO_WIN)
    return len(r.stdout or b"")


def bench_threads(idx, frames):
    print("1) 每个进程的 -threads 限制（串行，单帧耗时）")
    for th in (1, 2, 4, 8, 0):     # 0 = ffmpeg 默认（auto）
        t0 = time.perf_counter()
        for n in frames[:12]:
            extract_with_threads(idx.t_abs_of(n), th)
        el = time.perf_counter() - t0
        lbl = {-1: "默认"}.get(th, str(th))
        print(f"   -threads {lbl:>4}: {el/12*1000:6.1f} ms/帧")
    print()

    print("2) threads × 并发 的组合吞吐（30 帧）")
    frames30 = [min(idx.total - 1, int(i * idx.fps)) for i in range(30)]
    best = (0, "", "")
    for th in (1, 2, 4):
        for w in (4, 6, 8, 12):
            def one(n, _th=th):
                return extract_with_threads(idx.t_abs_of(n), _th)
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=w) as ex:
                list(ex.map(one, frames30))
            el = time.perf_counter() - t0
            rate = len(frames30) / el
            if rate > best[0]:
                best = (rate, f"threads={th} workers={w}", f"{el:.2f}s")
            print(f"   threads={th} workers={w:2d}: {el:5.2f}s  {rate:5.2f} 帧/秒")
    print(f"   >>> 最佳: {best[1]}  {best[2]}  {best[0]:.2f} 帧/秒\n")


def bench_filter(idx, interval_sec=1.0):
    """3) 一趟解码全片，用 fps 滤镜出图（interval 导出场景）"""
    print(f"3) fps 滤镜一趟解码（每 {interval_sec} 秒一张）")
    out = os.path.join(os.environ.get("TEMP", "."), "bench_fps_filter")
    os.makedirs(out, exist_ok=True)
    for f in os.listdir(out):
        try:
            os.remove(os.path.join(out, f))
        except OSError:
            pass

    t0 = time.perf_counter()
    cmd = [
        FF, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", SRC,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", f"fps=1/{interval_sec},scale=960:-2:flags=bicubic",
        "-f", "image2", "-c:v", "mjpeg", "-q:v", "4",
        os.path.join(out, "f%04d.jpg"),
    ]
    subprocess.run(cmd, capture_output=True, creationflags=NO_WIN)
    el = time.perf_counter() - t0
    n = len(os.listdir(out))
    print(f"   产出 {n} 张，耗时 {el:.2f}s  → {n/el:.2f} 帧/秒")
    print(f"   对比：seek 方式 30 张 {3.96:.2f}s ≈ {30/3.96:.2f} 帧/秒（并发4）")
    print(f"   全片 {idx.total} 帧、{idx.duration:.0f}s，全解码理论耗时 "
          f"{idx.duration/el*n if n else 0:.1f}s")
    for f in os.listdir(out):
        try:
            os.remove(os.path.join(out, f))
        except OSError:
            pass
    os.rmdir(out)


def main():
    meta = probe.probe(SRC)
    idx = FrameIndex(meta)
    print(f"{meta['display_width']}x{meta['display_height']} {meta['fps_str']}fps "
          f"{idx.total} 帧 / {idx.duration:.0f}s\n")

    frames = [min(idx.total - 1, int(i * idx.fps)) for i in range(12)]
    bench_threads(idx, frames)
    bench_filter(idx, 1.0)


if __name__ == "__main__":
    main()
