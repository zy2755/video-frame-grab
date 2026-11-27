# -*- coding: utf-8 -*-
"""
verify_frames.py —— 抽帧精度验证（项目验收线）

做法：对同一个帧号 N，用两条完全不同的路径各抽一次，比对结果。

  快路径  ：-ss (N-0.5)/fps 前置  → 只解码几十帧，目标是「快且准」
  金标准  ：select='eq(n,N)'     → 从头全解码，帧号绝对正确，目标是「慢但一定对」

两者输出的 PNG 如果 MD5 完全相同，就证明快路径抽出来的确实是第 N 帧 ——
这比「看上去差不多」强得多，是能直接写在验收报告里的证据。

用法：
    py tools/verify_frames.py "D:\\video.mp4" --fps 24 --frames 0,1,371,2160

不指定 --frames 时，自动取 首帧/第1帧/中间几帧/末帧。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

# 允许以脚本方式直接运行（py tools/verify_frames.py）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import ffmpeg_bin, probe  # noqa: E402
from core.frame_index import FrameIndex  # noqa: E402

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def run_ff(cmd: list[str]) -> tuple[bytes, str]:
    """跑 ffmpeg，返回 (stdout 二进制, stderr 文本)"""
    r = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
        timeout=1800,
    )
    return r.stdout or b"", (r.stderr or b"").decode("utf-8", "replace")


def parse_showinfo(err: str) -> dict:
    """从 stderr 里捞第一帧的 pts_time / checksum / 尺寸"""
    info = {}
    for line in err.splitlines():
        if "Parsed_showinfo" not in line:
            continue
        if "n:" not in line:
            continue
        for token in line.split():
            if token.startswith("pts_time:"):
                try:
                    info["pts_time"] = float(token.split(":", 1)[1])
                except ValueError:
                    pass
            elif token.startswith("checksum:"):
                info["checksum"] = token.split(":", 1)[1]
            elif token.startswith("s:") and "x" in token:
                info["size"] = token[2:]
        if "pts_time" in info:
            break
    return info


def extract_fast(src: str, t_abs: float) -> tuple[bytes, dict]:
    """快路径：-ss 前置 + 精确 seek"""
    ff = ffmpeg_bin.find("ffmpeg")
    cmd = [
        ff, "-hide_banner", "-nostdin", "-loglevel", "info",
        "-copyts",                     # 让 showinfo 打印原始 pts 而不是 seek 后归零的
        "-seek_timestamp", "1",
        "-ss", f"{t_abs:.6f}",
        "-i", src,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-frames:v", "1", "-fps_mode", "passthrough",
        "-vf", "showinfo",
        "-f", "image2pipe", "-c:v", "png", "-",
    ]
    data, err = run_ff(cmd)
    return data, parse_showinfo(err)


def extract_gold(src: str, n: int) -> tuple[bytes, dict]:
    """金标准：全解码到第 n 帧"""
    ff = ffmpeg_bin.find("ffmpeg")
    cmd = [
        ff, "-hide_banner", "-nostdin", "-loglevel", "info",
        "-copyts",
        "-i", src,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", f"select='eq(n\\,{n})',showinfo",
        "-frames:v", "1", "-fps_mode", "passthrough",
        "-f", "image2pipe", "-c:v", "png", "-",
    ]
    data, err = run_ff(cmd)
    return data, parse_showinfo(err)


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest() if b else "-"


def gold_many(src: str, frames: list[int]) -> list[bytes]:
    """
    金标准批量版：一趟全解码，用 select 挑出所有目标帧。

    比逐帧跑 select 快得多 —— 全解码一次约 2 秒，而逐帧跑 N 次就是 N 倍。
    校验分块路径时必须用这个，否则验一次要几分钟。
    """
    ff = ffmpeg_bin.find("ffmpeg")
    sel = "+".join(f"eq(n\\,{n})" for n in frames)
    cmd = [
        ff, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", src,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", f"select='{sel}'",
        "-frames:v", str(len(frames)),
        "-fps_mode", "passthrough",
        "-f", "image2pipe", "-c:v", "png", "-",
    ]
    data, _err = run_ff(cmd)
    from core.extractor import _split_images
    return _split_images(data, False)


def verify_chunk_path(src: str, idx, total: int, n_sample: int = 45) -> bool:
    """
    验收「分块解码」路径：用导出时真正走的那套分批逻辑抽一批帧，
    再和全解码金标准逐字节比对。

    为什么必须单独验：分块是「一个进程解码一段、用 select 挑出中间几帧」，
    它的正确性依赖一个强假设 —— -ss 之后的第一个帧就是段首帧（所以段内
    n=0 等于段首）。这个假设一旦不成立，抽出来的图会整体错位，但画面
    看上去完全正常，肉眼根本发现不了。

    取样必须是「窗口内密集」，不能是「全片均匀」：分块只在目标帧跨距
    小于关键帧间隔时才触发，均匀撒满全片时跨距会远超关键帧间隔，分批
    逻辑全部选 seek —— 跑完一片绿，但压根没验到分块。70 分钟的片子
    均匀取 45 帧 = 每 94 秒一帧，正是这个坑（脚本会提示但不会失败）。
    所以在几个位置各取一小段，段内每 1 秒一张，跨距只有一帧密集度。
    """
    from core import extractor
    from core.exporter import ExportTask

    fps = idx.fps
    kf_frames = max(1.0, idx.keyframe_gap() * fps)
    # 段内取样间隔：关键帧间隔太短时（< 1.5 秒）得再密一点才落在同一 GOP
    step_s = 1.0 if kf_frames >= fps * 1.5 else 0.5
    per_window = max(4, n_sample // 3)
    # 开头 / 中段 / 接近片尾各一段，保证段首落在不同位置
    ratios = (0.04, 0.50, 0.90)

    frames: list[int] = []
    batches: list[dict] = []
    for ratio in ratios:
        base_n = min(total - 1, int(total * ratio))
        wf = [base_n + int(i * step_s * fps) for i in range(per_window)]
        wf = sorted({n for n in wf if 0 <= n < total})
        if len(wf) < 2:
            continue
        frames.extend(wf)
        # 每个窗口单独分批，免得一个批横跨两个窗口、跨距巨大退化成 seek
        t = ExportTask("verify", src, idx, {"mode": "list", "frames": wf})
        batches.extend(t.plan_batches(wf))

    frames.sort()
    print("=" * 74)
    print(f"分块路径验证：{len(frames)} 帧，{len(ratios)} 个窗口密集取样"
          f"（段内每 {step_s:g} 秒一张）")
    print("=" * 74)

    kinds = {}
    for b in batches:
        kinds[b["kind"]] = kinds.get(b["kind"], 0) + 1
    chunked = sum(len(b["frames"]) for b in batches if b["kind"] == "chunk")
    print(f"分批结果：{len(batches)} 批 {kinds}，其中 {chunked} 帧走分块")
    if chunked == 0:
        print("✗ 取样没有触发分块路径 —— 本次验收无效，不能算通过")
        return False

    # 走真实代码路径抽 —— 和导出时一模一样，包括传 threads，
    # 也按批并行（导出的线程池就是这么跑的），这样耗时才接近真实导出
    from concurrent.futures import ThreadPoolExecutor

    def run_batch(b) -> list[tuple[int, bytes]]:
        if b["kind"] == "chunk":
            offs = [n - b["base"] for n in b["frames"]]
            imgs = extractor.extract_many(
                src, idx.t_abs_of(b["base"]), offs, threads=2,
            )
            return list(zip(b["frames"], imgs))
        return [(n, extractor.extract_bytes(src, idx.t_abs_of(n), threads=2))
                for n in b["frames"]]

    got: dict[int, bytes] = {}
    t0 = time.perf_counter()
    workers = max(1, min(8, len(batches)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for pairs in ex.map(run_batch, batches):
            got.update(pairs)
    t_new = time.perf_counter() - t0

    t0 = time.perf_counter()
    gold = gold_many(src, frames)
    t_gold = time.perf_counter() - t0

    if len(gold) != len(frames):
        print(f"✗ 金标准只拿到 {len(gold)} 张，期望 {len(frames)} 张 —— 无法比对")
        return False

    bad = []
    for n, g in zip(frames, gold):
        a = got.get(n, b"")
        if not a or md5(a) != md5(g):
            bad.append((n, md5(a)[:12], md5(g)[:12]))
    ok_all = not bad

    if bad:
        print(f"\n✗ 有 {len(bad)} 帧不一致：")
        for n, a, b in bad:
            print(f"    帧 {n:>5}  分块 {a}  金标准 {b}")
    else:
        print(f"✓ {len(frames)} 帧全部一致")

    print(f"\n分块抽取 {t_new*1000:.0f}ms（{len(frames)/max(1e-9,t_new):.1f} 帧/秒）"
          f"   金标准全解码 {t_gold*1000:.0f}ms")
    print()

    if ok_all:
        print("分块路径结论：全部通过。分块抽出的每一张都与全解码金标准逐字节相同。")
    else:
        print("分块路径结论：存在不一致！分块逻辑的段内帧号假设可能已失效。")
    return ok_all


def main() -> int:
    ap = argparse.ArgumentParser(description="抽帧精度验证：快路径 vs 全解码金标准")
    ap.add_argument("src", help="视频路径")
    ap.add_argument("--fps", type=float, default=None, help="不填则自动探测")
    ap.add_argument("--frames", default="", help="帧号列表，逗号分隔；留空自动选")
    ap.add_argument("--chunk-samples", type=int, default=45,
                    help="分块路径验证的取样帧数（太少会退化成全部 seek，默认 45）")
    args = ap.parse_args()

    if not ffmpeg_bin.available():
        print("找不到 ffmpeg/ffprobe，无法验证")
        return 2

    meta = probe.probe(args.src)
    idx = FrameIndex(meta)
    fps = args.fps or meta["fps"]
    total = idx.total

    # VFR 时必须先建真实时间戳表，否则用平均帧率算出来的位置会漂
    if meta["var_frame_rate"]:
        st = idx.build_vfr_index(args.src)
        total = idx.total
        print(f"[VFR] 帧表构建状态：{st}"
              + (f"（{idx.pts_error}）" if st == "failed" else f"，实际 {total} 帧"))

    print("=" * 74)
    print(f"视频   : {meta['name']}")
    print(f"规格   : {meta['display_width']}x{meta['display_height']} "
          f"{meta['codec']} {meta['fps_str']}fps  {meta['duration']:.3f}s  "
          f"共 {total} 帧  rotation={meta['rotation']}")
    print(f"VFR    : {'是 —— ' + meta['vfr_reason'] if meta['var_frame_rate'] else '否（CFR）'}")
    print("=" * 74)

    if args.frames.strip():
        frames = [int(x) for x in args.frames.split(",") if x.strip()]
    else:
        cand = [0, 1, 371, total // 3, total // 2, total - 2, total - 1]
        frames = sorted({max(0, min(f, total - 1)) for f in cand})

    print(f"{'帧号':>7} {'路径':<6} {'耗时':>7} {'pts_time':>12} {'checksum':>10} {'MD5':<10} 结果")
    print("-" * 74)

    all_ok = True
    for n in frames:
        t_abs = idx.t_abs_of(n)

        t0 = time.perf_counter()
        fast_png, fast_info = extract_fast(args.src, t_abs)
        t_fast = time.perf_counter() - t0

        t0 = time.perf_counter()
        gold_png, gold_info = extract_gold(args.src, n)
        t_gold = time.perf_counter() - t0

        ok = bool(fast_png) and md5(fast_png) == md5(gold_png)
        all_ok = all_ok and ok

        print(f"{n:>7} {'快':<6} {t_fast*1000:>6.0f}ms {fast_info.get('pts_time', -1):>12.6f} "
              f"{fast_info.get('checksum','-'):>10} {md5(fast_png)[:8]:<10} {'✓' if ok else '✗'}")
        print(f"{'':>7} {'金标准':<6} {t_gold*1000:>6.0f}ms {gold_info.get('pts_time', -1):>12.6f} "
              f"{gold_info.get('checksum','-'):>10} {md5(gold_png)[:8]:<10}")

        if not ok:
            # 失败时给出诊断线索：pts 差多少，对应几帧
            fp = fast_info.get("pts_time")
            gp = gold_info.get("pts_time")
            if fp is not None and gp is not None:
                print(f"        ↑ 偏差 {fp - gp:+.6f}s ≈ {(fp - gp) * fps:+.2f} 帧")
            else:
                print("        ↑ 有一边没抽到图")
        print("-" * 74)

    print()
    per_frame_ok = all_ok
    if per_frame_ok:
        print("逐帧路径结论：全部通过。快路径抽出的每一张都与全解码金标准逐字节相同。")
    else:
        print("逐帧路径结论：存在不一致，定位公式需要复查。")
    print()

    # 分块路径单独验收（导出走的就是这条路，不能只验逐帧那条）
    chunk_ok = verify_chunk_path(args.src, idx, total, args.chunk_samples)

    print("=" * 74)
    print(f"总览：逐帧路径 {'通过' if per_frame_ok else '失败'}"
          f" / 分块路径 {'通过' if chunk_ok else '失败'}")
    print(json.dumps({"ok": per_frame_ok and chunk_ok,
                      "per_frame_ok": per_frame_ok,
                      "chunk_ok": chunk_ok,
                      "frames": frames}, ensure_ascii=False))
    return 0 if (per_frame_ok and chunk_ok) else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
