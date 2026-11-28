/* ============================================================
   app.js —— 界面主逻辑
   ============================================================ */

import { api, toast, fmtTime, fmtTimecode, fmtBytes, $ } from './api.js';
import { Player } from './player.js';
import { Timeline } from './timeline.js';
import { ThumbnailStrip } from './thumbs.js';

/* ---------- 全局状态 ---------- */

const S = {
  sid: null,
  info: null,
  player: null,
  timeline: null,
  thumbs: null,
  frame: 0,
  fps: 25,
  total: 0,
  duration: 0,
  frameBase: 0,
  isVfr: false,
  exportDir: '',
  ffmpegOk: false,
  exporting: false,
  uploading: false,
  lastExportPath: '',
  pollTimer: 0,
  xhr: null,
};

/**
 * 播放时间 -> 帧号。
 *
 * 加 1e-6 的容差，和后端 frame_index.n_of 里的做法保持一致（那边也是
 * `floor(t*fps + 1e-6)`）。原因：时间刚好压在帧边界上时（比如 1.5 秒 @24fps
 * 正好是第 36 帧的起点），浮点误差会让 floor 落到 35，界面上的帧号就和
 * 后端实际抽出来的差一帧 —— 表现为「看到的是这帧，导出的是隔壁那帧」。
 * 1e-6 秒远小于任何帧间隔，不会造成误判。
 */
function tToFrame(t) {
  const raw = Math.floor((Number(t) || 0) * S.fps + 1e-6);
  return Math.max(0, Math.min(S.total - 1, raw));
}

/* ============================================================
   启动
   ============================================================ */

init();

async function init() {
  bindStaticUI();
  await checkHealth();
  await loadConfig();
  startHeartbeat();
  setupUnloadBeacon();

  // 支持「把视频拖到 exe 图标上」启动时自动打开
  const openPath = new URLSearchParams(location.search).get('open');
  if (openPath) openByPath(openPath, { silent: true });
}

/* ---------- 环境自检 ---------- */

async function checkHealth() {
  try {
    const h = await api('/api/health');
    S.ffmpegOk = !!(h.ffmpeg && h.ffprobe);
    const badge = $('ffBadge');
    if (S.ffmpegOk) {
      badge.textContent = 'ffmpeg 就绪';
      badge.className = 'badge ok';
      badge.title = h.version || '';
      $('ffBanner').classList.add('hidden');
    } else {
      badge.textContent = '缺少 ffmpeg';
      badge.className = 'badge bad';
      $('ffBanner').classList.remove('hidden');
      if (h.hint?.winget_cmd) $('wingetCmd').textContent = h.hint.winget_cmd;
    }
    if (h.temp) {
      S.tempInfo = h.temp;
    }
  } catch (e) {
    $('ffBadge').textContent = '服务未响应';
    $('ffBadge').className = 'badge bad';
    toast(`连不上本地服务：${e.message}`, 'err', 6000);
  }
}

async function loadConfig() {
  try {
    const { config, export_dir } = await api('/api/config');
    S.frameBase = Number(config.frame_base) || 0;
    S.exportDir = export_dir || '';
    $('frameBaseSelect').value = String(S.frameBase);
    $('openAfterChk').checked = !!config.open_after_export;
    $('cleanupChk').checked = !!config.startup_cleanup;
    $('fmtSelect').value = config.last_format || 'png';
    $('qualitySelect').value = String(config.jpg_quality || 2);
    $('ffPathDesc').textContent = config.ffmpeg_path || '自动探测（PATH 与常见安装目录）';
    renderQualityVisibility();
    renderDir();
  } catch {
    /* 配置读不到不影响使用 */
  }
}

function renderDir() {
  const el = $('dirText');
  el.textContent = S.exportDir || '（默认）';
  el.title = S.exportDir || '';
}

/* ============================================================
   载入视频
   ============================================================ */

function bindDropzone() {
  const dz = $('dropzone');
  let depth = 0;

  dz.addEventListener('dragenter', (e) => {
    e.preventDefault();
    depth++;
    dz.classList.add('dragover');
  });
  dz.addEventListener('dragover', (e) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  dz.addEventListener('dragleave', (e) => {
    e.preventDefault();
    depth = Math.max(0, depth - 1);
    if (depth === 0) dz.classList.remove('dragover');
  });

  // 文件的「接收」放在 window 上，而不是拖放区自己身上 ——
  // 因为工作界面里拖放区是隐藏的，此时把新视频拖到页面上也应该能换视频。
  // 不接住的话浏览器会当成「用这个文件打开新页面」，整个界面被顶掉。
  const hasFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files');

  window.addEventListener('dragenter', (e) => {
    if (!hasFiles(e)) return;
    // 只有已经打开视频时才需要这个提示层（空状态下本来就在选文件界面）
    if (S.sid) $('dropHint').classList.remove('hidden');
  });
  window.addEventListener('dragover', (e) => {
    e.preventDefault();
    if (hasFiles(e)) e.dataTransfer.dropEffect = 'copy';
  });
  window.addEventListener('dragleave', (e) => {
    // relatedTarget 为 null 才是真的离开了窗口；鼠标在内部元素之间移动时
    // 也会触发 dragleave，但 relatedTarget 不为 null
    if (e.relatedTarget) return;
    $('dropHint').classList.add('hidden');
  });
  window.addEventListener('drop', (e) => {
    e.preventDefault();
    $('dropHint').classList.add('hidden');
    dz.classList.remove('dragover');
    depth = 0;
    const files = [...(e.dataTransfer?.files || [])];
    if (!files.length) return;
    if (files.length > 1) toast('一次只处理一个视频，已取第一个', 'warn');
    acceptVideoFile(files[0]);
  });
}

/**
 * 收到一个视频文件（拖进来或选文件）时的统一入口。
 *
 * 上传进度条画在拖放区里面，工作界面看不到它 —— 所以换视频时先切回
 * 选择界面，让进度条露出来。切回去也能让用户随时点「回到当前视频」反悔。
 */
function acceptVideoFile(file) {
  if (S.exporting) {
    toast('正在导出，等这次导出完成再换视频', 'warn', 5200);
    return;
  }
  if (S.sid) showDropzone();
  uploadFile(file);
}

/* ---------- 上传（XHR，为了拿到进度） ---------- */

function uploadFile(file) {
  if (S.uploading) {
    toast('正在上传上一个文件，请稍等', 'warn');
    return;
  }
  if (!S.ffmpegOk) {
    toast('还没装 ffmpeg，无法解析视频', 'err');
    $('ffBanner').classList.remove('hidden');
    return;
  }
  if (file.size === 0) {
    toast('这个文件是空的', 'err');
    return;
  }

  const up = $('upload');
  up.classList.remove('hidden');
  $('upName').textContent = `${file.name}（${fmtBytes(file.size)}）`;
  $('upPct').textContent = '0%';
  $('upFill').style.width = '0%';
  $('upStat').textContent = '正在上传…';
  S.uploading = true;

  const xhr = new XMLHttpRequest();
  S.xhr = xhr;
  xhr.open('POST', `/api/session?name=${encodeURIComponent(file.name)}`);
  xhr.setRequestHeader('Content-Type', 'application/octet-stream');

  const t0 = performance.now();

  xhr.upload.onprogress = (e) => {
    if (!e.lengthComputable) return;
    const pct = (e.loaded / e.total) * 100;
    $('upFill').style.width = `${pct}%`;
    $('upPct').textContent = `${pct.toFixed(0)}%`;

    const sec = (performance.now() - t0) / 1000;
    const speed = sec > 0.2 ? e.loaded / sec : 0;
    const left = speed > 0 ? (e.total - e.loaded) / speed : 0;
    $('upStat').textContent =
      `${fmtBytes(e.loaded)} / ${fmtBytes(e.total)}` +
      (speed > 0 ? ` · ${fmtBytes(speed)}/s` : '') +
      (left > 1 ? ` · 剩约 ${Math.ceil(left)} 秒` : '');
  };

  xhr.onload = () => {
    S.uploading = false;
    S.xhr = null;
    let data = {};
    try { data = JSON.parse(xhr.responseText || '{}'); } catch { /* 忽略 */ }

    if (xhr.status >= 200 && xhr.status < 300 && data.ok) {
      $('upStat').textContent = '上传完成，正在解析…';
      $('upFill').style.width = '100%';
      $('upPct').textContent = '100%';
      setTimeout(() => up.classList.add('hidden'), 320);
      enterSession(data.session);
    } else {
      $('upStat').textContent = '失败';
      up.classList.add('hidden');
      if (data.missing) {
        $('ffBanner').classList.remove('hidden');
      }
      toast(data.error || `上传失败（HTTP ${xhr.status}）`, 'err', 6000);
    }
  };

  xhr.onerror = () => {
    S.uploading = false;
    S.xhr = null;
    up.classList.add('hidden');
    toast('上传失败：网络或服务中断', 'err', 5000);
  };

  xhr.onabort = () => {
    S.uploading = false;
    S.xhr = null;
    up.classList.add('hidden');
    toast('已取消上传', 'warn');
  };

  xhr.send(file);
}

/* ---------- 路径模式（零拷贝） ---------- */

async function openByPath(path, { silent = false } = {}) {
  if (!S.ffmpegOk) {
    toast('还没装 ffmpeg，无法解析视频', 'err');
    $('ffBanner').classList.remove('hidden');
    return;
  }
  if (S.exporting) {
    toast('正在导出，等这次导出完成再换视频', 'warn', 5200);
    return;
  }
  const loading = toast('正在打开…', 'info', 60000);
  try {
    const { session } = await api('/api/session/path', {
      method: 'POST',
      body: { path },
    });
    loading?.remove();
    enterSession(session);
  } catch (e) {
    loading?.remove();
    if (!silent) toast(e.message, 'err', 6000);
  }
}

/* ---------- 视图切换：工作界面 ↔ 选择界面 ---------- */

/**
 * 回到选择界面（换视频用）。
 *
 * 刻意不销毁当前会话：用户可能只是打开看一眼，然后点「回到当前视频」。
 * 真正切换发生在选中新文件之后（enterSession 里会删掉旧会话）。
 */
function showDropzone() {
  if (!S.sid) return;
  // 先把播放停住：视频藏在 hidden 的 stage 里，不停的话会后台继续播，
  // 时间轴、帧号都在悄悄跑，回来时位置已经变了
  S.player?.pause();
  $('dropHint').classList.add('hidden');
  $('stage').classList.add('hidden');
  $('controls').classList.add('hidden');
  $('dropzone').classList.remove('hidden');
  $('btnSwitch').classList.add('hidden');
  $('btnBack').classList.remove('hidden');
  $('dzTitle').textContent = '换一个视频';
  $('dzCurrent').innerHTML = `当前：<b>${escapeHtml(S.info?.name || '')}</b>`;
  $('dzCurrent').classList.remove('hidden');
}

/** 从选择界面回到正在用的视频 */
function showStage() {
  if (!S.sid) return;
  $('dropzone').classList.add('hidden');
  $('stage').classList.remove('hidden');
  $('controls').classList.remove('hidden');
  $('btnSwitch').classList.remove('hidden');
}

/* ---------- 进入工作界面 ---------- */

async function enterSession(info) {
  // 换视频前把旧的清干净，避免临时目录堆积
  if (S.sid && S.sid !== info.sid) {
    api(`/api/session/${S.sid}`, { method: 'DELETE' }).catch(() => {});
  }
  if (S.player) S.player.destroy();
  if (S.thumbs) S.thumbs.destroy();
  if (S.timeline) S.timeline.destroy();

  S.sid = info.sid;
  S.info = info;
  S.fps = Number(info.fps) || 25;
  S.total = info.index?.total || info.nb_frames || 1;
  S.duration = Number(info.duration) || 0;
  S.isVfr = !!info.var_frame_rate;
  S.frame = 0;

  // 会话 id 挂到 body 上：排查问题时在控制台一眼能看到现在是哪个会话，
  // 前端自检也靠它判断「换视频后旧会话是不是真的被清掉了」
  document.body.dataset.sid = info.sid;

  // 立刻把时间码/帧号刷成新视频的 0，别让上一个视频的旧帧号在新会话里
  // 多显示几百毫秒（attach 要抽首帧，那一下是要等的）
  renderFrameInfo();

  $('dropzone').classList.add('hidden');
  $('stage').classList.remove('hidden');
  $('controls').classList.remove('hidden');
  // 选择界面的临时状态（「换一个视频」标题、当前文件名、返回按钮）复原，
  // 否则下次从顶栏点「换视频」进来时会残留上一次的文案
  $('btnSwitch').classList.remove('hidden');
  $('btnBack').classList.add('hidden');
  $('dzTitle').textContent = '把视频拖到这里';
  $('dzCurrent').classList.add('hidden');
  $('dropHint').classList.add('hidden');

  // 画面用 object-fit: contain 自适应，容器本身填满即可 ——
  // 不要再给容器设 aspect-ratio，那会和 flex:1 打架导致比例失真
  const vp = $('viewport');
  vp.style.maxHeight = '100%';

  // 元信息
  $('stageInfo').innerHTML = [
    `<span><b>${escapeHtml(info.name)}</b></span>`,
    `<span>${info.display_width}×${info.display_height}</span>`,
    `<span>${info.codec.toUpperCase()} ${escapeHtml(info.fps_exact || info.fps_str)}fps</span>`,
    `<span>共 ${S.total} 帧 · ${fmtTime(S.duration)}</span>`,
    info.rotation ? `<span>旋转 ${info.rotation}°</span>` : '',
    info.var_frame_rate
      ? `<span style="color:var(--warn)" title="${escapeHtml(info.vfr_reason || '')}">可变帧率（帧号为估算）</span>`
      : '',
  ].filter(Boolean).join('');

  // 播放器
  S.player = new Player({
    video: $('video'),
    img: $('frameImg'),
    loading: $('vpLoading'),
    badge: $('modeBadge'),
    viewport: vp,
  }, info);

  S.player.on('frame', (n) => {
    S.frame = n;
    renderFrameInfo();
  });
  S.player.on('time', (t) => {
    S.timeline?.setTime(t);
    S.frame = tToFrame(t);
    renderFrameInfo();
  });
  S.player.on('playing', (p) => {
    $('btnPlay').textContent = p ? '❚❚' : '▶';
    if (p) S.timeline?.setTime(S.player.video.currentTime);
  });
  // 暂停 / 播完：把帧号对齐到「眼前这一帧」
  S.player.on('paused', (t) => { syncAfterPause(t).catch(() => {}); });
  S.player.on('error', (e) => toast(`抽帧失败：${e.message}`, 'err', 5000));

  // 时间轴
  S.timeline = new Timeline($('timeline'), {
    duration: S.duration,
    fps: S.fps,
    displayWidth: info.display_width,
    displayHeight: info.display_height,
  });

  // 缩略图：后台偷偷预取一整排，之后 hover / 拖动时纯查表显示，不发请求。
  // 放在这里创建而不是等用户第一次 hover —— 那时候再造图就来不及了。
  S.thumbs = new ThumbnailStrip(info.sid, info, { trackWidth: $('timeline').clientWidth });
  S.timeline.setThumbs(S.thumbs);
  S.thumbs.build().catch(() => { /* 生成失败就退回纯文字气泡，不影响主流程 */ });

  S.timeline.onScrub((ratio, immediate) => {
    const t = ratio * S.duration;
    const n = tToFrame(t);
    if (S.player.mode === 'video') {
      // 视频能播：拖动中直接改 currentTime，丝滑
      S.player.showFrame(n, { live: true, confirm: false });
    } else {
      // 逐帧模式：防抖，别把后端打爆
      scheduleScrubFrame(n);
    }
    S.frame = n;
    renderFrameInfo();
  });
  S.timeline.onSeek((ratio) => {
    const t = ratio * S.duration;
    const n = tToFrame(t);
    jumpToFrame(n);
  });

  $('jumpInput').max = String(S.total - 1 + S.frameBase);
  $('toInput').value = String(Math.floor(S.duration));
  $('fromInput').value = '0';

  // 探测能否直接播放，然后显示首帧
  const mode = await S.player.attach();
  renderFrameInfo();
  if (mode === 'frames') {
    toast('这种格式浏览器解不了，已切换为逐帧抽取模式', 'warn', 4200);
  }
}

let scrubTimer = 0;
function scheduleScrubFrame(n) {
  clearTimeout(scrubTimer);
  scrubTimer = setTimeout(() => {
    S.player.showFrame(n, { confirm: false });
  }, 120);
}

/* ---------- 定位到某帧 ---------- */

async function jumpToFrame(n, { confirm = true } = {}) {
  n = Math.max(0, Math.min(Math.round(n), S.total - 1));
  S.frame = n;
  S.timeline?.setTime(n / S.fps);
  renderFrameInfo();

  if (S.isVfr) {
    // VFR 下 n/fps 不成立，得问后端要真实时间
    try {
      const r = await api('/api/step', {
        method: 'POST',
        body: { sid: S.sid, frame: n, delta: 0 },
      });
      await S.player.showFrame(n, { confirm, t: r.t });
      return;
    } catch { /* 退化为普通方式 */ }
  }
  await S.player.showFrame(n, { confirm });
}

/* ---------- 暂停后把帧号「对账」到眼前这一帧 ---------- */

/**
 * 播放暂停的那一刻，界面上的帧号往往是滞后的：
 * <video> 的 timeupdate 只有约 4 次/秒，24fps 下最多能差 6 帧。
 * 而导出用的是 S.frame —— 不修正的话，「暂停 → Enter 导出」
 * 导出的会是隔壁那帧，跟看到的画面对不上。
 *
 * 所以暂停后做三件事：
 *   1. 问后端「这个时刻属于第几帧」（/api/step 支持只传 t，VFR 也准）
 *   2. 把帧号 / 时间码 / 时间轴一起刷成真实值
 *   3. 叠一张后端精确抽出来的帧图 —— 保证「看到的就是导出的」
 */
let pauseSeq = 0;

async function syncAfterPause(t) {
  if (!S.sid || !S.player) return;
  const sid = S.sid;
  const seq = ++pauseSeq;

  // 先用本地换算兜个底（接口万一挂了，也比 timeupdate 准得多）
  let n = tToFrame(t);
  let tRel = n / S.fps;

  try {
    const r = await api('/api/step', { method: 'POST', body: { sid, t } });
    if (seq !== pauseSeq || sid !== S.sid) return;
    n = r.frame;
    tRel = r.t;
  } catch { /* 保持本地换算结果 */ }

  // 这期间用户又点了播放 / 换了视频：这次对账作废，
  // 否则会把一张静止图盖在正在播放的视频上。
  if (seq !== pauseSeq || sid !== S.sid) return;
  if (!S.player?.video || !S.player.video.paused) return;

  S.frame = n;
  renderFrameInfo();
  S.timeline?.setTime(tRel);
  await S.player.showFrame(n, { confirm: true, t: tRel });
}

/* ---------- 帧号 / 时间码显示 ---------- */

function renderFrameInfo() {
  const n = S.frame;
  const shown = n + S.frameBase;
  $('tcMain').textContent = fmtTime(n / S.fps);
  const tc = fmtTimecode(n / S.fps, S.fps);
  $('tcFrame').textContent = `帧 ${shown} / ${S.total - 1 + S.frameBase}  ·  ${tc}`;
  $('jumpInput').value = String(shown);
  $('tlProgress').style.width = `${(n / Math.max(1, S.total - 1)) * 100}%`;
  $('tlHead').style.left = `${(n / Math.max(1, S.total - 1)) * 100}%`;
}

/* ============================================================
   导出
   ============================================================ */

async function doExport() {
  if (S.exporting) return;
  if (!S.sid) return;

  const mode = $('modeSelect').value;
  const format = $('fmtSelect').value;
  const body = {
    sid: S.sid,
    mode,
    format,
    quality: Number($('qualitySelect').value) || 4,
    out_dir: S.exportDir,
  };

  if (mode === 'single') {
    body.frame = S.frame;
  } else if (mode === 'interval') {
    const iv = Number($('intervalInput').value);
    if (!(iv > 0)) { toast('间隔要大于 0 秒', 'warn'); return; }
    body.start = Number($('fromInput').value) || 0;
    body.end = Number($('toInput').value) || S.duration;
    body.interval = iv;
    const count = Math.floor((body.end - body.start) / iv) + 1;
    if (count > 5000) { toast(`一次要导 ${count} 张，太多了，把间隔调大一点`, 'warn', 5000); return; }
  } else if (mode === 'list') {
    const raw = $('listInput').value || '';
    const frames = raw.split(/[,，\s]+/)
      .map((x) => x.trim())
      .filter(Boolean)
      .map((x) => Number(x) - S.frameBase)
      .filter((x) => Number.isFinite(x) && x >= 0);
    if (!frames.length) { toast('请填帧号，例如 0,120,300', 'warn'); return; }
    body.frames = frames;
  }

  S.exporting = true;
  $('btnExport').disabled = true;
  const prog = $('expProgress');
  prog.classList.remove('hidden');
  $('epFill').classList.remove('err');
  $('epFill').style.width = '0%';
  $('epText').textContent = '准备中…';

  try {
    const { job } = await api('/api/export', { method: 'POST', body });
    pollJob(job.jid);
  } catch (e) {
    S.exporting = false;
    $('btnExport').disabled = false;
    prog.classList.add('hidden');
    toast(`导出没起来：${e.message}`, 'err', 6000);
  }
}

function pollJob(jid) {
  clearInterval(S.pollTimer);
  S.pollTimer = setInterval(async () => {
    let job;
    try {
      ({ job } = await api(`/api/job/${jid}`));
    } catch {
      clearInterval(S.pollTimer);
      finishExport(false, '任务查询失败');
      return;
    }

    const pct = job.percent || 0;
    $('epFill').style.width = `${pct}%`;
    $('epText').textContent =
      job.state === 'running'
        ? `导出中 ${job.done}/${job.total}${job.failed_count ? ` · 失败 ${job.failed_count}` : ''}`
        : '收尾中…';

    if (['done', 'failed', 'cancelled'].includes(job.state)) {
      clearInterval(S.pollTimer);
      if (job.state === 'done') {
        $('epFill').style.width = '100%';
        $('epText').textContent = `完成 ${job.ok} 张 · 用时 ${job.elapsed}s`;
        S.lastExportPath = job.out_dir || '';
        S.exportDir = job.out_dir || S.exportDir;
        renderDir();
        const extra = job.failed_count ? `，${job.failed_count} 张失败` : '';
        toast(`已导出 ${job.ok} 张到 ${job.out_dir}${extra}`, 'ok', 5200);
        // 间隔被自动放宽（张数超上限）时后端会带一个 warning，
        // 这个必须让用户看见 —— 否则他会以为工具没按自己设的间隔抽
        if (job.warning) toast(job.warning, 'warn', 9000);
        if ($('openAfterChk').checked && job.out_dir) {
          api('/api/reveal', { method: 'POST', body: { path: job.out_dir } }).catch(() => {});
        }
      } else if (job.state === 'cancelled') {
        $('epText').textContent = `已取消（已出 ${job.ok} 张）`;
        toast('导出已取消', 'warn');
      } else {
        $('epFill').classList.add('err');
        $('epFill').style.width = '100%';
        $('epText').textContent = '导出失败';
        toast(job.error || '导出失败', 'err', 6000);
      }
      finishExport(true);
    }
  }, 320);
}

function finishExport(ok, msg) {
  S.exporting = false;
  $('btnExport').disabled = false;
  if (!ok && msg) toast(msg, 'err', 5000);
  setTimeout(() => {
    if (!S.exporting) $('expProgress').classList.add('hidden');
  }, 6000);
}

/* ============================================================
   静态 UI 绑定
   ============================================================ */

function bindStaticUI() {
  bindDropzone();

  $('btnChoose').onclick = () => $('fileInput').click();
  $('fileInput').onchange = (e) => {
    const f = e.target.files?.[0];
    if (f) acceptVideoFile(f);
    e.target.value = '';   // 允许重复选同一个文件
  };

  // 顶栏「换视频」：切回选择界面。故意不销毁当前会话 ——
  // 点进来只是看看、又不想换了的话，还能一键退回去
  $('btnSwitch').onclick = () => {
    if (S.exporting) {
      toast('正在导出，等这次导出完成再换视频', 'warn', 5200);
      return;
    }
    showDropzone();
  };
  $('btnBack').onclick = () => showStage();

  $('btnCancelUpload').onclick = () => S.xhr?.abort();

  // 路径弹窗
  $('btnByPath').onclick = () => {
    $('pathModal').classList.remove('hidden');
    setTimeout(() => $('pathInput').focus(), 50);
  };
  $('btnPathCancel').onclick = () => $('pathModal').classList.add('hidden');
  $('btnPathOk').onclick = () => {
    const p = $('pathInput').value.trim();
    if (!p) { toast('请填路径', 'warn'); return; }
    $('pathModal').classList.add('hidden');
    openByPath(p);
  };
  $('pathInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') $('btnPathOk').click();
  });

  // 逐帧
  $('btnPrev').onclick = () => jumpToFrame(S.frame - 1);
  $('btnNext').onclick = () => jumpToFrame(S.frame + 1);
  $('btnPrev10').onclick = () => jumpToFrame(S.frame - 10);
  $('btnNext10').onclick = () => jumpToFrame(S.frame + 10);
  $('btnFirst').onclick = () => jumpToFrame(0);
  $('btnLast').onclick = () => jumpToFrame(S.total - 1);

  $('btnPlay').onclick = () => {
    if (!S.player) return;
    if (S.player.mode !== 'video') {
      toast('逐帧模式不支持连续播放，用 ← → 逐帧看吧', 'warn');
      return;
    }
    // 这里只能调一次 togglePlay()。
    // ⚠️ 别再在前面加 pause() 了 —— pause() 是同步生效的，
    //    会让 togglePlay() 里的 video.paused 恒为 true，
    //    于是按钮永远只走 play() 分支：能开始播，永远停不下来。
    S.player.togglePlay();
  };

  $('btnJump').onclick = () => {
    const v = Number($('jumpInput').value);
    if (!Number.isFinite(v)) return;
    jumpToFrame(v - S.frameBase);
  };
  $('jumpInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') $('btnJump').click();
  });

  // 导出选项联动
  $('modeSelect').onchange = () => {
    const m = $('modeSelect').value;
    $('intervalGroup').classList.toggle('hidden', m !== 'interval');
    $('listGroup').classList.toggle('hidden', m !== 'list');
  };
  $('fmtSelect').onchange = () => {
    renderQualityVisibility();
    api('/api/config', { method: 'POST', body: { last_format: $('fmtSelect').value } }).catch(() => {});
  };
  $('qualitySelect').onchange = () => {
    api('/api/config', { method: 'POST', body: { jpg_quality: Number($('qualitySelect').value) } }).catch(() => {});
  };
  $('btnExport').onclick = doExport;

  $('btnPickDir').onclick = async () => {
    try {
      const r = await api('/api/pick', { method: 'POST', body: { kind: 'dir', initial: S.exportDir } });
      if (r.cancelled) return;
      S.exportDir = r.path;
      renderDir();
      await api('/api/config', { method: 'POST', body: { last_export_dir: r.path } });
      toast('导出目录已更新', 'ok');
    } catch (e) {
      // 系统对话框出不来时，退化成手输
      const p = prompt('无法打开系统对话框，请直接输入导出目录：', S.exportDir);
      if (p && p.trim()) {
        S.exportDir = p.trim();
        renderDir();
        api('/api/config', { method: 'POST', body: { last_export_dir: S.exportDir } }).catch(() => {});
      }
    }
  };

  $('btnReveal').onclick = () => {
    const p = S.lastExportPath || S.exportDir;
    if (!p) return;
    api('/api/reveal', { method: 'POST', body: { path: p } })
      .catch((e) => toast(e.message, 'err'));
  };

  // ffmpeg 引导
  $('btnPickFfmpeg').onclick = () => pickFfmpeg();
  $('btnPickFfmpeg2').onclick = () => pickFfmpeg();
  $('btnRecheck').onclick = async () => {
    await api('/api/config', { method: 'POST', body: {} }).catch(() => {});
    await checkHealth();
    toast(S.ffmpegOk ? 'ffmpeg 已就绪' : '还是没找到 ffmpeg', S.ffmpegOk ? 'ok' : 'warn');
  };
  $('btnAutoInstall').onclick = () => {
    const cmd = $('wingetCmd').textContent;
    navigator.clipboard?.writeText(cmd).then(
      () => toast(`命令已复制，在终端里粘贴执行：${cmd}`, 'ok', 6000),
      () => toast(`请手动在终端运行：${cmd}`, 'warn', 8000)
    );
  };

  // 设置
  $('btnSettings').onclick = () => $('settingsModal').classList.remove('hidden');
  $('btnSettingsClose').onclick = () => $('settingsModal').classList.add('hidden');
  $('frameBaseSelect').onchange = async () => {
    S.frameBase = Number($('frameBaseSelect').value) || 0;
    await api('/api/config', { method: 'POST', body: { frame_base: S.frameBase } }).catch(() => {});
    renderFrameInfo();
  };
  $('openAfterChk').onchange = () => {
    api('/api/config', { method: 'POST', body: { open_after_export: $('openAfterChk').checked } }).catch(() => {});
  };
  $('cleanupChk').onchange = () => {
    api('/api/config', { method: 'POST', body: { startup_cleanup: $('cleanupChk').checked } }).catch(() => {});
  };

  // 帮助
  $('btnHelp').onclick = () => $('helpModal').classList.remove('hidden');
  $('btnHelpClose').onclick = () => $('helpModal').classList.add('hidden');

  // 退出
  $('btnQuit').onclick = async () => {
    if (S.exporting && !confirm('还有导出任务在进行，确定退出吗？')) return;
    try {
      await api('/api/shutdown', { method: 'POST' });
      toast('已退出，可以关闭这个页面了', 'ok', 6000);
      document.body.innerHTML =
        '<div style="display:grid;place-items:center;height:100vh;color:#6f7a8d;font-size:14px">' +
        '程序已退出，可以关闭此标签页</div>';
    } catch (e) {
      toast(e.message, 'err');
    }
  };

  // 点击遮罩关闭弹窗
  for (const id of ['pathModal', 'settingsModal', 'helpModal']) {
    $(id).addEventListener('click', (e) => {
      if (e.target.id === id) $(id).classList.add('hidden');
    });
  }

  bindShortcuts();
}

function renderQualityVisibility() {
  const isJpg = $('fmtSelect').value === 'jpg';
  $('qualityGroup').classList.toggle('hidden', !isJpg);
}

async function pickFfmpeg() {
  try {
    const r = await api('/api/pick', { method: 'POST', body: { kind: 'file' } });
    if (r.cancelled) return;
    // 用户可能选的是 exe 本身，也可能是 bin 目录，都试一下
    const p = r.path.replace(/ffprobe\.exe$/i, 'ffmpeg.exe');
    await api('/api/config', { method: 'POST', body: { ffmpeg_path: p, ffprobe_path: '' } });
    await checkHealth();
    toast(S.ffmpegOk ? 'ffmpeg 已配置好' : '这个文件好像不是 ffmpeg.exe', S.ffmpegOk ? 'ok' : 'err');
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* ---------- 快捷键 ---------- */

function bindShortcuts() {
  document.addEventListener('keydown', (e) => {
    // 输入框里打字时不要抢键
    const tag = (e.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'select' || tag === 'textarea') return;
    if (!S.sid) return;
    // 停「换视频」那个界面时不要响应播放/导出快捷键：画面是藏起来的，
    // 空格会无声地把视频播起来，回来时位置早就不是刚才那帧了。
    // Escape 除外 —— 它是关弹窗用的，跟视频状态无关。
    if (!$('dropzone').classList.contains('hidden') && e.key !== 'Escape') return;

    const step = e.shiftKey ? 10 : 1;
    let handled = true;

    switch (e.key) {
      case 'ArrowLeft':  jumpToFrame(S.frame - step); break;
      case 'ArrowRight': jumpToFrame(S.frame + step); break;
      case 'Home':       jumpToFrame(0); break;
      case 'End':        jumpToFrame(S.total - 1); break;
      case ' ':
        // 长按空格会连发 keydown（repeat=true），不拦住就会反复翻转播放状态
        if (e.repeat) break;
        $('btnPlay').click();
        break;
      case 'Enter':
        if (!e.repeat) doExport();
        break;
      case 'Escape':
        for (const id of ['pathModal', 'settingsModal', 'helpModal']) {
          $(id).classList.add('hidden');
        }
        break;
      default:
        handled = false;
    }
    if (handled) e.preventDefault();
  });
}

/* ============================================================
   生命周期：心跳 + 关闭通知
   ============================================================ */

function startHeartbeat() {
  // 页面可见时才续命。这样把标签页挂在后台很久，服务会自己退出，不占内存
  setInterval(() => {
    if (document.visibilityState === 'visible') {
      api('/api/ping', { method: 'POST' }).catch(() => {});
    }
  }, 20000);
}

function setupUnloadBeacon() {
  window.addEventListener('beforeunload', () => {
    // 用 sendBeacon：页面正在卸载，普通 fetch 会被浏览器掐断
    try {
      navigator.sendBeacon('/api/bye', new Blob(['{}'], { type: 'application/json' }));
    } catch {
      /* 忽略 */
    }
  });
  // 页面重新可见时，取消 pending 的退出计时
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      api('/api/ping', { method: 'POST' }).catch(() => {});
    }
  });
}

/* ---------- 小工具 ---------- */

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}
