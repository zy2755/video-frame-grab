# -*- coding: utf-8 -*-
"""
硬件解码可行性测试：NVDEC / D3D11VA 能否加速「seek 到 GOP 中间某一帧」

必过条件：
  1. 比软解快（否则没意义）
  2. 输出与软解逐字节相同（否则会砸掉帧精确的验收线）
"""
import hashlib
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import ffmpeg_bin, probe          # noqa: E402
from core.frame_index import FrameIndex      # noqa: E402

src = sys.argv[1]
m = probe.probe(src)
idx = FrameIndex(m)
FF = ffmpeg_bin.find("ffmpeg")


def build(hw: str, t_abs: float) -> list[str]:
    cmd = [FF, "-hide_banner", "-nostdin", "-loglevel", "error"]
    if hw == "cpu":
        cmd += ["-threads", "2"]
    elif hw == "cuda":
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-threads", "2"]
    elif hw == "d3d11":
        cmd += ["-hwaccel", "d3d11va", "-hwaccel_output_format", "d3d11", "-threads", "2"]
    cmd += ["-copyts", "-seek_timestamp", "1", "-ss", f"{t_abs:.6f}", "-i", src,
            "-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1",
            "-fps_mode", "passthrough"]
    if hw in ("cuda", "d3d11"):
        cmd += ["-vf", "hwdownload,format=nv12"]
    cmd += ["-c:v", "png", "-f", "image2pipe", "-"]
    return cmd


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()[:12] if b else "-"


# 取几个落在 GOP 中间的位置（关键帧间隔 5s，取 1.7s / 3.3s 这种）
pts = [1.7, 3.3, 47.9, 900.5, 2100.2, 3999.7]
print(f"{'位置':>10} {'cpu':>9} {'md5':>13} {'cuda':>9} {'md5':>13} "
      f"{'d3d11':>9} {'md5':>13}  一致")
print("-" * 96)
tot = {"cpu": 0.0, "cuda": 0.0, "d3d11": 0.0}
ok_all = True
for p in pts:
    row = {}
    for hw in ("cpu", "cuda", "d3d11"):
        t0 = time.perf_counter()
        r = subprocess.run(build(hw, p), capture_output=True)
        dt = time.perf_counter() - t0
        tot[hw] += dt
        row[hw] = (dt, md5(r.stdout))
    same = row["cpu"][1] == row["cuda"][1] == row["d3d11"][1]
    ok_all = ok_all and same
    print(f"{p:>9.1f}s {row['cpu'][0]*1000:>8.0f}ms {row['cpu'][1]:>13} "
          f"{row['cuda'][0]*1000:>8.0f}ms {row['cuda'][1]:>13} "
          f"{row['d3d11'][0]*1000:>8.0f}ms {row['d3d11'][1]:>13}  "
          f"{'✓' if same else '✗ 不一致'}")
print("-" * 96)
for hw in ("cpu", "cuda", "d3d11"):
    print(f"{hw:>6} 平均 {tot[hw]/len(pts)*1000:6.0f}ms/帧 "
          f"{'（基准）' if hw=='cpu' else f'提速 {(tot[chr(99)+chr(112)+chr(117)]/tot[hw]):.2f}x'}")
print("\n结论：" + ("三种解码器输出逐字节一致" if ok_all else "⚠ 输出不一致，硬件解码不可用于帧精确导出"))
