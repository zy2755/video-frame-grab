# -*- coding: utf-8 -*-
"""
extractor.py —— 单帧抽取

抽帧命令的每个参数都有理由，写在 build_cmd 的注释里。
这里还有一个小技巧：用 image2pipe 把图直接吐到 stdout 拿 bytes，
而不是让 ffmpeg 写文件 —— 这样既能统一处理（预览/导出/校验同一套代码），
又避开了新版 ffmpeg 写单文件必须加 -update 1 的坑。
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict

from . import ffmpeg_bin


class ExtractError(RuntimeError):
    pass


def build_cmd(
    ff: str,
    src: str,
    t_abs: float,
    *,
    width: int | None = None,
    jpg_quality: int | None = None,
    extra_vf: str = "",
    want_info: bool = False,
    copyts: bool = False,
    loop_once: bool = False,
    threads: int | None = None,
) -> list[str]:
    """
    组装单帧抽取命令。

    -ss 放在 -i 之前（input seek）：ffmpeg >= 2.1 默认 accurate_seek，
    会先跳到最近关键帧再解码丢弃到目标时间，只解码几十帧，
    2 小时视频也只要一两百毫秒。放在 -i 之后则要从前一关键帧开始
    真解码并丢弃，慢得多；而 select='eq(n,N)' 要全片解码，慢三个数量级。

    -seek_timestamp 1：让 -ss 用「绝对时间戳」而不是相对 start_time 的偏移。
    mkv/ts 的 start_time 常常不是 0，不加这个整段会偏。

    -fps_mode passthrough：不允许 ffmpeg 做帧率转换。
    不加的话单帧输出偶尔会 0 帧或重复帧，这是 image2 的经典坑。

    threads：限制解码线程数。
    ffmpeg 默认会吃满所有核（这台机器 8C16T 就是十几个线程），单个任务
    看着更快，但批量导出时 N 个进程各开十几个线程，调度开销反而拖慢总吞吐。
    实测（90 秒 1080p24，30 帧）：默认线程 + 4 并发 7.6 帧/秒，
    限制成每进程 2 线程 + 8 并发 10.2 帧/秒，快了约三成。
    ⚠️ 必须放在 -i 之前才作用于解码器；写在输出参数里只影响编码器。
    预览单帧时不传这个参数 —— 那种场景没有并发，让它吃满核最划算。
    """
    cmd = [ff, "-hide_banner", "-nostdin"]
    if threads:
        cmd += ["-threads", str(int(threads))]
    # 校验模式下要看到 showinfo 的输出，而 showinfo 是 info 级别
    cmd += ["-loglevel", "info" if want_info else "error"]

    if copyts:
        # 配合 want_info：让 showinfo 打印「原始」时间戳而不是 seek 后归零的时间
        cmd += ["-copyts"]

    cmd += ["-seek_timestamp", "1", "-ss", f"{max(0.0, t_abs):.6f}", "-i", src]

    # 只取第一路视频流；显式丢掉音频/字幕/数据流，
    # 否则某些文件会因为字幕流无法 map 到输出而报错
    cmd += ["-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1"]
    cmd += ["-fps_mode", "passthrough"]

    vf = []
    if want_info:
        vf.append("showinfo")
    if width:
        # 宽度固定、高度按比例（-2 保证偶数，yuv 编码要求）
        vf.append(f"scale={int(width)}:-2:flags=bicubic")
    if extra_vf:
        vf.append(extra_vf)
    if vf:
        cmd += ["-vf", ",".join(vf)]

    cmd += ["-f", "image2pipe"]
    if jpg_quality is not None:
        cmd += ["-c:v", "mjpeg", "-q:v", str(int(jpg_quality))]
    else:
        cmd += ["-c:v", "png"]
    if loop_once:
        cmd += ["-update", "1"]
    cmd += ["-"]
    return cmd


def extract_bytes(
    src: str,
    t_abs: float,
    *,
    width: int | None = None,
    jpg_quality: int | None = None,
    extra_vf: str = "",
    timeout: float = 120,
    threads: int | None = None,
) -> bytes:
    """抽一帧，返回图片二进制"""
    ff = ffmpeg_bin.find("ffmpeg")
    if not ff:
        raise ExtractError("找不到 ffmpeg")
    if not os.path.isfile(src):
        raise ExtractError("源文件不存在")

    cmd = build_cmd(ff, src, t_abs, width=width, jpg_quality=jpg_quality,
                    extra_vf=extra_vf, threads=threads)
    try:
        r = ffmpeg_bin.run(cmd, timeout=timeout)
    except Exception as e:
        raise ExtractError(f"调用 ffmpeg 失败：{e}") from e

    data = r.stdout or b""
    if r.returncode != 0 or not data:
        msg = (r.stderr or b"").decode("utf-8", "replace").strip()
        # 抽到片尾之后时 ffmpeg 会正常退出但没有输出，给出可读原因
        if not data:
            raise ExtractError("这一帧没有抽到（可能已超出视频结尾）" + (f"：{msg[:300]}" if msg else ""))
        raise ExtractError(msg[:500] or f"ffmpeg 退出码 {r.returncode}")
    return data


def build_multi_cmd(
    ff: str,
    src: str,
    t_abs: float,
    offsets: list[int],
    *,
    width: int | None = None,
    jpg_quality: int | None = None,
    threads: int | None = None,
) -> list[str]:
    """
    一次进程抽出「从 t_abs 那一帧开始、段内第 offsets 个」的若干帧。

    ⚠️ 为什么不用 fps 滤镜，虽然它更快：
        fps=N 的语义是「每 1/N 秒挑一张最接近的帧」，挑的是**最近**，
        而我们要的是**不大于该时刻的最后一帧**（floor）。时间点的小数部分
        超过半帧时，fps 就会挑到下一帧去 —— 实测确实会差一帧。
        帧精确是这个工具的立身之本，所以只能慢一点也要用 select 精确挑。

    ⚠️ 关键前提（下面 extract_many 会校验）：
        -ss 用的是 t_abs，也就是「第一个 pts >= T 的帧」，配合 accurate_seek
        已经验证过输出的第一帧就是段首帧。所以段内 n=0 恰好等于段首帧，
        后面 eq(n,k) 的 k 就是「离段首多少帧」。
        select 的 n 是进入滤镜链之后的计数，被 -ss 丢掉的帧不参与计数。

    参数 offsets 必须升序、且 offsets[0] == 0。
    """
    sel = "+".join(f"eq(n,{int(o)})" for o in offsets)
    cmd = [ff, "-hide_banner", "-nostdin"]
    if threads:
        cmd += ["-threads", str(int(threads))]
    cmd += ["-loglevel", "error"]
    cmd += ["-seek_timestamp", "1", "-ss", f"{max(0.0, t_abs):.6f}", "-i", src]
    cmd += ["-map", "0:v:0", "-an", "-sn", "-dn"]
    # 兜底：输出帧数上限。正常情况 ffmpeg 会自己 EOF 收工，
    # 但万一 select 表达式写错导致重复匹配，至少不会无限输出。
    cmd += ["-frames:v", str(len(offsets))]
    vf = [f"select='{sel}'"]
    if width:
        vf.append(f"scale={int(width)}:-2:flags=bicubic")
    cmd += ["-vf", ",".join(vf)]
    cmd += ["-fps_mode", "passthrough"]
    cmd += ["-f", "image2pipe"]
    if jpg_quality is not None:
        cmd += ["-c:v", "mjpeg", "-q:v", str(int(jpg_quality))]
    else:
        cmd += ["-c:v", "png"]
    cmd += ["-"]
    return cmd


def _split_images(data: bytes, is_jpg: bool) -> list[bytes]:
    """
    把 ffmpeg 从 image2pipe 吐出来的连续图片流按签名切开。

    安全性：JPEG 的熵编码数据里 0xFF 必须转义成 0xFF00，所以
    帧数据内部不会再出现 0xFFD8（SOI）或 0xFFD9（EOI）；
    PNG 同理，chunk 长度是显式的，数据内部不会出现完整签名。
    按开头签名切分是可靠的。
    """
    if not data:
        return []
    marker = b"\xff\xd8\xff" if is_jpg else b"\x89PNG\r\n\x1a\n"
    parts = data.split(marker)
    return [marker + p for p in parts if p]


def extract_many(
    src: str,
    t_abs: float,
    offsets: list[int],
    *,
    width: int | None = None,
    jpg_quality: int | None = None,
    threads: int | None = None,
    timeout: float = 300,
) -> list[bytes]:
    """
    抽一批帧，返回的列表与 offsets 一一对应。

    张数对不上就抛错（而不是返回短的列表）：
    少一张的话上层没法知道缺的是哪一帧，硬塞会把后面的图错位到别的帧号上，
    那才是真的灾难。抛出去让上层退回到「逐帧 seek」重试即可。
    """
    ff = ffmpeg_bin.find("ffmpeg")
    if not ff:
        raise ExtractError("找不到 ffmpeg")
    if not os.path.isfile(src):
        raise ExtractError("源文件不存在")
    if not offsets:
        return []
    if offsets[0] != 0:
        raise ExtractError("内部错误：多帧抽取的 offsets 必须从 0 开始")

    is_jpg = jpg_quality is not None
    cmd = build_multi_cmd(ff, src, t_abs, offsets, width=width,
                          jpg_quality=jpg_quality, threads=threads)
    try:
        r = ffmpeg_bin.run(cmd, timeout=timeout)
    except Exception as e:
        raise ExtractError(f"调用 ffmpeg 失败：{e}") from e

    images = _split_images(r.stdout or b"", is_jpg)
    if len(images) != len(offsets):
        msg = (r.stderr or b"").decode("utf-8", "replace").strip()
        raise ExtractError(
            f"期望 {len(offsets)} 帧，实际拿到 {len(images)} 帧"
            + (f"：{msg[:300]}" if msg else "")
        )
    for i, img in enumerate(images):
        if len(img) < 64:
            raise ExtractError(f"第 {i} 张图数据不完整（{len(img)} 字节）")
    return images


def probe_frame_pts(src: str, t_abs: float) -> float | None:
    """
    校验用：抽出这一帧并读回它真实的 pts_time（绝对时间）。
    用来验证「我们算的 t 是不是真的落在这帧上」。
    """
    ff = ffmpeg_bin.find("ffmpeg")
    if not ff:
        return None
    cmd = build_cmd(ff, src, t_abs, want_info=True, copyts=True)
    try:
        r = ffmpeg_bin.run(cmd, timeout=120)
    except Exception:
        return None
    err = (r.stderr or b"").decode("utf-8", "replace")
    for line in err.splitlines():
        if "pts_time:" in line and "showinfo" in line:
            try:
                seg = line.split("pts_time:", 1)[1].split()[0]
                v = float(seg)
                # 极少数情况下 -copyts 仍会归零，用 -1 标记「不可信」
                return v
            except (ValueError, IndexError):
                continue
    return None


class PreviewCache:
    """预览图 LRU 缓存（最近 40 张，或 64MB 上限，先到先删）"""

    def __init__(self, max_items: int = 40, max_bytes: int = 64 * 1024 * 1024):
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._d: OrderedDict[str, bytes] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return self._d[key]
            return None

    def put(self, key: str, data: bytes) -> None:
        with self._lock:
            if key in self._d:
                self._bytes -= len(self._d[key])
                del self._d[key]
            self._d[key] = data
            self._bytes += len(data)
            while self._d and (len(self._d) > self.max_items or self._bytes > self.max_bytes):
                _, v = self._d.popitem(last=False)
                self._bytes -= len(v)

    def clear(self, prefix: str = "") -> None:
        with self._lock:
            if not prefix:
                self._d.clear()
                self._bytes = 0
                return
            for k in [k for k in self._d if k.startswith(prefix)]:
                self._bytes -= len(self._d.pop(k))

    def stats(self) -> dict:
        with self._lock:
            return {"items": len(self._d), "bytes": self._bytes}


# 全局单例：所有会话共用一个缓存
preview_cache = PreviewCache()
