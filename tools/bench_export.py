# -*- coding: utf-8 -*-
"""
bench_export.py —— 真实导出链路的端到端计时

不是跑 ffmpeg 命令，而是打真实的 /api/export 接口，量的就是用户
按下「开始导出」到进度条走完的时间。用来验证并发参数调整的效果。

用法（先起服务）：
    py tools/bench_export.py "D:\\video.mp4" [http://127.0.0.1:18765/]
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request

BASE = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:18765/").rstrip("/")
SRC = sys.argv[1]

# 必须显式禁代理：本机 HTTP_PROXY 会把 127.0.0.1 的请求也塞进代理
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, body=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method=method or ("POST" if data is not None else "GET"),
    )
    with OPENER.open(req, timeout=120) as r:
        return json.loads(r.read().decode())


def main():
    if not SRC:
        print("用法: py tools/bench_export.py <视频路径> [服务地址]")
        return 1

    info = call("/api/session/path", {"path": SRC})["session"]
    sid = info["sid"]
    dur = info["duration"]
    total = info["index"]["total"]
    print(f"视频: {os.path.basename(SRC)}  {dur:.1f}s / {total} 帧\n")

    out_root = tempfile.mkdtemp(prefix="bench_export_")
    cases = [
        ("10 张（每 9 秒一张）", {"interval": 9.0}),
        ("30 张（每 3 秒一张）", {"interval": 3.0}),
        ("90 张（每 1 秒一张）", {"interval": 1.0}),
    ]
    for label, extra in cases:
        out_dir = os.path.join(out_root, f"c{len(label)}")
        os.makedirs(out_dir, exist_ok=True)
        t0 = time.perf_counter()
        job = call("/api/export", {
            "sid": sid, "format": "jpg", "quality": 4,
            "out_dir": out_dir,
            "mode": "interval", "start": 0, "end": dur, **extra,
        })["job"]
        jid = job["jid"]
        last = job
        for _ in range(1200):
            time.sleep(0.05)
            last = call(f"/api/job/{jid}")["job"]
            if last["state"] in ("done", "failed", "cancelled"):
                break
        el = time.perf_counter() - t0
        ok = last.get("ok") or 0
        rate = ok / el if el else 0
        print(f"{label:24s} {ok:3d} 张  {el:5.2f}s  "
              f"{rate:5.2f} 张/秒  [{last['state']}]"
              + (f"  ⚠ {last.get('warning')}" if last.get("warning") else ""))

    shutil.rmtree(out_root, ignore_errors=True)
    call(f"/api/session/{sid}", method="DELETE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
