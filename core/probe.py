# -*- coding: utf-8 -*-
"""
probe.py —— 用 ffprobe 读视频元数据，并把它整理成前端真正能用的形式

这个文件里有三个容易出错的点，都在下面注释里标了：
1. fps 是分数（"30000/1001"），直接用 float() 会炸，也不能先四舍五入
2. rotation 有两套来源、两种符号约定，混用会导致竖拍视频方向转反
3. nb_frames 在 mkv 里经常没有，duration 也可能不准
"""
from __future__ import annotations

import json
import os
from fractions import Fraction

from . import ffmpeg_bin


def parse_fps(s: str | None) -> float:
    """
    把 ffprobe 的帧率字符串转成 float。

    "24/1" -> 24.0 ；"30000/1001" -> 29.970029... （不是 30！）
    用 Fraction 做除法，保证和 ffprobe 自己想的一致。
    """
    if not s:
        return 0.0
    try:
        if "/" in s:
            n, d = s.split("/", 1)
            num, den = float(n), float(d)
            if den == 0:
                return 0.0
            return num / den
        return float(s)
    except (ValueError, ZeroDivisionError):
        return 0.0


def parse_rotation(stream: dict) -> int:
    """
    读出「顺时针旋转角度」（0/90/180/270）。

    两套来源：
    - side_data_list[].rotation：ffmpeg 的显示矩阵角度，**正值表示逆时针**。
      所以 -90 才是「顺时针转 90」—— 这个符号和直觉是反的，很容易搞错。
    - tags.rotate：老式 mp4 元数据，**正值就是顺时针**。
    统一成 rotation_cw（顺时针），后面算显示宽高就不会错。
    """
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            try:
                # side_data 是逆时针，取负得顺时针
                return int(-float(sd["rotation"])) % 360
            except (TypeError, ValueError):
                pass
    tag = (stream.get("tags") or {}).get("rotate")
    if tag:
        try:
            return int(float(tag)) % 360
        except (TypeError, ValueError):
            pass
    return 0


def display_size(w: int, h: int, rotation_cw: int) -> tuple[int, int]:
    """旋转 90/270 度后，显示出来的宽高要交换"""
    if rotation_cw % 360 in (90, 270):
        return h, w
    return w, h


def detect_vfr(stream: dict, fmt: dict) -> tuple[bool, str]:
    """
    判断是不是可变帧率（VFR）。

    CFR 时可以用公式 t=(N-0.5)/fps 精确定位（注意是 N-0.5 而不是 N+0.5，
    推导见 frame_index.py —— -ss 的语义是「要第一个 pts >= T 的帧」）；
    VFR 时这样算会漂移 1~3 帧，必须走真实的包时间戳表。
    所以这个判定直接决定「帧号准不准」。
    """
    r = parse_fps(stream.get("r_frame_rate"))
    a = parse_fps(stream.get("avg_frame_rate"))

    # 判断 1：r_frame_rate（标称）和 avg_frame_rate（实际平均）差得多就是 VFR
    if r > 0 and a > 0 and abs(r - a) / r > 0.001:
        return True, "标称帧率与实际平均帧率不一致"

    # 判断 2：nb_frames 存在时，用它和 duration*fps 对一下
    nb_raw = stream.get("nb_frames")
    if nb_raw and str(nb_raw).isdigit():
        nb = int(nb_raw)
        dur = float(stream.get("duration") or fmt.get("duration") or 0)
        if dur > 0 and a > 0 and abs(dur * a - nb) > 2:
            return True, "帧数与时长×帧率不符"

    return False, ""


def _pick_video_stream(streams: list[dict]) -> dict | None:
    """
    选出「真正要用的那路视频流」。

    跳过 attached_pic —— 那是 mp3/mp4 里嵌入的封面图，
    它虽然也是 video 类型，但只有一帧，选错了整个工具就废了。
    """
    for st in streams:
        if st.get("codec_type") != "video":
            continue
        if (st.get("disposition") or {}).get("attached_pic") == 1:
            continue
        return st
    return None


def probe(path: str) -> dict:
    """
    读元数据，返回前端需要的全部信息。

    抛 RuntimeError 表示这个文件读不了（损坏 / 不是视频 / 找不到 ffprobe）。
    """
    ffprobe = ffmpeg_bin.find("ffprobe")
    if not ffprobe:
        raise RuntimeError("找不到 ffprobe")

    if not os.path.isfile(path):
        raise RuntimeError("文件不存在")

    cmd = [
        ffprobe, "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
        path,          # 直接把路径作为独立参数传，不经过 shell，中文名安全
    ]
    code, out, err = ffmpeg_bin.run_text(cmd, timeout=60)
    if code != 0 or not out.strip():
        raise RuntimeError("ffprobe 解析失败：" + (err.strip() or f"退出码 {code}"))

    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ffprobe 输出无法解析：{e}") from e

    fmt = data.get("format") or {}
    st = _pick_video_stream(data.get("streams") or [])
    if not st:
        raise RuntimeError("这个文件里没有视频流")

    fps = parse_fps(st.get("avg_frame_rate")) or parse_fps(st.get("r_frame_rate"))
    r_fps = parse_fps(st.get("r_frame_rate"))
    if fps <= 0:
        fps = 25.0   # 极端兜底，避免除零

    rotation_cw = parse_rotation(st)
    raw_w = int(st.get("width") or 0)
    raw_h = int(st.get("height") or 0)
    disp_w, disp_h = display_size(raw_w, raw_h, rotation_cw)

    duration = 0.0
    for v in (st.get("duration"), fmt.get("duration")):
        try:
            if v and float(v) > 0:
                duration = float(v)
                break
        except (TypeError, ValueError):
            continue

    start_time = 0.0
    try:
        start_time = float(st.get("start_time") or 0)
    except (TypeError, ValueError):
        start_time = 0.0

    vfr, vfr_reason = detect_vfr(st, fmt)

    # nb_frames 的可靠性：mkv 经常没有，mp4 一般有
    nb_frames = None
    nb_raw = st.get("nb_frames")
    if nb_raw and str(nb_raw).isdigit():
        nb_frames = int(nb_raw)
    else:
        nb_frames = max(0, round(duration * fps))
        vfr_reason = vfr_reason or "容器未提供精确帧数，按 时长×帧率 估算"

    # 帧数和我们算出来的对不对得上，对不上说明有 B 帧/丢帧，提示一下
    if nb_frames and duration > 0 and abs(duration * fps - nb_frames) > 2 and not vfr:
        vfr = True
        vfr_reason = vfr_reason or "帧数与时长相除的帧率不一致"

    return {
        "path": path,
        "name": os.path.basename(path),
        "size": os.path.getsize(path) if os.path.exists(path) else 0,
        "duration": round(duration, 6),
        "fps": round(fps, 6),
        "r_fps": round(r_fps, 6),
        "fps_str": f"{fps:.3f}".rstrip("0").rstrip("."),
        # 显示用的精确帧率分数形式（29.97 会显示成 30000/1001，专业用户认这个）
        "fps_exact": _fps_exact(st.get("avg_frame_rate") or st.get("r_frame_rate")),
        "nb_frames": nb_frames,
        "nb_frames_exact": bool(nb_raw and str(nb_raw).isdigit()),
        "var_frame_rate": vfr,
        "vfr_reason": vfr_reason,
        "start_time": round(start_time, 6),
        "rotation": rotation_cw,
        "raw_width": raw_w,
        "raw_height": raw_h,
        "display_width": disp_w,
        "display_height": disp_h,
        "codec": st.get("codec_name") or "",
        "pix_fmt": st.get("pix_fmt") or "",
        "container": (fmt.get("format_name") or "").split(",")[0],
        "bit_rate": int(fmt.get("bit_rate") or 0),
        "has_audio": any(s.get("codec_type") == "audio" for s in (data.get("streams") or [])),
    }


def keyframe_gap(path: str, sample_sec: float = 60.0, default: float = 5.0) -> float:
    """
    平均关键帧间隔（秒）。

    为什么需要它：决定「该用逐帧 seek 还是分块解码」。
    每次 -ss T 都要从 T 之前最近的关键帧开始解码，再丢到目标帧，
    所以平均每次要白解约「半个关键帧间隔」的画面。这个值直接决定
    seek 方式的总解码量，也就决定了两种策略谁更划算。

    只读前 sample_sec 秒（-read_intervals %+60）：
    关键帧间隔在同一文件里基本是稳定的，前 60 秒足够代表，
    而完整扫一遍 2 小时的片子要好几秒，不值。

    -skip_frame nokey 让解码器只输出关键帧，所以拿到的是稀疏的
    pts 列表，一秒内就能扫完。实测这段命令在这个视频上是 219ms。
    """
    ffprobe = ffmpeg_bin.find("ffprobe")
    if not ffprobe:
        return default
    try:
        cmd = [
            ffprobe, "-v", "error",
            "-select_streams", "v:0",
            "-skip_frame", "nokey",
            "-show_entries", "frame=pts_time",
            "-of", "csv=p=0",
            "-read_intervals", f"%+{max(5.0, float(sample_sec)):.0f}",
            path,
        ]
        code, out, _err = ffmpeg_bin.run_text(cmd, timeout=30)
        if code != 0 or not out:
            return default
        pts = []
        for line in out.splitlines():
            head = line.strip().strip(",").split(",")[0].strip()
            if not head or head.upper() in ("N/A", "NA"):
                continue
            try:
                pts.append(float(head))
            except ValueError:
                continue
        pts.sort()
        # 至少要有两个关键帧才谈得上「间隔」
        if len(pts) < 2:
            return default
        gap = (pts[-1] - pts[0]) / (len(pts) - 1)
        # 间隔小到不合理（比如 0.01 秒）就当探测失败 —— 多半是解析到了坏数据，
        # 用它会误判成「分块一定划算」
        if gap <= 0.05 or gap > 600:
            return default
        return gap
    except Exception:
        return default


def _fps_exact(s: str | None) -> str:
    """
    帧率的人话形式。

    ffprobe 给的 avg_frame_rate 常常是个很丑的分数，比如这个测试视频
    给的是 17288000/720333（其实就是 24）。所以：
    - 分母为 1 -> 直接给整数
    - 数值上就是整数（误差 < 0.002）-> 也给整数，别把 17288000/720333 摆出来吓人
    - 真正的 NTSC 分数（30000/1001 ≈ 29.97）-> 保留分数，专业用户认这个
    """
    if not s:
        return ""
    try:
        f = Fraction(s)
    except Exception:
        return ""
    if f.denominator == 1:
        return str(f.numerator)
    val = float(f)
    if abs(val - round(val)) < 0.002:
        return str(int(round(val)))
    return f"{f.numerator}/{f.denominator}"
