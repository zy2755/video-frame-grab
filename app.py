# -*- coding: utf-8 -*-
"""
app.py —— 程序入口 / HTTP 服务 / 会话管理

设计要点：
1. 用 werkzeug 的 make_server 而不是 app.run()
   因为要拿到 server 对象才能优雅关停（Werkzeug >= 2.1 已经没有
   werkzeug.server.shutdown 那个老办法了，那是全局函数，早就移除了）。
2. 端口从 18765 起。这台电脑的 Windows 动态端口范围被改成 1024-15000，
   落在这个区间的端口随时会被系统抢去当临时源端口，bind 会以
   WinError 10013 失败，而且那时候端口上并没有人在监听 —— 很难排查。
   所以一律用 15000 以上。
3. 服务只监听 127.0.0.1，不对外。
"""
from __future__ import annotations

import atexit
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file

from core import config, exporter, extractor, ffmpeg_bin, probe, tempspace
from core.frame_index import FrameIndex

# ============================================================
# 会话管理
# ============================================================


class Session:
    """一次「打开一个视频」的上下文"""

    def __init__(self, sid: str, path: str, name: str, is_temp: bool):
        self.sid = sid
        self.path = path
        self.name = name
        self.is_temp = is_temp          # True = 上传到临时目录，退出要删
        self.created = time.time()
        self.last_used = self.created     # 最近一次被访问的时间，淘汰按它排
        self.meta = probe.probe(path)
        self.meta["name"] = name        # 以用户给的原始名为准（临时文件叫 source.mp4）
        self.index = FrameIndex(self.meta)

        # 后台预热「关键帧间隔」探测（一次 ffprobe，实测 286ms）。
        # 导出时要用它决定走逐帧 seek 还是分块解码。用户载入后总要花几秒
        # 挑帧，这段时间足够探完，导出就不用再等；探失败也会回退默认值。
        threading.Thread(target=self._warm, daemon=True, name="kf-warm").start()

    def _warm(self) -> None:
        try:
            self.index.keyframe_gap()
        except Exception:
            pass

    def info(self) -> dict:
        m = dict(self.meta)
        m.update({
            "sid": self.sid,
            "is_temp": self.is_temp,
            # 帧号基数：0 基（对齐 ffmpeg），前端按用户设置显示时再 +1
            "frame_base": 0,
            "can_play_hint": self._play_hint(),
        })
        m["index"] = self.index.info()
        return m

    def _play_hint(self) -> str:
        """
        预判浏览器能不能直接播。

        这只是给前端一个初始提示，真正的判断还是靠前端的
        loadedmetadata / error 事件 —— 因为浏览器能否解码，
        还取决于系统装的解码器和 Edge/Chrome 的版本，光看编码猜不准。
        """
        c = (self.meta.get("codec") or "").lower()
        cont = (self.meta.get("container") or "").lower()
        if cont in ("matroska", "webm"):
            return "maybe" if c in ("vp8", "vp9", "av1") else "unlikely"
        if cont in ("avi", "mpegts", "flv"):
            return "unlikely"
        if c in ("h264", "vp8", "vp9", "av1"):
            return "yes"
        if c in ("hevc", "h265"):
            return "maybe"      # 取决于系统是否装了 HEVC 扩展
        return "maybe"


sessions: dict[str, Session] = {}
sess_lock = threading.Lock()
MAX_SESSIONS = 6


def _drop_session(sid: str, *, remove_files: bool = True) -> None:
    """丢掉一个会话，顺带清它的临时文件"""
    with sess_lock:
        s = sessions.pop(sid, None)
    if not s:
        return
    try:
        extractor.preview_cache.clear(prefix=sid)
    except Exception:
        pass
    if remove_files and s.is_temp:
        tempspace.cleanup_session(sid)


def _add_session(s: Session) -> None:
    """
    登记会话，超出上限的旧会话（临时文件）会被清掉。

    淘汰按 last_used 排（最近最久没动过的先走），不是按创建时间 ——
    否则「先打开 A、再用 B、再回来用 A」这种操作里，正在用的 A
    会被刚打开的 B 顶掉，报一个莫名其妙的「会话不存在」。
    """
    stale: list[str] = []
    with sess_lock:
        sessions[s.sid] = s
        if len(sessions) > MAX_SESSIONS:
            ordered = sorted(sessions.values(), key=lambda x: x.last_used)
            for old in ordered[: len(sessions) - MAX_SESSIONS]:
                if old.sid != s.sid:
                    stale.append(old.sid)
    for sid in stale:
        _drop_session(sid)


def get_session(sid: str) -> Session | None:
    with sess_lock:
        s = sessions.get(sid)
        if s is not None:
            s.last_used = time.time()
        return s


# ============================================================
# Flask
# ============================================================

app = Flask(__name__, static_folder=str(config.web_dir()), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = None          # 大文件不拦
app.config["JSON_AS_ASCII"] = False
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


@app.errorhandler(Exception)
def _on_error(e):
    """任何未捕获异常都返回 JSON，前端好处理，也不会把 traceback 弹给用户"""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({"ok": False, "error": e.description}), e.code
    return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


def jok(**kw):
    d = {"ok": True}
    d.update(kw)
    return jsonify(d)


def jerr(msg: str, code: int = 400):
    return jsonify({"ok": False, "error": str(msg)}), code


@app.get("/")
def index():
    p = config.web_dir() / "index.html"
    if not p.exists():
        return jerr("前端文件缺失：" + str(p), 500)
    # 不能缓存 index.html，否则改完代码刷新看不到变化
    return Response(p.read_text(encoding="utf-8"), mimetype="text/html; charset=utf-8")


# ---------- 环境自检 ----------

@app.get("/api/health")
def api_health():
    ff = ffmpeg_bin.find("ffmpeg")
    fp = ffmpeg_bin.find("ffprobe")
    return jok(
        ffmpeg=bool(ff),
        ffprobe=bool(fp),
        ffmpeg_path=ff or "",
        ffprobe_path=fp or "",
        version=_version_line(ff) if ff else "",
        temp=tempspace.stats(),
        config=config.load(),
        hint=(ffmpeg_bin.missing_help() if not (ff and fp) else None),
    )


def _version_line(ff: str) -> str:
    try:
        _, out, err = ffmpeg_bin.run_text([ff, "-version"], timeout=10)
        first = (out or err).splitlines()[0] if (out or err) else ""
        return first.strip()[:120]
    except Exception:
        return ""


# ---------- 上传 / 挂载 ----------

@app.post("/api/session")
def api_session_upload():
    """
    接收上传的视频。

    刻意不用 multipart（request.files）：werkzeug 会先把整个文件落到
    SpooledTemporaryFile，再让你 copy 到目标位置 —— 等于写两遍磁盘、
    峰值占用双倍空间。这里直接读原始 body 边收边写。

    原始文件名走 query string 而不是 header：HTTP header 是 latin-1，
    中文文件名塞进去要额外编码，坑很多；query 是 UTF-8，Flask 能正确解码。
    """
    if not ffmpeg_bin.available():
        return jsonify({"ok": False, **ffmpeg_bin.missing_help()}), 503

    name = request.args.get("name") or "video.mp4"
    sid = tempspace.new_sid()
    dest = tempspace.target_path(sid, name)

    length = request.content_length or 0
    ok, msg = tempspace.check_space(dest, length)
    if not ok:
        return jerr(msg, 507)

    written = 0
    try:
        with open(dest, "wb") as f:
            while True:
                chunk = request.stream.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
    except Exception as e:
        tempspace.cleanup_session(sid)
        return jerr(f"写入失败：{e}", 500)

    if written == 0:
        tempspace.cleanup_session(sid)
        return jerr("没有收到文件内容", 400)

    try:
        s = Session(sid, str(dest), name, is_temp=True)
    except Exception as e:
        tempspace.cleanup_session(sid)
        return jerr(f"无法解析这个视频：{e}", 415)

    _add_session(s)
    tempspace.enforce_quota(keep_sid=sid)
    return jok(session=s.info(), size=written)


@app.post("/api/session/path")
def api_session_path():
    """直接挂本地路径 —— 零拷贝，几 GB 的视频秒开"""
    data = request.get_json(silent=True) or {}
    raw = (data.get("path") or "").strip()
    # 兼容「Shift+右键 -> 复制为路径」带引号的形式
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    if not raw:
        return jerr("请提供视频路径")
    p = Path(raw)
    if not p.is_file():
        return jerr(f"文件不存在：{raw}")
    if not ffmpeg_bin.available():
        return jsonify({"ok": False, **ffmpeg_bin.missing_help()}), 503

    sid = tempspace.new_sid()       # 路径模式不复制文件，只用 sid 当会话标识
    try:
        s = Session(sid, str(p), p.name, is_temp=False)
    except Exception as e:
        return jerr(f"无法解析这个视频：{e}", 415)

    _add_session(s)
    return jok(session=s.info())


@app.delete("/api/session/<sid>")
def api_session_delete(sid: str):
    """
    丢会话（换视频时前端会主动调一次）。

    正在导出时拒绝：临时文件被清掉的话，跑到一半的任务会当场断掉。
    前端本来就会拦一道，这里是兜底 —— 比如用户开了两个标签页。
    """
    busy = exporter.manager.running_for(sid)
    if busy:
        return jerr(f"这个视频还有 {busy} 个导出任务在跑，等它结束再切换", 409)
    _drop_session(sid)
    return jok()


@app.get("/api/info/<sid>")
def api_info(sid: str):
    s = get_session(sid)
    if not s:
        return jerr("会话不存在（可能已被清理，请重新载入视频）", 404)
    return jok(info=s.info())


# ---------- 视频流（支持 Range，供 <video> 拖动） ----------

@app.get("/api/media/<sid>")
def api_media(sid: str):
    s = get_session(sid)
    if not s:
        return jerr("会话不存在", 404)
    # conditional=True 让 werkzeug 自己处理 Range / 206，
    # 这样 <video> 拖动时只取需要的字节，而不是整个文件
    return send_file(
        s.path,
        conditional=True,
        etag=False,
        last_modified=True,
        max_age=0,
    )


# ---------- 抽帧 ----------

def _t_abs_for(s: Session, t_rel: float | None, n: int | None) -> tuple[float, int]:
    """把前端的「时间」或「帧号」统一换成 (绝对 seek 时间, 帧号)"""
    if n is not None:
        n = max(0, min(int(n), s.index.total - 1))
        return s.index.t_abs_of(n), n
    t_rel = max(0.0, float(t_rel or 0))
    n = s.index.n_of(t_rel)
    return s.index.t_abs_of(n), n


@app.get("/api/frame/<sid>")
def api_frame(sid: str):
    """
    抽一帧返回图片。

    参数：
      n=N   按帧号（精确，推荐）
      t=T   按播放时间（会先换算成帧号，保证和帧号口径一致）
      w=960 输出宽度（预览用；不传就是原始分辨率）
      q=4   JPEG 质量
      fmt  png|jpg（导出预览时用）
    """
    s = get_session(sid)
    if not s:
        return jerr("会话不存在", 404)

    # 两种定位方式：优先用帧号 n（精确），否则用播放时间 t（自动换算成帧号）
    n: int | None = None
    n_arg = request.args.get("n")
    if n_arg not in (None, ""):
        try:
            n = int(n_arg)
        except (TypeError, ValueError):
            return jerr("帧号不合法")

    t_rel: float | None = None
    t_arg = request.args.get("t")
    if t_arg not in (None, ""):
        try:
            t_rel = float(t_arg)
        except ValueError:
            t_rel = None

    width = request.args.get("w", type=int)
    if width and width > 0:
        width = min(width, s.meta.get("display_width") or width)
    else:
        width = None

    # 格式：显式指定优先；没指定时，预览尺寸（有 w）默认出 JPG 省流量，
    # 原图尺寸默认出 PNG 保证无损
    fmt = (request.args.get("fmt") or "").lower()
    if fmt not in ("png", "jpg", "jpeg"):
        fmt = "jpg" if width else "png"
    quality = request.args.get("q", type=int) or 4

    t_abs, frame = _t_abs_for(s, t_rel, n)

    # 缓存键里把时间量化到帧级，避免拖动时产生大量近似重复的缓存项
    key = f"{sid}:{frame}:{width or 0}:{fmt}:{quality if fmt.startswith('j') else 0}"
    hit = extractor.preview_cache.get(key)
    if hit is not None:
        return Response(hit, mimetype=_mime(fmt), headers=_img_headers(n=frame, cached=1))

    try:
        data = extractor.extract_bytes(
            s.path,
            t_abs,
            width=width,
            jpg_quality=(max(2, min(31, quality)) if fmt.startswith("j") else None),
        )
    except extractor.ExtractError as e:
        return jerr(str(e), 422)

    if width:      # 只有预览尺寸才进缓存，原图太大没必要
        extractor.preview_cache.put(key, data)

    return Response(data, mimetype=_mime(fmt), headers=_img_headers(n=frame, cached=0))


def _mime(fmt: str) -> str:
    return "image/jpeg" if fmt.startswith("j") else "image/png"


def _img_headers(n: int, cached: int) -> dict:
    # 把真实帧号回给前端，前端用它来校对自己显示的帧号
    return {
        "X-Frame-Index": str(n),
        "X-Cache": str(cached),
        "Cache-Control": "no-store",
    }


@app.post("/api/step")
def api_step():
    """
    逐帧微调：给当前帧号 + 偏移量，返回新位置的信息。

    为什么不由前端自己算：CFR 的 n±1 当然好算，但 VFR 和
    容器边界（首帧/末帧）还是后端最清楚，统一在服务端算
    可以保证「界面上显示的帧号」和「实际抽出来的帧」永远一致。
    """
    data = request.get_json(silent=True) or {}
    s = get_session(data.get("sid") or "")
    if not s:
        return jerr("会话不存在", 404)

    base = data.get("frame")
    if base is None:
        t = float(data.get("t") or 0)
        base = s.index.n_of(t)
    base = int(base)
    delta = int(data.get("delta") or 0)

    target = base + delta
    clamped = False
    if target < 0:
        target, clamped = 0, True
    elif target > s.index.total - 1:
        target, clamped = s.index.total - 1, True

    return jok(
        frame=target,
        t=round(s.index.t_rel_of(target), 6),
        timecode=_tc(s.index.t_rel_of(target)),
        pts=round(s.index.pts_of(target), 6),
        total=s.index.total,
        clamped=clamped,
    )


def _tc(sec: float) -> str:
    sec = max(0.0, float(sec or 0))
    ms = int(round(sec * 1000))
    h, r = divmod(ms, 3600000)
    m, r = divmod(r, 60000)
    s, milli = divmod(r, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{milli:03d}"


@app.post("/api/frameindex/<sid>")
def api_build_index(sid: str):
    """VFR 视频建真实帧表（可能耗时几秒，前端要显示进度）"""
    s = get_session(sid)
    if not s:
        return jerr("会话不存在", 404)
    st = s.index.build_vfr_index(s.path)
    return jok(
        state=st,
        total=s.index.total,
        error=s.index.pts_error if st == "failed" else "",
        index=s.index.info(),
    )


# ---------- 导出 ----------

@app.post("/api/export")
def api_export():
    data = request.get_json(silent=True) or {}
    s = get_session(data.get("sid") or "")
    if not s:
        return jerr("会话不存在", 404)

    out_dir = data.get("out_dir") or ""
    if out_dir:
        try:
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            config.save({"last_export_dir": out_dir})
        except OSError as e:
            return jerr(f"导出目录不可用：{e}")

    task = exporter.manager.create(s.sid, s.path, s.index, data)
    return jok(job=task.snapshot())


@app.get("/api/job/<jid>")
def api_job(jid: str):
    t = exporter.manager.get(jid)
    if not t:
        return jerr("任务不存在", 404)
    return jok(job=t.snapshot())


@app.post("/api/job/<jid>/cancel")
def api_job_cancel(jid: str):
    return jok(cancelled=exporter.manager.cancel(jid))


@app.post("/api/reveal")
def api_reveal():
    """在资源管理器里打开目录或选中文件"""
    data = request.get_json(silent=True) or {}
    raw = (data.get("path") or "").strip()
    if not raw:
        return jerr("请提供路径")
    p = Path(raw)
    if not p.exists():
        return jerr(f"路径不存在：{raw}")
    try:
        if p.is_dir():
            os.startfile(str(p))                     # noqa: S606 - 用户主动点的按钮
        else:
            os.startfile(str(p.parent))
    except Exception as e:
        return jerr(f"打开失败：{e}")
    return jok(path=str(p))


# ---------- 设置 / 选择框 ----------

@app.get("/api/config")
def api_config_get():
    return jok(config=config.load(), export_dir=str(config.export_dir()))


@app.post("/api/config")
def api_config_set():
    patch = request.get_json(silent=True) or {}
    cfg = config.save(patch)
    # 换了 ffmpeg 路径要重新探测
    if "ffmpeg_path" in patch or "ffprobe_path" in patch:
        ffmpeg_bin.clear_cache()
    return jok(config=cfg, ok_ffmpeg=ffmpeg_bin.available())


@app.post("/api/pick")
def api_pick():
    """
    调系统的文件/目录选择对话框。

    为什么必须放在后端：浏览器的 showDirectoryPicker 只返回一个句柄，
    拿不到「路径字符串」，后端没法用它写文件。所以选目录这个动作
    只能由 Python 弹 Windows 原生对话框来完成。

    Tk 在主线程之外创建窗口有小概率焦点问题，所以外面套了超时；
    真出问题的话，前端还有「直接输入路径」的兜底。
    """
    data = request.get_json(silent=True) or {}
    kind = data.get("kind") or "dir"
    initial = data.get("initial") or ""
    result: dict = {"ok": False, "path": ""}

    def worker():
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            root.update()
            try:
                if kind == "file":
                    path = filedialog.askopenfilename(
                        title="选择 ffmpeg.exe",
                        filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
                        initialdir=initial or "",
                    )
                else:
                    path = filedialog.askdirectory(
                        title="选择导出目录",
                        initialdir=initial or str(config.export_dir()),
                    )
            finally:
                root.destroy()
            result["path"] = path or ""
            result["ok"] = bool(path)
        except Exception as e:
            result["error"] = f"{type(e).__name__}: {e}"

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=180)

    if th.is_alive():
        return jerr("选择窗口超时未响应，可以直接手动输入路径")
    if result.get("error"):
        return jerr("无法打开系统对话框：" + result["error"])
    if not result["ok"]:
        return jok(cancelled=True, path="")
    return jok(path=result["path"])


# ---------- 心跳 / 退出 ----------

_state = {
    "last_active": time.time(),
    "exit_timer": None,
    "shutting_down": False,
}
_state_lock = threading.Lock()

IDLE_TIMEOUT = 30 * 60      # 30 分钟完全没动静就退出
BYE_GRACE = 90              # 关掉页面后的宽限期（秒）


def _touch():
    with _state_lock:
        _state["last_active"] = time.time()
        t = _state["exit_timer"]
        if t is not None:
            t.cancel()
            _state["exit_timer"] = None


@app.before_request
def _before():
    if request.path.startswith("/api/"):
        _touch()
    # 写操作的来源校验：挡掉「别的网页偷偷打本机接口」。
    #
    # 场景：服务监听 127.0.0.1，浏览器里任何站点都能往这个地址发
    # no-cors 的 POST（不需要任何权限），于是 /api/shutdown、/api/reveal
    # 这类不需要请求体的接口就能被恶意页面触发 —— 轻则把工具关掉，
    # 重则让它在资源管理器里打开任意目录。
    #
    # 判断依据：浏览器发起的跨站请求一定带 Origin（或至少 Referer），
    # 而且指向的是那个恶意站点的域名。同源请求带的是本服务的地址，
    # 本机脚本（测试、curl、单实例探测）则两者都不带。
    # 所以规则是：带了 Origin/Referer 就必须是本服务自己的地址。
    if request.method in ("POST", "PUT", "PATCH", "DELETE") \
            and request.path.startswith("/api/"):
        src = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if src and not _is_self_origin(src):
            return jsonify({
                "ok": False,
                "error": "请求来源校验失败：这个接口不接受其他网页发起的跨站请求",
            }), 403


def _is_self_origin(url: str) -> bool:
    """url 的主机部分是不是本服务（127.0.0.1 / localhost 的同一端口）"""
    from urllib.parse import urlparse
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return False
    if not host:
        return False
    own = (request.host or "").lower()
    if host == own:
        return True
    # 127.0.0.1 和 localhost 指向同一个服务，互相也算同源
    def split(h):
        name, _, port = h.partition(":")
        return name, port
    hn, hp = split(host)
    on, op = split(own)
    loop = {"127.0.0.1", "localhost", "[::1]"}
    return hn in loop and on in loop and hp == op


@app.route("/api/ping", methods=["GET", "POST"])
def api_ping():
    """
    存活探测。

    同时支持 GET 和 POST 是必须的：单实例检测用 urllib 发的是 GET，
    如果这里只挂 POST，就会返回 405 —— 探测函数拿到非 200 就判定
    「没有实例在跑」，于是又启一个服务。这个 bug 很难从现象上看出来
    （表现得就像单实例检测没写对），所以两种方法都留着。
    """
    return jok(alive=True, app=config.APP_ID, uptime=round(time.time() - START_TIME, 1))


@app.post("/api/bye")
def api_bye():
    """
    页面关闭时前端用 sendBeacon 打一下这里。

    不能立刻退 —— 刷新页面、开新标签也会触发关闭事件。
    所以给 90 秒宽限，期间只要有请求就取消退出。
    """
    with _state_lock:
        if _state["shutting_down"]:
            return jok()
        old = _state["exit_timer"]
        if old is not None:
            old.cancel()
        timer = threading.Timer(BYE_GRACE, _graceful_exit, kwargs={"reason": "页面已关闭"})
        timer.daemon = True
        timer.start()
        _state["exit_timer"] = timer
    return jok(grace=BYE_GRACE)


@app.post("/api/shutdown")
def api_shutdown():
    """界面上点「退出程序」就走这里"""
    threading.Thread(target=_graceful_exit, kwargs={"reason": "用户退出", "delay": 0.4},
                     daemon=True).start()
    return jok(bye=True)


def _graceful_exit(reason: str = "", delay: float = 0.2) -> None:
    with _state_lock:
        if _state["shutting_down"]:
            return
        _state["shutting_down"] = True

    time.sleep(delay)
    try:
        exporter.manager.cancel_all()
    except Exception:
        pass
    # 给导出线程一点时间收尾，避免留下半张图
    time.sleep(0.3)
    try:
        tempspace.cleanup_all()
    except Exception:
        pass
    # 必须在这里显式清 instance.json：
    # 下面用的是 os._exit(0)，它会直接结束进程、跳过 atexit 注册的清理函数。
    # 不清的话，下次启动会读到一个指向死端口的记录，白等几秒重试。
    _clear_instance()
    try:
        if SERVER is not None:
            SERVER.shutdown()
    except Exception:
        pass
    time.sleep(0.2)
    os._exit(0)


def _idle_watchdog() -> None:
    """兜底：万一 bye 没发出来（比如浏览器直接崩了），也不能一直挂着"""
    while True:
        time.sleep(60)
        with _state_lock:
            idle = time.time() - _state["last_active"]
            shutting = _state["shutting_down"]
        if not shutting and idle > IDLE_TIMEOUT:
            _graceful_exit(reason="长时间无操作", delay=0)


# ============================================================
# 启动
# ============================================================

SERVER = None
START_TIME = time.time()

# 端口策略：从 18765 起往后找。
# 必须 > 15000 —— 这台机器的 Windows 动态端口范围是 1024-15000，
# 落在该区间的端口随时会被系统拿去当出站连接的临时源端口，
# 之后 bind 会以 WinError 10013 失败，而端口上并没有人监听，很难排查。
PREFERRED_PORT = 18765
PORT_SPAN = 60


def pick_port(preferred: int = PREFERRED_PORT, span: int = PORT_SPAN) -> int:
    """
    找一个能绑的端口。

    必须 > 15000：这台机器的动态端口范围是 1024-15000，
    落在这个区间会被系统拿去当临时源端口，bind 会失败。

    ⚠️ 这里**绝对不能**给探测用的 socket 加 SO_REUSEADDR。
    Windows 的 SO_REUSEADDR 是「允许抢占一个已被别人监听的端口」，
    不是 Linux 那种「复用 TIME_WAIT」的意思。加了它，第二个实例在
    18765 已经被监听的情况下依然 bind 成功，于是两个服务同时监听同一个端口，
    请求会随机落到其中一个 —— 会话在 A 建立、请求打到 B，就报「会话不存在」。
    实测踩过：用户双击两次，netstat 里两个 PID 都 LISTENING 18765。
    """
    for p in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError(f"{preferred} 起连续 {span} 个端口都被占用了，请关掉一些程序再试")


def _port_open(port: int, timeout: float = 0.12) -> bool:
    """
    端口上有没有人在听。

    比直接发 HTTP 快得多：本机未监听的端口会立刻回 RST，
    connect_ex 马上返回非 0，不用等超时。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        try:
            return s.connect_ex(("127.0.0.1", port)) == 0
        except OSError:
            return False


def _ping(port: int, timeout: float = 0.5) -> bool:
    """
    探测某个端口上是不是本程序。

    ⚠️ 必须显式禁用代理（ProxyHandler({})）。
    默认情况下 urllib 会读 HTTP_PROXY / HTTPS_PROXY 环境变量，
    如果用户机器上配了代理（Clash、公司代理之类），访问 127.0.0.1
    的请求也会被塞进代理，然后失败 —— 单实例检测就会误判成
    「没有实例在跑」，于是又起一个服务、又多一份临时目录。

    实测踩过这个坑：本机 HTTP_PROXY 指向沙箱代理，导致第二个实例
    没复用、反而占了 18766。
    """
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as r:
            if r.status != 200:
                return False
            body = r.read(4096)
    except Exception:
        return False

    # 只看状态码不够。本机可能跑着别的本地工具，它们也提供 /api/ping
    # 且返回 200 —— 实测机器上的「项目管家」就是这样，结果本程序被误判成
    # 「已经有实例在跑」，新进程直接退出，浏览器却被指到别人家的服务上，
    # 表现为「双击没反应 / 打开的是另一个界面」。
    # 所以必须核对返回内容：我们的 ping 一定带 alive=true。
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return False
    if not isinstance(data, dict) or data.get("alive") is not True:
        return False
    # 对方若声明了 app 名，必须对得上（老版本实例没有这个字段，放行）
    name = data.get("app")
    return name in (None, config.APP_ID)


def _instance_file() -> Path:
    return config.data_dir() / "instance.json"


def _find_running() -> str:
    """
    单实例检查：如果已经有一个在跑，就别再起一个。

    直接复用已有实例的地址，只新开一个浏览器标签。
    免得用户双击两次就多出一份临时目录、多占几 GB。

    ⚠️ 性能陷阱（这就是「打开要等 5 秒」的真凶，2026-11-01 实测）：
        这台机器上连 127.0.0.1 的**未监听端口不会立刻回 RST**，
        connect_ex 返回的是 10035(WSAEWOULDBLOCK，即超时) 而不是
        10061(WSAECONNREFUSED)。大概是火绒的网络防护在中间拦了一道。
        后果：每个空端口的探测都要等满超时。

        旧实现是「串行扫 60 个端口 + 3 次 ping 重试」，实测：
            3 x _ping(1.0s) + 2 x sleep(1.0s) + 60 x _port_open(0.12s)
          = 约 12.3 秒

    改法三条：
        1. instance.json 不存在 -> 说明上次是正常退出的（退出时会删它），
           只有「被强杀/崩溃」才会残留。这种情况直接跳过等待。
        2. 有记录 -> 只探这一个端口，先用 connect 筛，再发 HTTP。
        3. 兜底扫描 -> 60 个端口并发探，总耗时约等于单次超时（~130ms），
           而不是 60 倍。
    """
    port = 0
    started = 0.0
    have_record = False
    try:
        f = _instance_file()
        if f.exists():
            info = json.loads(f.read_text(encoding="utf-8"))
            port = int(info.get("port") or 0)
            started = float(info.get("started") or 0)
            have_record = bool(port)
    except Exception:
        port, started, have_record = 0, 0.0, False

    if have_record:
        # 记录很新 = 另一个实例可能还在启动途中（比如另一个 exe 正在解压），
        # 给它 4 秒窗口，用 connect 轮询而不是长 sleep
        wait_until = time.time() + (4.0 if time.time() - started < 30 else 0.0)
        while True:
            if _port_open(port, timeout=0.15) and _ping(port, timeout=0.6):
                return f"http://127.0.0.1:{port}/"
            if time.time() >= wait_until:
                break
            time.sleep(0.15)
        # 端口已经没人听了 = 记录是上次被强杀留下的残骸，清掉
        try:
            _instance_file().unlink()
        except OSError:
            pass

    # 兜底：instance.json 丢了但实例其实还活着（手工删过数据目录之类）。
    # 必须并发 —— 串行扫 60 个空端口在这台机器上要 7.8 秒
    return _scan_open_ports()


def _scan_open_ports() -> str:
    """并发扫端口段，找出真正是「本程序」在监听的那个"""
    from concurrent.futures import ThreadPoolExecutor

    ports = list(range(PREFERRED_PORT, PREFERRED_PORT + PORT_SPAN))

    def probe(p: int) -> int:
        return p if _port_open(p, timeout=0.15) else 0

    try:
        with ThreadPoolExecutor(max_workers=len(ports)) as ex:
            alive = [p for p in ex.map(probe, ports) if p]
    except Exception:
        return ""

    for p in alive:
        if _ping(p, timeout=0.6):
            return f"http://127.0.0.1:{p}/"
    return ""


def _write_instance(port: int) -> None:
    try:
        _instance_file().write_text(
            json.dumps({"pid": os.getpid(), "port": port, "started": time.time()}),
            encoding="utf-8",
        )
    except OSError:
        pass


def _clear_instance() -> None:
    try:
        f = _instance_file()
        if not f.exists():
            return
        info = json.loads(f.read_text(encoding="utf-8"))
        # 只清自己的，别把别人的清了
        if int(info.get("pid") or 0) == os.getpid():
            f.unlink()
    except Exception:
        pass


def _setup_streams() -> None:
    """
    打包成 --windowed 的 exe 之后，sys.stdout / sys.stderr 是 None，
    任何 print 都会抛 AttributeError —— 程序直接闪退，而且因为没控制台
    连错误都看不到。所以先把它们指到一个日志文件：
    既不会崩，出问题时用户也能把 app.log 发过来。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        f = open(config.data_dir() / "app.log", "w", encoding="utf-8", buffering=1)
    except OSError:
        try:
            f = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            return
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f


def _open_browser_async(url: str) -> None:
    """
    在后台线程里打开浏览器。

    为什么不在主线程直接调：webbrowser 在无控制台的 windowed 进程里
    偶尔会阻塞（等浏览器进程响应），把启动流程卡住。放线程里就无所谓了。
    """
    def worker():
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True, name="open-browser").start()


def _fatal(msg: str) -> None:
    """无控制台时用系统弹窗报错，否则用户只会看到「双击没反应」"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, config.APP_NAME, 0x10)
    except Exception:
        pass


class _StartupLock:
    """
    启动期的进程互斥（Windows 命名互斥量）。

    要解决的问题：单文件 exe 光解压就要 3~6 秒，这段时间 instance.json 还没写，
    两个实例同时双击时都会判定「没有别人在跑」，然后一起去抢端口。
    而 Windows 的 SO_REUSEADDR 语义是「允许抢占已被监听的端口」（werkzeug 自己也设了），
    结果两个服务同时 LISTENING 同一个端口，请求随机落到其中一个：
    会话在 A 建立、请求打到 B → 报「会话不存在」。实测就是这样：

        TCP 127.0.0.1:18765 LISTENING 40032
        TCP 127.0.0.1:18765 LISTENING 11300

    这个锁把「判断有没有别的实例 → 起服务 → 写 instance.json」串成一段临界区：
    后到的实例会在这里等到前一个写完记录，然后老老实实复用、自己退出。
    """

    WAIT_TIMEOUT = 25.0

    def __init__(self):
        self._handle = None
        self._k32 = None

    def acquire(self) -> bool:
        if os.name != "nt":
            return False        # 其他平台不折腾，靠 instance.json 尽力而为
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)

            h = k32.CreateMutexW(None, False, "Local\\framegrab_single_instance")
            if not h:
                return False
            # WAIT_OBJECT_0=0 拿到了；WAIT_ABANDONED=0x80 前一个实例被强杀，
            # 锁是「被抛弃」状态 —— 同样算拿到，否则强杀一次以后就再也起不来
            r = k32.WaitForSingleObject(h, int(self.WAIT_TIMEOUT * 1000))
            if r in (0, 0x80):
                self._handle, self._k32 = h, k32
                return True
            k32.CloseHandle(h)
        except Exception:
            pass
        return False

    def release(self) -> None:
        if not self._handle:
            return
        try:
            self._k32.ReleaseMutex(self._handle)
            self._k32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


def main() -> int:
    global SERVER

    _setup_streams()

    # 双击 exe 启动时如果带了参数，说明是「把视频拖到图标上」的用法
    argv_path = ""
    for a in sys.argv[1:]:
        p = a.strip().strip('"')
        if p and os.path.isfile(p):
            argv_path = p
            break

    # 从「判断有没有别的实例」到「服务起来 + 写好 instance.json」必须串行，
    # 否则并发双击会变成两个服务抢同一个端口（见 _StartupLock 的说明）
    lock = _StartupLock()
    lock.acquire()
    try:
        existing = _find_running()
        if existing and not argv_path:
            print(f"已经有一个在运行了：{existing}")
            _open_browser_async(existing)
            # 用 os._exit 而不是 return：--windowed 打包后走正常退出路径时，
            # webbrowser / 解释器收尾偶尔会卡住不退（实测会挂到超时被强杀），
            # 这个分支本来就没做什么需要收尾的事，直接退最干脆
            # 0.3 秒足够 webbrowser 把新标签派出去（原来是 0.6，白等）
            time.sleep(0.3)
            os._exit(0)

        # ffmpeg 可用性检查要起子进程（实测 160ms），原来同步挡在启动路径上。
        # 它只用来打一行日志，挪到后台，别拖慢「双击到能看见画面」的时间。
        # 页面自己会通过 /api/health 拿到真实状态，不影响功能。
        def _check_ffmpeg_later():
            if not ffmpeg_bin.available():
                print("警告：没找到 ffmpeg，页面会显示安装引导")
        threading.Thread(target=_check_ffmpeg_later, daemon=True).start()

        tempspace.cleanup_stale()
        atexit.register(_clear_instance)
        atexit.register(tempspace.cleanup_all)

        port = pick_port()
        URL = f"http://127.0.0.1:{port}/"
        if argv_path:
            URL += "?open=" + _url_quote(argv_path)

        from werkzeug.serving import make_server

        SERVER = make_server("127.0.0.1", port, app, threaded=True)
        _write_instance(port)
    finally:
        # 服务已经起来了（或已经失败），后面的实例可以进来做判断了
        lock.release()

    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    threading.Thread(target=_idle_watchdog, daemon=True).start()

    print(f"{config.APP_NAME} 已启动：{URL}")
    print("关闭窗口或在本页点「退出程序」即可结束。")
    # 等 serve_forever 线程真正进 accept 循环，否则浏览器可能在服务能应答之前
    # 就去连，页面直接白屏。（make_server 已经完成 bind+listen，0.12 秒足够）
    time.sleep(0.12)
    _open_browser_async(URL)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        _graceful_exit(reason="Ctrl+C")


def _url_quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback
        tb = traceback.format_exc()
        _fatal(f"启动失败：\n\n{tb[-900:]}")
        raise
