# -*- coding: utf-8 -*-
"""
exporter.py —— 导出引擎

三种模式：
  single   导出当前这一帧
  list     导出指定的一串帧号
  interval 按固定间隔扫一段（比如每 5 秒一张）

实现上全部走「逐帧 seek + 线程池并发」，理由：
  - 每次 seek 只解码几十帧（约 100~250ms），并行起来 100 帧只要几秒
  - 每张图的命名里能带上真实帧号和时间码，可回溯
  - 进度、取消、单帧失败重试都是天然的
  - 而 fps 滤镜虽然是一趟过，但要解码整段视频，短片段反而更慢，
    还容易因为 -fps_mode 没设对而产出重复图片

命名规范：{序号}_{视频原名}_{时-分-秒-毫秒}_f{帧号}.png
    001_旅行vlog_00-01-23-456_f0371.png
序号在最前面，资源管理器按名字排序就等于按导出顺序排。
时间码里不能用冒号（Windows 文件名非法），所以统一用短横线。
"""
from __future__ import annotations

import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, extractor, tempspace

# Windows 文件名非法字符
ILLEGAL = set('<>:"/\\|?*')
# Windows 保留设备名（不区分大小写，且带扩展名也不行，比如 CON.png）
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
    f"LPT{i}" for i in range(1, 10)
}

# 一次导出最多多少张。
# 没有这个上限的话，把间隔输成 0.001 秒、范围拉到整部电影，
# plan_frames 会老老实实生成几百万个帧号 —— 内存和界面一起卡死。
# 一万张已经远超「人工挑帧」的实际需求了。
MAX_FRAMES = 10000

# 单个 ffmpeg 进程做分块解码时，一批最多挑多少张。
# 1080p 下 100 张能跑、108 张报「Cannot allocate memory」，多进程并发更紧，
# 所以取 32 留足余量（详细原因见 plan_batches 里的注释）。
MAX_CHUNK_FRAMES = 32


def safe_stem(name: str, maxlen: int = 60) -> str:
    """
    把视频原名清洗成能安全当文件名的形式。

    处理的坑：
    - 非法字符 <>:"/\\|?* 和控制字符 -> 下划线
    - 结尾的空格和点：Windows 建不出 "a. " 这种文件
    - 保留设备名：CON / PRN / NUL 等
    - 超长：留出给序号+时间码+扩展名的余地
    """
    s = str(name or "")
    s = "".join("_" if (c in ILLEGAL or ord(c) < 32) else c for c in s)
    s = " ".join(s.split())          # 折叠连续空白
    s = s.strip(" .")
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" .")
    if not s:
        s = "video"
    # "CON" / "con.txt" 都要挡
    if s.split(".")[0].upper() in RESERVED:
        s = "_" + s
    return s


def timecode(sec: float, *, ms: bool = True) -> str:
    """
    秒 -> HH-MM-SS-mmm（全用短横线连接，Windows 文件名安全）
    ms=False 时输出 HH-MM-SS
    """
    sec = max(0.0, float(sec or 0))
    total_ms = int(round(sec * 1000))
    h, rem = divmod(total_ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    if ms:
        return f"{h:02d}-{m:02d}-{s:02d}-{milli:03d}"
    return f"{h:02d}-{m:02d}-{s:02d}"


def ensure_unique(path: Path) -> Path:
    """文件已存在就追加 (2) (3)... 绝不覆盖用户已有的图"""
    if not path.exists():
        return path
    stem, ext = path.stem, path.suffix
    for i in range(2, 1000):
        cand = path.with_name(f"{stem} ({i}){ext}")
        if not cand.exists():
            return cand
    return path.with_name(f"{stem}_{uuid.uuid4().hex[:6]}{ext}")


def long_path(p: Path | str) -> str:
    """
    超长路径加 \\\\?\\ 前缀，突破 260 字符限制。

    注意：加了前缀的路径只能给 Python 的文件 API 用，
    不能传给 os.startfile（资源管理器不认），也不能给 ffmpeg，
    所以另一条路是尽量把目录/文件名缩短 —— 这里两条都做。
    """
    s = os.path.abspath(str(p))
    if os.name != "nt":
        return s
    if len(s) >= 240 and not s.startswith("\\\\?\\"):
        if s.startswith("\\\\"):
            return "\\\\?\\UNC\\" + s[2:]
        return "\\\\?\\" + s
    return s


class ExportTask:
    """一次导出任务的全部状态"""

    def __init__(self, sid: str, src: str, index, opts: dict):
        self.jid = uuid.uuid4().hex[:12]
        self.sid = sid
        self.src = src
        self.index = index
        self.opts = opts

        self.state = "pending"        # pending | running | done | cancelled | failed
        self.done = 0
        self.total = 0
        self.failed: list[dict] = []
        self.out_dir = ""
        self.error = ""
        self.warning = ""             # 非致命提示（比如帧数超上限被截断）
        self.truncated = False
        # 分块失败后退回逐帧 seek 的批次计数。不该发生（plan_batches 会
        # 把每批控制在安全张数内），一旦出现说明上限该往下调了 ——
        # 所以留个计数器，别让它像以前那样悄悄降级。
        self.fallback_batches = 0
        self.fallback_error = ""      # 第一次分块失败的原因
        self.started_at = time.time()
        self.finished_at = 0.0
        self.files: list[str] = []

        self._cancel = threading.Event()
        self._lock = threading.Lock()

    # ---------- 计划生成 ----------

    def plan_frames(self) -> list[int]:
        """
        根据模式算出要导出的帧号列表。

        interval 模式把时间转成帧号，而不是直接按时间抽 ——
        这样每张图都能对应一个明确的帧号，命名里可以带 f{n}，可回溯。
        """
        opts = self.opts
        mode = opts.get("mode") or "single"
        total = self.index.total

        if mode == "single":
            n = int(opts.get("frame") or 0)
            return [max(0, min(n, total - 1))]

        if mode == "list":
            raw = opts.get("frames") or []
            out = []
            for x in raw:
                try:
                    n = int(x)
                except (TypeError, ValueError):
                    continue
                out.append(max(0, min(n, total - 1)))
            # 去重但保序
            seen = set()
            uniq = []
            for n in out:
                if n not in seen:
                    seen.add(n)
                    uniq.append(n)
            return uniq

        if mode == "interval":
            start = float(opts.get("start") or 0)
            end = float(opts.get("end") or self.index.duration)
            interval = float(opts.get("interval") or 5)
            if interval <= 0:
                interval = 1.0
            dur = max(0.0, self.index.duration)
            start = max(0.0, min(start, dur))
            end = max(0.0, min(end, dur))
            if end <= start:
                end = dur

            # 先估张数再决定要不要放宽。
            #
            # 这里必须分清两种「超上限」，否则会做无意义的放宽：
            #   a) 区间里的帧数本身就超过上限（比如 1 小时视频 8 万多帧）
            #      -> 只能放宽间隔，否则真的抽不完
            #   b) 间隔设得比帧还密，但视频总共就那么几千帧
            #      -> 放宽到「一帧一张」即可，结果本来就是「每一帧都要」
            # 不做这个区分的话，b 会被放宽成一个比帧间隔还小的数，
            # 循环里前 10000 个时间点全落在同一小段上，导出的图反而只覆盖开头。
            est = int((end - start) / interval) + 1
            physical = max(1, self.index.n_of(end) - self.index.n_of(start) + 1)
            if est > MAX_FRAMES and physical > MAX_FRAMES:
                interval = (end - start) / max(1, MAX_FRAMES - 1)
                self.warning = (
                    f"这个间隔会导出约 {est} 张，超过单次上限 {MAX_FRAMES} 张，"
                    f"已自动放宽到每 {interval:.3f} 秒一张"
                )
                self.truncated = True
            elif est > MAX_FRAMES:
                # 间隔比帧间隔还密：实际最多就是每帧一张，循环次数天然受控
                interval = 1.0 / max(1e-6, self.index.fps)

            out = []
            t = start
            seen = set()
            i = 0
            while t <= end + 1e-9 and i < MAX_FRAMES:
                n = self.index.n_of(t)
                if n not in seen:
                    seen.add(n)
                    out.append(n)
                i += 1
                t += interval
            return out

        return []

    def plan_batches(self, frames: list[int]) -> list[dict]:
        """
        把目标帧切成若干批，并决定每批是「逐帧 seek」还是「分块解码」。

        判据：拿「平均每隔多少帧抽一张」去比「关键帧间隔」。

        逐帧 seek 每次都要从目标帧之前最近的关键帧开始解码，再丢掉前面的
        画面 —— 平均白解半个关键帧间隔。而且每一帧都要付一次进程启动，
        实测单帧 217ms 里解码只占 42ms，剩下 175ms 都是这个固定开销。

        所以如果抽帧跨距小于一个关键帧间隔，说明相邻几个目标帧会去解
        同一段 GOP：与其解 N 遍，不如一个进程把这段解完、顺带挑出这几帧。
        跨距大于关键帧间隔时，每次 seek 都是新的 GOP、没有重复可省，
        分块反而要白解中间不用的帧，那就还是 seek 快。

        实测（90 秒 1080p24，关键帧 5 秒）：
            每 1 秒一张 91 张：seek 11.9s → 分块 2.5s
            每 3 秒一张 31 张：seek  4.5s → 分块 1.3s
            每 10 秒一张 10 张：seek 1.3s，分块反而略慢，所以判据会选 seek
        """
        n = len(frames)
        # 一两张没什么可优化的，直接 seek 最干脆
        if n <= 2:
            return [{"kind": "seek", "frames": list(frames)}]

        fps = max(1e-6, self.index.fps)
        try:
            kf_frames = max(1.0, self.index.keyframe_gap() * fps)
        except Exception:
            kf_frames = 5.0 * fps       # 探不到就按常见的 5 秒估

        cpu = os.cpu_count() or 4
        workers = max(2, min(8, cpu))

        # 段数：每段至少 6 个目标帧。
        # 段太小的话固定开销占比过高 —— 一个进程只为两三张图启动一次
        # （进程启动 + 解码器初始化约 175ms），分块反而比 seek 还慢。
        k = min(workers, max(1, n // 6))
        per = (n + k - 1) // k
        # 但每段的张数有硬上限，不能只按「分给几个线程」来分。
        #
        # 实测（1080p30，每 1 秒一张）：一个 ffmpeg 进程用 select 连续输出
        # 100 张正常，108 张直接以「Cannot allocate memory」失败。多进程
        # 并发时内存更紧，阈值只会更低。失败会被 _run 静默回退成逐帧 seek，
        # 结果是速度从 36 张/秒掉到 7.6 张/秒 —— 图没错，只是白等十几分钟，
        # 用户完全看不出发生了什么。
        #
        # 所以按 32 张切：既远低于那条内存红线，也顺手把峰值内存压住
        # （PNG 一帧 1080p 约 0.7MB，32 张 × 8 批 ≈ 180MB；4K 也扛得住）。
        per = min(per, MAX_CHUNK_FRAMES)
        groups = [frames[i:i + per] for i in range(0, n, per)]

        out: list[dict] = []
        for g in groups:
            if not g:
                continue
            span = g[-1] - g[0]
            avg_gap = span / max(1, len(g) - 1)
            if len(g) >= 3 and avg_gap <= kf_frames:
                out.append({"kind": "chunk", "base": g[0], "frames": g})
            else:
                # ⚠️ 这里必须按「单帧」拆成多个批，不能整组塞成一个 seek 批。
                # 批就是线程池的任务粒度：整组一个批 = 一个线程从头做到尾，
                # 等于把并发砍成 1。实测踩过：导出 11 张（跨距大、走 seek）
                # 原本 1.27 秒，改成整组一批后变成 2.44 秒，慢了一倍。
                for n in g:
                    out.append({"kind": "seek", "frames": [n]})
        return out

    # ---------- 执行 ----------

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name=f"export-{self.jid}").start()

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def _run(self) -> None:
        try:
            self.state = "running"
            frames = self.plan_frames()
            if not frames:
                self.state = "failed"
                self.error = "没有可导出的帧（检查时间范围或帧号列表）"
                self.finished_at = time.time()
                return

            self.total = len(frames)
            meta = self.index.meta
            stem = safe_stem(os.path.splitext(os.path.basename(meta.get("name") or "video"))[0])

            # 输出目录
            out_dir = Path(self.opts.get("out_dir") or config.export_dir())
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                self.state = "failed"
                self.error = f"无法创建导出目录：{e}"
                self.finished_at = time.time()
                return
            self.out_dir = str(out_dir)

            fmt = (self.opts.get("format") or "png").lower()
            ext = ".jpg" if fmt in ("jpg", "jpeg") else ".png"
            jpg_q = int(self.opts.get("quality") or 2)
            jpg_q = max(2, min(31, jpg_q))

            # 序号宽度：够用就行，别让 001 变成 00001
            width = max(3, len(str(len(frames))))

            # 并发度：进程数略等于物理核数最划算。
            # 实测（90 秒 1080p24）4 并发 7.6 帧/秒 → 8 并发 10.2 帧/秒；
            # 再往上加就没收益了，反而会因为磁盘和内存带宽开始互相拖累。
            cpu = os.cpu_count() or 4
            workers = max(2, min(8, cpu))

            # 分批 + 决定每批的执行方式（逐帧 seek / 分块解码）
            batches = self.plan_batches(frames)
            if len(batches) < workers:
                workers = max(1, len(batches))
            # 每个进程再限制解码线程（见 extractor.build_cmd 的说明）。
            # 8 进程 × 2 线程 = 16 线程，正好铺满这台 8C16T 的机器。
            per_threads = max(1, cpu // max(1, workers))

            # 每个目标帧在「全部目标帧」里的序号，决定文件名前缀 001/002…
            # 不能按批内序号，否则多个批各从 001 开始，排序就乱了
            pos = {n: i for i, n in enumerate(frames)}
            is_jpg = ext == ".jpg"

            def save(idx: int, n: int, data: bytes) -> None:
                fname = (
                    f"{idx + 1:0{width}d}_{stem}_"
                    f"{timecode(self.index.pts_of(n))}_f{n:04d}{ext}"
                )
                target = ensure_unique(out_dir / fname)
                # 用 \\?\ 前缀写盘，绕过 260 字符限制
                with open(long_path(target), "wb") as f:
                    f.write(data)
                with self._lock:
                    self.files.append(str(target))
                    self.done += 1

            def fail(n: int, e) -> None:
                with self._lock:
                    self.failed.append({"frame": n, "error": str(e)[:200]})
                    self.done += 1

            def seek_one(n: int) -> bool:
                """单独 seek 抽一帧。失败只标记这一帧，不影响别人"""
                try:
                    data = extractor.extract_bytes(
                        self.src, self.index.t_abs_of(n),
                        jpg_quality=(jpg_q if is_jpg else None),
                        threads=per_threads,
                    )
                except Exception as e:
                    fail(n, e)
                    return False
                save(pos[n], n, data)
                return True

            def do_batch(batch: dict) -> None:
                if self.cancelled:
                    return

                if batch["kind"] == "seek":
                    for n in batch["frames"]:
                        if self.cancelled:
                            return
                        seek_one(n)
                    return

                # ---- 分块解码：一个进程解出这一段，顺带挑出要的那几帧 ----
                base = batch["base"]
                group = batch["frames"]
                offsets = [n - base for n in group]
                try:
                    imgs = extractor.extract_many(
                        self.src, self.index.t_abs_of(base), offsets,
                        jpg_quality=(jpg_q if is_jpg else None),
                        threads=per_threads,
                    )
                except Exception as e:
                    # 分块失败（张数不符 / 解码报错）就退回逐帧 seek 重来这一段。
                    # 宁可慢一点，也不能把「明明抽得出来的帧」标成失败。
                    with self._lock:
                        self.fallback_batches += 1
                    # 只记第一条原因，够排查就行，不刷屏
                    if not self.fallback_error:
                        self.fallback_error = str(e)[:200]
                    for n in group:
                        if self.cancelled:
                            return
                        seek_one(n)
                    return

                for n, data in zip(group, imgs):
                    if self.cancelled:
                        return
                    save(pos[n], n, data)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(do_batch, batches))

            # 任务结束时刷新目录的修改时间，让资源管理器能刷新排序
            try:
                os.utime(out_dir, None)
            except OSError:
                pass

            if self.cancelled:
                self.state = "cancelled"
            elif self.failed and not self.files:
                self.state = "failed"
                self.error = "全部帧都导出失败，请检查视频文件是否可读"
            else:
                self.state = "done"
        except Exception as e:
            self.state = "failed"
            self.error = str(e)[:500]
        finally:
            self.finished_at = time.time()

    # ---------- 状态 ----------

    def snapshot(self) -> dict:
        with self._lock:
            done, total, failed = self.done, self.total, list(self.failed)
            files = list(self.files)
        pct = (done / total * 100) if total else 0
        return {
            "jid": self.jid,
            "state": self.state,
            "done": done,
            "total": total,
            "ok": len(files),
            "failed": failed[:20],
            "failed_count": len(failed),
            "percent": round(pct, 1),
            "out_dir": self.out_dir,
            "error": self.error,
            "warning": self.warning,
            "truncated": self.truncated,
            "elapsed": round((self.finished_at or time.time()) - self.started_at, 1),
            "first_file": files[0] if files else "",
            # 诊断用：>0 说明有批次从分块降级成了逐帧（性能会明显变差）
            "fallback_batches": self.fallback_batches,
        }


class ExportManager:
    """管理进行中的导出任务，顺手清理太老的任务记录"""

    def __init__(self, max_jobs: int = 40):
        self.jobs: dict[str, ExportTask] = {}
        self.max_jobs = max_jobs
        self._lock = threading.Lock()

    def create(self, sid: str, src: str, index, opts: dict) -> ExportTask:
        task = ExportTask(sid, src, index, opts)
        with self._lock:
            self.jobs[task.jid] = task
            self._prune()
        task.start()
        return task

    def get(self, jid: str) -> ExportTask | None:
        with self._lock:
            return self.jobs.get(jid)

    def cancel(self, jid: str) -> bool:
        t = self.get(jid)
        if t:
            t.cancel()
            return True
        return False

    def cancel_all(self) -> None:
        with self._lock:
            for t in self.jobs.values():
                t.cancel()

    def running_for(self, sid: str) -> int:
        """
        这个会话还有几个导出任务在跑。

        换视频 / 删会话之前要问一句：会话一删，它的临时文件（拖拽模式下
        就是那个 source.mp4）会立刻被清掉，跑到一半的任务当场断在中间，
        用户看到的是「导出了一半的图 + 一堆失败」。所以宁可不删。
        """
        with self._lock:
            return sum(
                1 for t in self.jobs.values()
                if t.sid == sid and t.state in ("pending", "running")
            )

    def _prune(self) -> None:
        if len(self.jobs) <= self.max_jobs:
            return
        # 先删已结束、最老的
        finished = sorted(
            (t for t in self.jobs.values() if t.state in ("done", "failed", "cancelled")),
            key=lambda t: t.finished_at,
        )
        for t in finished[: max(0, len(self.jobs) - self.max_jobs)]:
            self.jobs.pop(t.jid, None)


manager = ExportManager()
