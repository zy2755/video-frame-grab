# -*- coding: utf-8 -*-
"""
test_api.py —— 后端接口自检（不需要起服务，用 Flask 的 test_client 直接打）

覆盖：健康检查 → 路径挂载 → 元数据 → 抽帧 → Range 视频流 → 逐帧步进
    → 三种导出模式 → 配置读写 → 打开目录

用法：
    py tools/test_api.py "D:\\some\\video.mp4"
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import app as server  # noqa: E402

PASS = 0
FAIL = 0
DETAIL: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}   {extra}")
        DETAIL.append(f"{name} :: {extra}")
    return cond


def main() -> int:
    src = sys.argv[1] if len(sys.argv) > 1 else ""
    if not src or not os.path.isfile(src):
        print("请给一个存在的视频路径")
        return 2

    c = server.app.test_client()
    sid = ""
    out_dir = tempfile.mkdtemp(prefix="framegrab_test_")

    print("\n[1] 健康检查")
    r = c.get("/api/health")
    h = r.get_json() or {}
    check("/api/health 返回 200", r.status_code == 200, str(r.status_code))
    check("识别到 ffmpeg", bool(h.get("ffmpeg")), str(h)[:200])
    check("识别到 ffprobe", bool(h.get("ffprobe")))

    print("\n[2] 路径挂载（零拷贝）")
    r = c.post("/api/session/path", json={"path": src})
    d = r.get_json() or {}
    check("挂载成功", r.status_code == 200 and d.get("ok"), str(d)[:300])
    info = d.get("session") or {}
    sid = info.get("sid") or ""
    check("拿到 sid", bool(sid))

    print("\n[3] 元数据")
    check("时长 > 0", (info.get("duration") or 0) > 0, str(info.get("duration")))
    check("帧率 > 0", (info.get("fps") or 0) > 0, str(info.get("fps")))
    check("总帧数 > 0", (info.get("index", {}).get("total") or 0) > 0)
    check("显示宽高合理", (info.get("display_width") or 0) > 0 and (info.get("display_height") or 0) > 0,
          f"{info.get('display_width')}x{info.get('display_height')}")
    total = info.get("index", {}).get("total") or 1
    fps = info.get("fps") or 24.0
    print(f"     {info.get('display_width')}x{info.get('display_height')} "
          f"{info.get('codec')} {info.get('fps_str')}fps {total} 帧")

    print("\n[4] 抽帧（按帧号 / 按时间 / 指定宽度）")
    r = c.get(f"/api/frame/{sid}?n=371")
    check("按帧号抽帧 200", r.status_code == 200, f"{r.status_code} {r.data[:100]}")
    check("返回 PNG", r.mimetype == "image/png", r.mimetype)
    check("PNG 内容非空", len(r.data) > 1000, f"{len(r.data)}B")
    check("回传帧号头", r.headers.get("X-Frame-Index") == "371", r.headers.get("X-Frame-Index"))

    # 时间 ↔ 帧号：按实际帧率算，不能写死（24fps 的 15.47 在 30fps 上就是另一帧）
    t_mid = (371 + 0.5) / fps          # 落在第 371 帧正中间，没有边界歧义
    r2 = c.get(f"/api/frame/{sid}?t={t_mid:.6f}")
    check("按时间抽帧 200", r2.status_code == 200, str(r2.status_code))
    check("按时间换算到同一帧", r2.headers.get("X-Frame-Index") == "371",
          f"得到 {r2.headers.get('X-Frame-Index')}（t={t_mid:.6f}）")

    # 帧边界鲁棒性：正好压在第 371 帧的起点上。
    # 小数位要给足：只用 6 位的话，像 17288000/720333 这种分数帧率
    # 会把 371/fps 截短一点点，乘回帧率后差 1e-4 帧，正好掉到上一帧 ——
    # 那测的就不是「边界容差」，而是「测试自己截断数字」了。
    t_edge = 371 / fps
    r2b = c.get(f"/api/frame/{sid}?t={t_edge:.12f}")
    check("帧边界不跳到上一帧", r2b.headers.get("X-Frame-Index") in ("371", "372"),
          f"得到 {r2b.headers.get('X-Frame-Index')}（t={t_edge:.6f}）")

    r3 = c.get(f"/api/frame/{sid}?n=371&w=640&fmt=jpg&q=4")
    check("预览小图返回 JPEG", r3.mimetype == "image/jpeg", r3.mimetype)
    check("预览图更小", len(r3.data) < len(r.data), f"{len(r3.data)} vs {len(r.data)}")

    print("\n[5] Range 视频流（拖动依赖它）")
    r = c.get(f"/api/media/{sid}", headers={"Range": "bytes=0-1023"})
    check("Range 请求返回 206", r.status_code == 206, str(r.status_code))
    check("只返回 1024 字节", len(r.data) == 1024, f"{len(r.data)}B")
    check("Content-Range 正确", "bytes 0-1023/" in (r.headers.get("Content-Range") or ""),
          r.headers.get("Content-Range"))

    print("\n[6] 逐帧步进")
    r = c.post("/api/step", json={"sid": sid, "frame": 100, "delta": -1})
    d = r.get_json() or {}
    check("后退一帧 = 99", d.get("frame") == 99, str(d))
    r = c.post("/api/step", json={"sid": sid, "frame": 0, "delta": -5})
    d = r.get_json() or {}
    check("首帧再退被夹住", d.get("frame") == 0 and d.get("clamped") is True, str(d))
    r = c.post("/api/step", json={"sid": sid, "frame": total - 1, "delta": 5})
    d = r.get_json() or {}
    check("末帧再进被夹住", d.get("frame") == total - 1 and d.get("clamped") is True, str(d))

    print("\n[7] 导出（单帧 / 列表 / 间隔）")
    for mode, body, expect in [
        ("单帧", {"mode": "single", "frame": 371}, 1),
        ("帧列表", {"mode": "list", "frames": [0, 100, 371, 372]}, 4),
        ("按间隔", {"mode": "interval", "start": 0, "end": 20, "interval": 5}, 5),
    ]:
        payload = {"sid": sid, "format": "png", "out_dir": out_dir, **body}
        r = c.post("/api/export", json=payload)
        d = r.get_json() or {}
        if not check(f"{mode} 导出任务创建成功", r.status_code == 200 and d.get("ok"), str(d)[:300]):
            continue
        jid = d["job"]["jid"]
        # 轮询到结束
        job = {}
        for _ in range(200):
            time.sleep(0.15)
            job = (c.get(f"/api/job/{jid}").get_json() or {}).get("job") or {}
            if job.get("state") in ("done", "failed", "cancelled"):
                break
        check(f"{mode} 导出完成", job.get("state") == "done",
              f"state={job.get('state')} err={job.get('error')}")
        check(f"{mode} 导出 {expect} 张", job.get("ok") == expect,
              f"实际 {job.get('ok')}，失败 {job.get('failed_count')}")

    # 检查真实落盘的文件
    files = sorted(os.listdir(out_dir))
    check("目录里确实有图", len(files) == 10, f"{len(files)} 个：{files[:3]}")
    if files:
        print("     样例文件名：", files[0])
        check("文件名含帧号", "_f" in files[0], files[0])
        check("文件名没有非法字符", all(ch not in files[0] for ch in '<>:"/\\|?*'), files[0])
        check("文件不是空的", os.path.getsize(os.path.join(out_dir, files[0])) > 1000)

    print("\n[8] 配置读写")
    r = c.get("/api/config")
    check("读配置 200", r.status_code == 200)
    c.post("/api/config", json={"frame_base": 1})
    r = c.get("/api/config")
    check("写配置生效", (r.get_json() or {}).get("config", {}).get("frame_base") == 1)
    c.post("/api/config", json={"frame_base": 0})   # 还原

    print("\n[9] 异常路径")
    r = c.get("/api/frame/nonexistent?n=0")
    check("不存在的会话返回 404", r.status_code == 404, str(r.status_code))
    r = c.post("/api/session/path", json={"path": "Z:\\根本没有这个文件.mp4"})
    check("不存在的路径被拒", r.status_code >= 400, str(r.status_code))
    r = c.get(f"/api/frame/{sid}?n=99999999")
    check("越界帧号被夹住而不是报错", r.status_code == 200, str(r.status_code))

    print("\n[10] 跨站请求防护")
    # 浏览器发起的跨站 POST 一定带 Origin，指向恶意站点 -> 必须拒绝
    r = c.post("/api/shutdown", headers={"Origin": "https://evil.example.com"})
    check("跨站来源的写请求被拒", r.status_code == 403, str(r.status_code))
    r = c.post("/api/reveal", json={"path": "C:\\"},
               headers={"Origin": "https://evil.example.com"})
    check("跨站来源的 reveal 被拒", r.status_code == 403, str(r.status_code))
    # 同源请求照常放行
    r = c.post("/api/config", json={"frame_base": 0}, headers={"Origin": "http://localhost"})
    check("同源写请求放行", r.status_code == 200, str(r.status_code))
    # 不带 Origin 的本机脚本（curl / 测试 / 单实例探测）也要放行
    r = c.get("/api/ping")
    check("本机脚本无 Origin 不受影响", r.status_code == 200, str(r.status_code))

    print("\n[11] 导出张数上限")
    # 直接测计划生成，不真的导出 —— 否则要在磁盘上写一万张图
    sess = server.get_session(sid)
    from core.exporter import MAX_FRAMES, ExportTask

    # 情况 b：间隔比帧间隔还密，但视频本身只有两千多帧
    # 正确行为是「就是一帧一张」，不该报上限警告
    task = ExportTask(sid, src, sess.index,
                      {"mode": "interval", "start": 0, "end": 89, "interval": 0.0001})
    frames = task.plan_frames()
    check("密到极限时按每帧一张处理", len(frames) <= MAX_FRAMES,
          f"生成了 {len(frames)} 个帧号")
    check("密到极限时不误报上限警告", not task.warning, repr(task.warning))
    check("密到极限时仍覆盖到片段末尾",
          bool(frames) and sess.index.pts_of(frames[-1]) >= 87,
          f"最后一帧在 {sess.index.pts_of(frames[-1]):.1f}s")

    # 情况 a：区间帧数本身就超上限（用假索引模拟一小时的 30fps 视频）
    class _FakeIndex:
        fps = 30.0
        duration = 3600.0
        total = 108000
        start_time = 0.0

        def n_of(self, t):
            return max(0, min(int(float(t) * self.fps), self.total - 1))

        def t_abs_of(self, n):
            return n / self.fps

        def pts_of(self, n):
            return n / self.fps

    fake = _FakeIndex()
    task2 = ExportTask("fake", "fake", fake,
                       {"mode": "interval", "start": 0, "end": 3600, "interval": 0.2})
    f2 = task2.plan_frames()
    check("真超上限时帧数被压到上限内", len(f2) <= MAX_FRAMES, f"{len(f2)} 个")
    check("真超上限时给出放宽提示", bool(task2.warning), repr(task2.warning))
    check("真超上限时标记 truncated", task2.truncated is True)
    # 放宽不能让结果只覆盖开头 —— 最后一帧必须仍在片段末尾附近
    check("放宽后仍均匀覆盖到末尾", bool(f2) and fake.pts_of(f2[-1]) >= 3600 - 5,
          f"最后一帧在 {fake.pts_of(f2[-1]):.1f}s")

    # 正常间隔不该被任何逻辑干扰
    task3 = ExportTask(sid, src, sess.index,
                       {"mode": "interval", "start": 0, "end": 20, "interval": 5})
    f3 = task3.plan_frames()
    check("正常间隔不触发上限", len(f3) == 5 and not task3.warning, str(len(f3)))

    print("\n[12] 导出分批策略（分块解码 vs 逐帧 seek）")
    total = sess.index.total
    fps = sess.index.fps

    def batches_of(frame_list):
        t = ExportTask(sid, src, sess.index, {"mode": "list", "frames": frame_list})
        return t.plan_batches(frame_list)

    # 密集抽帧（每 1 秒一张）：跨距小于关键帧间隔，应该合并成一次解码
    dense = [min(total - 1, int(i * fps)) for i in range(30)]
    bs = batches_of(dense)
    kinds = {b["kind"] for b in bs}
    check("密集抽帧走分块解码", kinds == {"chunk"}, str(kinds))
    check("密集抽帧产生了多个并存批次", len(bs) >= 2, f"{len(bs)} 批")

    flat = [n for b in bs for n in b["frames"]]
    check("分批后帧不重不漏", sorted(flat) == sorted(dense),
          f"{len(flat)} vs {len(dense)}")
    check("每批都是连续的一段",
          all(b["frames"] == sorted(b["frames"]) for b in bs))
    check("分块的段首就是该批第一帧",
          all(b["base"] == b["frames"][0] for b in bs if b["kind"] == "chunk"))
    check("分块段内偏移从 0 开始",
          all(b["frames"][0] - b["base"] == 0 for b in bs if b["kind"] == "chunk"))

    # 稀疏抽帧（每 20 秒一张）：每次 seek 都是新的 GOP，没有重复可省
    sparse = [min(total - 1, int(i * 20 * fps)) for i in range(4)]
    bs2 = batches_of(sparse)
    kinds2 = {b["kind"] for b in bs2}
    check("稀疏抽帧走逐帧 seek", kinds2 == {"seek"}, str(kinds2))
    # seek 批必须单帧一批 —— 一批多帧会把线程池的并发砍成 1
    check("seek 批按单帧拆分以便并发",
          all(len(b["frames"]) == 1 for b in bs2 if b["kind"] == "seek"),
          str([len(b["frames"]) for b in bs2]))

    # 单帧导出不该被分块逻辑影响
    bs3 = batches_of([100])
    check("单帧导出仍是单批 seek",
          bs3 == [{"kind": "seek", "frames": [100]}], str(bs3))

    print("\n[13] 分块的每批张数上限")
    # ffmpeg 一个进程用 select 连续输出 1080p 超过约 100 张就报
    # 「Cannot allocate memory」，而失败会被静默回退成逐帧 seek，
    # 速度从 36 张/秒掉到 7.6 张/秒。所以每批必须卡在安全张数以内。
    from core.exporter import MAX_CHUNK_FRAMES

    # 200 个点要铺满整段。不能写死 i*fps —— 短视频里后面的点全撞到片尾，
    # 被去重后只剩 90 来个，看着像「少导了」其实是测试数据的问题
    big = sorted({min(total - 1, round(i * (total - 1) / 199)) for i in range(200)})
    bs4 = batches_of(big)
    biggest = max(len(b["frames"]) for b in bs4)
    check("每批张数不超过安全上限",
          biggest <= MAX_CHUNK_FRAMES, f"最大批 {biggest} 张，上限 {MAX_CHUNK_FRAMES}")

    # 「铺满整段的 200 个点」该走哪条路，取决于点间隔和关键帧间隔的关系，
    # 所以期望值不能写死：90 秒的片子点间隔才 0.45 秒，合并解码划算；
    # 70 分钟的片子点间隔有 21 秒、比 GOP 还大，这时 seek 才是对的
    # （分块只会白解中间用不上的帧）。以前写死「全部走分块」，换长视频就误报。
    kf_sec = sess.index.keyframe_gap()
    pt_gap = (total - 1) / 199 / fps
    kinds4 = {b["kind"] for b in bs4}
    if pt_gap <= kf_sec:
        check("大计划仍全部走分块", kinds4 == {"chunk"}, str(kinds4))
    else:
        check("点间隔大过 GOP 时退回逐帧 seek（合理，不是退化）",
              kinds4 == {"seek"},
              f"{kinds4}，点间隔 {pt_gap:.1f}s > GOP {kf_sec:.1f}s")

    # 不管片子多长，「密到能合并」的大计划都必须走分块 —— 这是提速主路径，
    # 顺带验证 32 张上限真的把大批切开了。每 1 秒一张、最多 200 张。
    dn = min(200, max(3, int(total / max(1.0, fps))))
    dense_big = sorted({min(total - 1, int(i * fps)) for i in range(dn)})
    bs5 = batches_of(dense_big)
    kinds5 = {b["kind"] for b in bs5}
    check("密集大计划全走分块", kinds5 == {"chunk"}, str(kinds5))
    biggest5 = max(len(b["frames"]) for b in bs5)
    check("密集大计划每批不超过上限",
          biggest5 <= MAX_CHUNK_FRAMES, f"最大批 {biggest5} 张")
    flat5 = [n for b in bs5 for n in b["frames"]]
    check("密集大计划帧不重不漏", sorted(flat5) == sorted(dense_big),
          f"{len(flat5)} vs {len(dense_big)}")
    flat4 = [n for b in bs4 for n in b["frames"]]
    check("切小批后帧仍不重不漏", sorted(flat4) == sorted(big),
          f"{len(flat4)} vs {len(big)}")

    # 真跑一遍，确认没有任何一批降级
    cap_dir = os.path.join(out_dir, "cap")
    task = ExportTask(sid, src, sess.index, {
        "mode": "list", "frames": big, "format": "jpg", "quality": 4,
        "out_dir": cap_dir,
    })
    task.start()
    while task.state in ("pending", "running"):
        time.sleep(0.05)
    check("大批量导出没有降级回逐帧", task.fallback_batches == 0,
          f"{task.fallback_batches} 批降级：{task.fallback_error[:120]}")
    check("大批量导出张数完整", len(task.files) == len(big),
          f"{len(task.files)} / {len(big)}")

    print("\n[14] 导出进行中不能删会话（换视频的兜底）")
    # 场景：用户在导出途中点了「换视频」。前端会拦一道，但两个标签页同时用时
    # 还得靠后端 —— 会话一删，临时文件立刻清空，跑到一半的任务当场断掉。
    slow = c.post("/api/export", json={
        "sid": sid, "format": "jpg", "quality": 5,
        "out_dir": os.path.join(out_dir, "lock"),
        "mode": "interval", "start": 0, "end": 60, "interval": 0.2,
    })
    d = slow.get_json() or {}
    if check("密集导出任务创建成功", slow.status_code == 200 and d.get("ok"), str(d)[:200]):
        jid14 = d["job"]["jid"]
        time.sleep(0.4)      # 让它真的跑起来
        r = c.delete(f"/api/session/{sid}")
        check("导出中删会话被拒（409）", r.status_code == 409, str(r.status_code))
        check("被拒后会话仍然在", c.get(f"/api/info/{sid}").status_code == 200)
        c.post(f"/api/job/{jid14}/cancel")
        for _ in range(80):
            job = (c.get(f"/api/job/{jid14}").get_json() or {}).get("job") or {}
            if job.get("state") in ("done", "failed", "cancelled"):
                break
            time.sleep(0.1)
        r = c.delete(f"/api/session/{sid}")
        check("任务结束后能正常删会话", r.status_code == 200, str(r.status_code))

    print("\n" + "=" * 60)
    print(f"通过 {PASS} 项，失败 {FAIL} 项")
    if DETAIL:
        print("\n失败明细：")
        for d in DETAIL:
            print("  -", d)
    print(f"导出测试目录：{out_dir}")
    print("=" * 60)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
