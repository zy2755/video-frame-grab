# -*- coding: utf-8 -*-
"""
config.py —— 配置读写

配置文件放在 %LOCALAPPDATA%\\framegrab\\config.json。
为什么不放程序目录：打包成 exe 后可能被放到 Program Files（只读），
而且用户配置本来就应该跟程序分离，卸载重装不丢设置。
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

APP_ID = "framegrab"          # 内部标识（英文，避免个别工具对中文路径处理不完善）
APP_NAME = "抽帧小工具"        # 展示名


def app_dir() -> Path:
    """程序根目录（兼容 PyInstaller onefile 解压到临时目录的情况）"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base)
    return Path(__file__).resolve().parent.parent


def web_dir() -> Path:
    """前端静态文件目录"""
    return app_dir() / "web"


def data_dir() -> Path:
    """用户数据目录：%LOCALAPPDATA%\\framegrab"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / APP_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def temp_root() -> Path:
    """
    上传视频的临时目录。

    刻意不用 %TEMP%：清理软件 / 存储感知可能中途把它清空，
    5GB 传到一半被删会很难看。放 LocalAppData 下自己管。
    """
    d = data_dir() / "temp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_export_dir() -> Path:
    """默认导出目录：图片\\视频帧提取"""
    home = Path(os.path.expanduser("~"))
    d = home / "Pictures" / "视频帧提取"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        d = home / "视频帧提取"
        d.mkdir(parents=True, exist_ok=True)
    return d


CONFIG_PATH = data_dir() / "config.json"

# 默认配置。键名用英文（内部），值里的路径是给用户看的
DEFAULTS = {
    "ffmpeg_path": "",            # 空 = 自动探测
    "ffprobe_path": "",
    "last_export_dir": "",        # 空 = default_export_dir()
    "jpg_quality": 2,             # ffmpeg -q:v，2 最好、31 最差
    "last_format": "png",         # png | jpg
    "open_after_export": True,    # 导出后自动打开文件夹
    "frame_base": 0,              # 帧号基数：0（对齐 ffmpeg）或 1
    "startup_cleanup": True,      # 启动时清扫 24 小时前的残留临时文件
}

_lock = threading.Lock()
_cache: dict | None = None


def load() -> dict:
    """读配置（带缓存），缺的键用默认值补齐"""
    global _cache
    with _lock:
        if _cache is not None:
            return dict(_cache)
        cfg = dict(DEFAULTS)
        try:
            if CONFIG_PATH.exists():
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    # 只接受已知键，避免污染
                    for k in DEFAULTS:
                        if k in raw:
                            cfg[k] = raw[k]
        except Exception:
            # 配置坏了就当没有，不要让程序起不来
            cfg = dict(DEFAULTS)
        _cache = cfg
        return dict(cfg)


def save(patch: dict) -> dict:
    """合并写入配置，返回最新全量"""
    global _cache
    with _lock:
        cfg = dict(_cache) if _cache else dict(DEFAULTS)
        if _cache is None:
            try:
                if CONFIG_PATH.exists():
                    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        for k in DEFAULTS:
                            if k in raw:
                                cfg[k] = raw[k]
            except Exception:
                pass
        for k, v in (patch or {}).items():
            if k in DEFAULTS:
                cfg[k] = v
        _cache = cfg
        try:
            tmp = CONFIG_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, CONFIG_PATH)   # 原子替换，防写一半断电
        except Exception:
            pass
        return dict(cfg)


def export_dir() -> Path:
    """当前生效的导出目录"""
    cfg = load()
    p = cfg.get("last_export_dir") or ""
    if p:
        try:
            d = Path(p)
            if d.is_dir():
                return d
        except OSError:
            pass
    return default_export_dir()
