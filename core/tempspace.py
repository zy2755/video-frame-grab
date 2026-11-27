# -*- coding: utf-8 -*-
"""
tempspace.py —— 上传视频的临时空间管理

为什么这么讲究：拖进来看的视频可能几个 GB，用户不会想着「一会儿记得清」。
所以清理必须做四层，任何一层漏了都会在某天变成「C 盘莫名其妙少了几十 G」。

  1. 换视频 / 关会话   -> 删掉上一个会话的目录
  2. 点「退出程序」     -> 删全部
  3. 正常退出（atexit） -> 删全部
  4. 程序崩溃/断电      -> 下次启动时清扫 24 小时前的残留

另外还有一个总量水位：超过 20GB 就按修改时间从旧到新删。
"""
from __future__ import annotations

import os
import shutil
import time
import uuid
from pathlib import Path

from . import config

# 单个会话总容量水位（字节）
MAX_TOTAL_BYTES = 20 * 1024 * 1024 * 1024      # 20GB
# 启动清扫的年龄阈值（秒）
STALE_AFTER = 24 * 3600


def new_sid() -> str:
    """会话 id：短、唯一、可安全用于目录名"""
    return uuid.uuid4().hex[:12]


def session_dir(sid: str) -> Path:
    d = config.temp_root() / _safe_sid(sid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_sid(sid: str) -> str:
    """防止路径穿越：只允许字母数字"""
    s = "".join(c for c in str(sid) if c.isalnum())
    if not s:
        raise ValueError("非法会话 id")
    return s[:32]


def guess_extension(name: str) -> str:
    """从原始文件名取扩展名，非法则回退 .mp4"""
    ext = os.path.splitext(name)[1].lower()
    if 1 < len(ext) <= 10 and ext[1:].isalnum():
        return ext
    return ".mp4"


def target_path(sid: str, original_name: str) -> Path:
    """
    上传文件落盘位置。

    用固定名 source{ext} 而不是原始文件名：原始名里可能有
    【】「」! 等字符，虽然 Windows 支持，但让 ffmpeg 反复处理这种路径
    没必要冒险。原始名单独存到 meta.json 里，导出命名时再取出来用。
    """
    d = session_dir(sid)
    return d / ("source" + guess_extension(original_name))


def free_space(path: Path) -> int:
    """目标盘剩余空间（字节）"""
    try:
        p = path
        while not p.exists() and p.parent != p:
            p = p.parent
        return shutil.disk_usage(str(p)).free
    except Exception:
        return 0


def check_space(path: Path, need_bytes: int) -> tuple[bool, str]:
    """上传前检查磁盘够不够。宁可提前拦住，也别写到一半 disk full"""
    free = free_space(path)
    if free <= 0:
        return True, ""      # 拿不到就不拦，别误伤
    if free < need_bytes * 1.1:
        return False, (
            f"磁盘空间不足：需要约 {need_bytes / 1024**3:.1f} GB，"
            f"当前剩余 {free / 1024**3:.1f} GB"
        )
    return True, ""


def cleanup_session(sid: str) -> None:
    """删掉一个会话的临时文件"""
    try:
        d = config.temp_root() / _safe_sid(sid)
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def cleanup_all() -> None:
    """删掉整个临时根目录下的所有内容（保留根目录本身）"""
    try:
        root = config.temp_root()
        for child in root.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def cleanup_stale() -> int:
    """启动时清扫：删掉 24 小时前的残留，返回清理的目录数"""
    n = 0
    try:
        if not config.load().get("startup_cleanup", True):
            return 0
        root = config.temp_root()
        now = time.time()
        for child in root.iterdir():
            try:
                if now - child.stat().st_mtime > STALE_AFTER:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink()
                    n += 1
            except OSError:
                continue
    except Exception:
        pass
    return n


def enforce_quota(keep_sid: str = "") -> int:
    """总量超过水位时，按修改时间从旧到新删（跳过当前会话）"""
    freed = 0
    try:
        root = config.temp_root()
        entries = []
        total = 0
        for child in root.iterdir():
            try:
                st = child.stat()
                size = _dir_size(child) if child.is_dir() else st.st_size
                total += size
                entries.append((st.st_mtime, child, size))
            except OSError:
                continue
        if total <= MAX_TOTAL_BYTES:
            return 0
        # 旧的先删
        entries.sort(key=lambda x: x[0])
        for _, child, size in entries:
            if total <= MAX_TOTAL_BYTES:
                break
            if keep_sid and child.name == _safe_sid(keep_sid):
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    continue
            total -= size
            freed += size
    except Exception:
        pass
    return freed


def _dir_size(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                continue
    return total


def stats() -> dict:
    """临时空间用量（给界面上的「已占用」显示）"""
    try:
        root = config.temp_root()
        total = _dir_size(root)
        count = sum(1 for c in root.iterdir() if c.is_dir())
        return {
            "root": str(root),
            "bytes": total,
            "sessions": count,
            "limit_bytes": MAX_TOTAL_BYTES,
            "free_bytes": free_space(root),
        }
    except Exception:
        return {"root": str(config.temp_root()), "bytes": 0, "sessions": 0,
                "limit_bytes": MAX_TOTAL_BYTES, "free_bytes": 0}
