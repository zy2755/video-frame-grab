# -*- coding: utf-8 -*-
"""
frame_index.py —— 帧号 <-> 时间 的双向换算

这是「抽出来必须是第 N 帧」的精度核心，两个要点：

1. 帧中点定位法（公式是 (N-0.5)/fps，不是 (N+0.5)/fps）
   第 N 帧占据的时间区间是 [N/fps, (N+1)/fps)，它的 pts 就是 N/fps。
   而 ffmpeg 的 -ss T 语义是「输出第一个 pts >= T 的帧」。
   所以要让第 N 帧被选中，T 必须落在 ((N-1)/fps, N/fps] 这个区间里 ——
   也就是「上一帧的 pts 到本帧 pts」之间，取中点即 (N-0.5)/fps。

   （这个公式是实测校准出来的：先用 (N+0.5)/fps 抽第 371 帧，
     结果 pts 是 15.5 也就是第 372 帧；改成 (N-0.5)/fps 后
     与全解码金标准 select='eq(n,371)' 的 PNG 逐字节相同。）

2. start_time 偏移
   mkv / ts 这类容器的视频不一定从 0 秒开始（start_time 可能是 0.033 之类）。
   所以算出来的 t 要加上 start_time，并且命令里带 -seek_timestamp 1，
   否则整段会偏。

VFR（可变帧率）时上面那套不成立 —— 帧间距不均匀，必须用真实包时间戳。
所以这里做了两级：默认虚拟帧表（零成本），需要时再异步建真实帧表。
"""
from __future__ import annotations

import math
import threading

from . import ffmpeg_bin


class FrameIndex:
    """一个视频的帧索引。CFR 走公式，VFR 走真实时间戳表。"""

    def __init__(self, meta: dict):
        self.meta = meta
        self.fps = float(meta.get("fps") or 25.0)
        self.start_time = float(meta.get("start_time") or 0.0)
        self.duration = float(meta.get("duration") or 0.0)
        self.total = int(meta.get("nb_frames") or 0)
        if self.total <= 0:
            self.total = max(1, round(self.duration * self.fps))
        self.is_vfr = bool(meta.get("var_frame_rate"))

        # VFR 的真实时间戳表（懒加载）
        self._pts: list[float] | None = None
        self._pts_lock = threading.Lock()
        self._pts_state = "none"          # none | building | ready | failed
        self._pts_error = ""

        # 关键帧间隔（懒加载，只探一次）
        self._kf_gap: float | None = None
        self._kf_lock = threading.Lock()

    def keyframe_gap(self) -> float:
        """
        平均关键帧间隔（秒）。导出时用来决定走逐帧 seek 还是分块解码。

        懒加载 + 缓存：探测本身要起一次 ffprobe（实测 286ms），
        每个会话只探一次就够，多次导出不该重复付这个钱。
        """
        with self._kf_lock:
            if self._kf_gap is None:
                from . import probe as _probe
                self._kf_gap = _probe.keyframe_gap(self.meta.get("path") or "")
            return self._kf_gap

    # ---------- 帧号 -> 时间 ----------

    def t_abs_of(self, n: int) -> float:
        """
        第 N 帧的「安全 seek 时间」（绝对时间，可直接喂给 -ss）。

        ⚠️ 这里是全项目最容易写错的一行，务必看清楚：

        -ss T 的语义不是「跳到包含 T 的那一帧」，而是
        「丢掉所有 pts < T 的帧，从第一个 pts >= T 的帧开始输出」。

        第 N 帧的 pts 是 N/fps。要让它成为第一个 pts >= T 的帧，必须满足
            (N-1)/fps < T <= N/fps
        取这个区间的中点就是 **T = (N - 0.5)/fps**。

        （实测验证过：24fps 第 371 帧若用 (N+0.5)/fps 会抽到第 372 帧，
          用 (N-0.5)/fps 才对，PNG 的 MD5 与全解码金标准一致。）

        n=0 时 T 会变成负数，clamp 到起点即可 —— 第一个 pts >= start 的帧本来就是第 0 帧。
        """
        n = max(0, min(int(n), self.total - 1))

        if self._pts and len(self._pts) > 1:
            # VFR：帧间距不均匀，用相邻两帧真实时间戳的中点（同样要取「前一帧到本帧」）
            b = self._pts[n]
            if n > 0:
                a = self._pts[n - 1]
            else:
                a = b - (self._pts[1] - self._pts[0])
            return max(self._pts[0], (a + b) / 2.0)

        # CFR：用帧中点。这里用分数算，避免长视频上浮点误差累积
        half = 0.5 / self.fps
        t = self.start_time + n / self.fps - half
        return max(self.start_time, t)

    def pts_of(self, n: int) -> float:
        """第 N 帧的起始时间（用于显示，不是用于 seek）"""
        n = max(0, min(int(n), self.total - 1))
        if self._pts and n < len(self._pts):
            return self._pts[n]
        return self.start_time + n / self.fps

    # ---------- 时间 -> 帧号 ----------

    def n_of(self, t: float) -> int:
        """
        给一个「播放时间」（从 0 起，即 video.currentTime 的口径），
        算出这个时刻画面上的到底是第几帧。

        用 floor 而不是 round：第 N 帧覆盖 [N/fps, (N+1)/fps)，
        所以任一时刻属于「起点不大于它的那一帧」。
        用 round 会让 [N+0.5, N+1) 这段时刻都报成第 N+1 帧，和实际画面不符。
        """
        t_rel = max(0.0, float(t or 0))
        t_abs = t_rel + self.start_time

        if self._pts:
            # VFR：找最后一个 pts <= t 的帧
            import bisect
            i = bisect.bisect_right(self._pts, t_abs) - 1
            return max(0, min(i, len(self._pts) - 1))

        # CFR：floor 到帧边界
        # 加一个极小的容差：时间刚好压在帧边界上时，浮点误差会让它落到上一帧，
        # 界面上就会莫名跳回去一帧。1e-6 秒远小于任何帧间隔，不会误判。
        n = math.floor(t_rel * self.fps + 1e-6)
        return max(0, min(int(n), self.total - 1))

    def t_rel_of(self, n: int) -> float:
        """第 N 帧的「播放时间」（去掉 start_time），给前端设置 video.currentTime 用"""
        return max(0.0, self.pts_of(n) - self.start_time)

    # ---------- VFR 帧表 ----------

    @property
    def pts_state(self) -> str:
        return self._pts_state

    def build_vfr_index(self, path: str) -> str:
        """
        建 VFR 真实帧表。

        用 ffprobe -show_packets 只解复用、不解码，所以很快（2 小时文件几秒级）。
        绝对不能默认用它 —— 只有判定为 VFR 时才建。
        """
        with self._pts_lock:
            if self._pts_state == "ready":
                return "ready"
            if self._pts_state == "building":
                return "building"
            self._pts_state = "building"

        try:
            ffprobe = ffmpeg_bin.find("ffprobe")
            if not ffprobe:
                raise RuntimeError("找不到 ffprobe")

            cmd = [
                ffprobe, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "packet=pts_time,flags",
                "-of", "csv=p=0",
                path,
            ]
            code, out, err = ffmpeg_bin.run_text(cmd, timeout=600)
            if code != 0:
                raise RuntimeError(err.strip() or f"ffprobe 退出码 {code}")

            pts: list[float] = []
            for line in out.splitlines():
                line = line.strip().strip(",")
                if not line:
                    continue
                # csv 输出形如 "123.456789,K__" 或 "123.456789,K_D"
                head = line.split(",")[0].strip()
                if not head or head.upper() in ("N/A", "NA"):
                    continue
                try:
                    pts.append(float(head))
                except ValueError:
                    continue

            if len(pts) < 2:
                raise RuntimeError("包时间戳数量不足，无法建立帧表")

            # 关键：必须按时间排序。B 帧会让包顺序 ≠ 显示顺序
            pts.sort()

            # 去掉重复时间戳（极少见，但会让帧号错位）
            dedup = [pts[0]]
            for p in pts[1:]:
                if p - dedup[-1] > 1e-6:
                    dedup.append(p)

            with self._pts_lock:
                self._pts = dedup
                self.total = len(dedup)
                self._pts_state = "ready"
            return "ready"
        except Exception as e:
            with self._pts_lock:
                self._pts_state = "failed"
                self._pts_error = str(e)
            return "failed"

    @property
    def pts_error(self) -> str:
        return self._pts_error

    def info(self) -> dict:
        return {
            "total": self.total,
            "fps": self.fps,
            "start_time": self.start_time,
            "duration": self.duration,
            "is_vfr": self.is_vfr,
            "pts_state": self._pts_state,
            "exact_frames": bool(self._pts),
        }
