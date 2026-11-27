# -*- coding: utf-8 -*-
"""
ffmpeg_bin.py —— ffmpeg / ffprobe 的定位、校验与进程调用封装

三个关键点：
1. ffmpeg 不内置（gyan full 版单文件就 222MB，打包进去要 +440MB），
   所以启动时要能自动找到它，找不到就给用户明确的引导。
2. 打包成 --windowed 的 exe 后，每次 subprocess 都会闪一个黑框。
   必须加 CREATE_NO_WINDOW，否则抽几十帧会满屏闪。
3. 一律带 -nostdin，防止 ffmpeg 在无控制台环境里等标准输入卡死。
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import config

# Windows 下创建无窗口进程。这个常量在 subprocess 里没有现成名字，只能自己写
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 缓存探测结果，避免每次抽帧都去扫 PATH
_found: dict[str, str | None] = {}

# Windows 上 ffmpeg 常见的安装位置（自动探测时依次尝试）
COMMON_DIRS = [
    r"C:\ffmpeg\bin",
    r"C:\Program Files\ffmpeg\bin",
    r"C:\Program Files (x86)\ffmpeg\bin",
    os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\ffmpeg\bin"),
    os.path.expandvars(r"%USERPROFILE%\scoop\shims"),
    os.path.expandvars(r"%ProgramData%\chocolatey\bin"),
]


def _winget_scan(name: str) -> str | None:
    """
    winget 装的包会落在 Packages\\<Publisher.Package>_...\\<版本>\\bin 这种深层目录里，
    不是一个固定路径，只能 glob 扫。
    """
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    if not os.path.isdir(base):
        return None
    pattern = os.path.join(base, "Gyan.FFmpeg*", "**", name + (".exe" if os.name == "nt" else ""))
    try:
        hits = glob.glob(pattern, recursive=True)
    except Exception:
        return None
    # 优先 gyan.dev 的 full build（功能最全）
    hits.sort(key=lambda p: (0 if "gyan" in p.lower() else 1, len(p)))
    for h in hits:
        if os.path.isfile(h):
            return h
    return None


def _validate(path: str, exe_name: str) -> bool:
    """真正跑一下 -version，确认这个文件能用（防止选到同名但坏掉的文件）"""
    try:
        r = run([path, "-version"], timeout=10)
        out = (r.stdout or b"") + (r.stderr or b"")
        return r.returncode == 0 and b"version" in out.lower()
    except Exception:
        return False


def find(name: str = "ffmpeg", force: bool = False) -> str | None:
    """
    找 ffmpeg 或 ffprobe 的可执行文件。返回绝对路径，找不到返回 None。

    顺序：配置里记的路径 -> PATH -> 常见安装目录 -> winget 深层目录
    """
    if not force and name in _found:
        return _found[name]

    exe = name + (".exe" if os.name == "nt" else "")
    cfg = config.load()
    candidates: list[str] = []

    # 1) 用户在界面上手动指定的路径（最高优先级）
    manual = cfg.get("ffmpeg_path" if name == "ffmpeg" else "ffprobe_path") or ""
    if manual:
        candidates.append(manual)

    # 2) 如果配置里指定了 ffmpeg，同目录下的 ffprobe 基本也在，先试这个
    other = cfg.get("ffmpeg_path") or cfg.get("ffprobe_path") or ""
    if other and os.path.isdir(os.path.dirname(other)):
        candidates.append(os.path.join(os.path.dirname(other), exe))

    # 3) PATH
    which = shutil.which(name)
    if which:
        candidates.append(which)

    # 4) 常见目录
    for d in COMMON_DIRS:
        candidates.append(os.path.join(d, exe))

    # 5) winget 深层目录
    wg = _winget_scan(name)
    if wg:
        candidates.append(wg)

    for c in candidates:
        if c and os.path.isfile(c) and _validate(c, exe):
            _found[name] = c
            return c

    _found[name] = None
    return None


def clear_cache() -> None:
    _found.clear()


def available() -> bool:
    """ffmpeg 和 ffprobe 是否都就位"""
    return bool(find("ffmpeg") and find("ffprobe"))


def _popen(cmd: list[str], **kw) -> subprocess.Popen:
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,       # 无控制台时绝不能让它等输入
        creationflags=CREATE_NO_WINDOW,  # 关键：不闪黑框
        **kw,
    )


def run(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    """跑一个命令并收集输出（二进制，不做文本解码，避免编码炸）"""
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
        timeout=timeout,
    )


def run_text(cmd: list[str], timeout: float = 60) -> tuple[int, str, str]:
    """跑命令并返回 (returncode, stdout, stderr) 文本（utf-8 + replace，永不抛编码异常）"""
    r = run(cmd, timeout=timeout)
    return (
        r.returncode,
        (r.stdout or b"").decode("utf-8", "replace"),
        (r.stderr or b"").decode("utf-8", "replace"),
    )


def popen(cmd: list[str], bufsize: int = -1) -> subprocess.Popen:
    """需要流式读取时用（比如导出进度、二进制抽帧）"""
    return _popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=bufsize,
    )


def missing_help() -> dict:
    """给前端的「找不到 ffmpeg」提示信息"""
    return {
        "missing": True,
        "message": "未找到 ffmpeg，无法抽帧。ffmpeg 是这个工具的解码引擎，需要单独安装。",
        "winget_cmd": "winget install Gyan.FFmpeg",
        "download_url": "https://www.gyan.dev/ffmpeg/builds/",
    }
