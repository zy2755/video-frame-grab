# -*- coding: utf-8 -*-
"""
bench_compare.py —— 同一段视频、同一间隔，对比两种导出策略

    A 逐帧 seek：每一帧起一个 ffmpeg（优化前的做法）
    B 分批策略：按 plan_batches 决定 seek / 分块解码（现在的做法）

两条路径共用完全相同的执行代码（_run / 线程池 / 编码参数 / 写盘），
唯一差别就是 plan_batches 的返回结果 —— 所以耗时差就是策略本身带来的。

用法：
    py tools/bench_compare.py "D:\\video.mp4" [每档秒数,逗号分隔] [区间秒数]
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import probe                       # noqa: E402
from core.exporter import ExportTask         # noqa: E402
from core.frame_index import FrameIndex      # noqa: E402


def run_case(src, idx, dur, interval, start, end, force_seek):
    """跑一次导出，返回 (张数, 耗时, 总字节, 输出目录)"""
    opts = {
        "mode": "interval", "start": start, "end": end,
        "interval": interval, "format": "jpg", "quality": 4,
        "out_dir": "",
    }
    task = ExportTask("bench", src, idx, opts)

    if force_seek:
        # 只改这一处：每帧一个 seek 批 = 优化前的调度方式
        task.plan_batches = lambda fs: [{"kind": "seek", "frames": [n]} for n in fs]

    out_dir = tempfile.mkdtemp(prefix="benchcmp_")
    task.opts["out_dir"] = out_dir

    t0 = time.perf_counter()
    task.start()
    while task.state not in ("done", "failed", "cancelled"):
        time.sleep(0.05)
    el = time.perf_counter() - t0

    size = 0
    cnt = 0
    for f in task.files:
        try:
            size += os.path.getsize(f)
            cnt += 1
        except OSError:
            pass
    return cnt, el, size, out_dir


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    src = sys.argv[1]
    intervals = [float(x) for x in (sys.argv[2].split(",") if len(sys.argv) > 2 else ["60", "10", "5"])]
    clip = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0

    m = probe.probe(src)
    idx = FrameIndex(m)
    dur = m["duration"]
    kf = idx.keyframe_gap()
    print(f"视频: {os.path.basename(src)}")
    print(f"  {dur:.1f}s ({dur/60:.1f} 分钟) / {m['nb_frames']} 帧 / "
          f"{m['display_width']}x{m['display_height']} / {m['fps_str']}fps")
    print(f"  关键帧间隔 {kf:.2f}s = {kf*idx.fps:.0f} 帧")
    print(f"  区间: {'整段' if not clip else f'0~{clip:.0f}s'}\n")

    end = dur if not clip else min(clip, dur)
    print(f"{'间隔':>6} {'张数':>6} {'A 逐帧seek':>11} {'B 分批策略':>11} "
          f"{'提速':>7} {'大小一致':>8} {'实际选路':>8}")
    print("-" * 70)

    rows = []
    for iv in intervals:
        # 先算会导多少张，太少的档没意义（<4 张直接跳过）
        probe_task = ExportTask("bench", src, idx, {
            "mode": "interval", "start": 0, "end": end, "interval": iv,
        })
        frames = probe_task.plan_frames()
        if len(frames) < 4:
            continue
        batches = probe_task.plan_batches(frames)
        chunk_n = sum(len(b["frames"]) for b in batches if b["kind"] == "chunk")
        route = "分块" if chunk_n == len(frames) else ("混合" if chunk_n else "seek")

        a_n, a_t, a_sz, a_dir = run_case(src, idx, dur, iv, 0, end, True)
        b_n, b_t, b_sz, b_dir = run_case(src, idx, dur, iv, 0, end, False)
        shutil.rmtree(a_dir, ignore_errors=True)
        shutil.rmtree(b_dir, ignore_errors=True)

        speed = a_t / b_t if b_t else 0
        same = "✓" if (a_n == b_n and a_sz == b_sz) else f"✗{a_n}/{b_n} {a_sz}/{b_sz}"
        print(f"{iv:>5.0f}s {b_n:>6d} {a_t:>10.2f}s {b_t:>10.2f}s "
              f"{speed:>6.2f}x {same:>8} {route:>8}")
        rows.append((iv, a_n, a_t, b_t, speed))

    print("-" * 70)
    print("大小一致 = 两种方式导出的文件张数与总字节完全相同（内容未变的旁证）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
