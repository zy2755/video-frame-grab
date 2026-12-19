/* ============================================================
   player.js —— 画面显示与定位

   核心思路（这里的设计决定了「拖得爽」和「抽得准」能不能兼得）：

   · 视频能被浏览器解码时：<video> 负责「拖动时的实时预览」，丝滑无延迟；
     松手后再向后端要一张精确的帧图盖在上面 —— 所以最终看到的画面
     一定就是导出时抽出来的那一帧，不会出现「预览是这帧、导出是隔壁帧」。

   · 视频解不了时（mkv / HEVC / avi 等）：完全靠后端按需抽帧，
     拖动防抖 120ms，请求带 AbortController 取消，加载中保留上一张图不白屏。
   ============================================================ */

export class Player {
  constructor({ video, img, loading, badge, viewport }, info) {
    this.video = video;
    this.img = img;
    this.loadingEl = loading;
    this.badgeEl = badge;
    this.viewport = viewport;

    this.info = info;
    this.sid = info.sid;
    this.fps = info.fps || 25;
    this.total = info.index?.total || info.nb_frames || 1;
    this.mode = 'probing';          // probing | video | frames
    this.frame = 0;

    this._seq = 0;
    this._ctrl = null;
    this._imgUrl = null;
    this._pending = 0;

    this._bindVideoEvents();
  }

  /* ---------- 探测浏览器能不能直接播 ---------- */

  async attach() {
    const r = await this._probePlayable();
    this.mode = r.ok ? 'video' : 'frames';
    this._setBadge();
    // 先显示第一帧，让用户立刻看到画面
    await this.showFrame(0, { confirm: false });
    return this.mode;
  }

  _probePlayable() {
    return new Promise((resolve) => {
      const v = this.video;
      let done = false;
      let seekTimer = 0;

      const cleanup = () => {
        v.removeEventListener('loadedmetadata', onMeta);
        v.removeEventListener('seeked', onSeeked);
        v.removeEventListener('error', onError);
        clearTimeout(seekTimer);
        clearTimeout(hardTimer);
      };
      const finish = (ok, reason = '') => {
        if (done) return;
        done = true;
        cleanup();
        resolve({ ok, reason });
      };

      const onError = () => {
        const m = v.error ? `${v.error.code}: ${v.error.message || ''}` : '解码失败';
        finish(false, m);
      };

      // 元数据读到了不代表能解码（有些容器头部能读、帧解不出来），
      // 所以再试着 seek 一次，能触发 seeked 才算真能播
      const onMeta = () => {
        try {
          const probeAt = Math.min(1, Math.max(0, (this.info.duration || 2) / 2));
          v.currentTime = probeAt;
        } catch {
          finish(false, 'seek 失败');
          return;
        }
        seekTimer = setTimeout(() => finish(false, 'seek 无响应'), 1500);
      };

      const onSeeked = () => finish(true);
      const hardTimer = setTimeout(() => finish(false, '加载超时'), 2500);

      v.addEventListener('loadedmetadata', onMeta, { once: true });
      v.addEventListener('seeked', onSeeked, { once: true });
      v.addEventListener('error', onError, { once: true });

      v.preload = 'auto';
      v.src = `/api/media/${this.sid}`;
      try { v.load(); } catch { /* 忽略 */ }
    });
  }

  _setBadge() {
    if (!this.badgeEl) return;
    if (this.mode === 'video') {
      this.badgeEl.textContent = '浏览器直接播放 · 拖动更顺';
      this.badgeEl.classList.remove('warn');
      this.badgeEl.title = '这种格式 Edge 能直接解码，拖动时间轴是实时的';
    } else {
      this.badgeEl.textContent = '逐帧抽取模式 · 每次定位约 0.2 秒';
      this.badgeEl.classList.add('warn');
      this.badgeEl.title =
        '这个格式浏览器解不了（常见于 mkv / HEVC / avi），所以每换一个位置都由 ffmpeg 现抽一张';
    }
  }

  _bindVideoEvents() {
    const v = this.video;
    // 播放时把视频露出来（此时不追求帧级精确，流畅优先）
    v.addEventListener('play', () => {
      this._hideImg();
      this.video.hidden = false;
      this.emit('playing', true);
    });

    // 暂停 / 播完：除了通知按钮改图标，还要把「停在哪一刻」带出去。
    // 为什么需要单独一个事件：timeupdate 只有约 4 次/秒，
    // 暂停那一瞬间界面上的帧号可能还停在 6 帧之前（24fps）。
    // 上层拿到这个时间戳才能做一次精确对账，否则「暂停后按导出」会导出隔壁那帧。
    const onStop = () => {
      this.emit('playing', false);
      // dead = 正在换视频 / 页面要关了，这时候的 pause 不是「用户按了暂停」，
      // 不能触发上层的帧号对账（那时会话可能已经删了，会白跑一次请求）
      if (this.dead || this.mode !== 'video') return;
      this.emit('paused', v.currentTime);
    };
    v.addEventListener('pause', onStop);
    v.addEventListener('ended', onStop);   // 播完不会再触发 pause，得单独接

    v.addEventListener('timeupdate', () => {
      if (!v.paused) this.emit('time', v.currentTime);
    });
  }

  /* ---------- 事件 ---------- */

  on(event, fn) {
    (this._handlers ||= {})[event] ||= [];
    this._handlers[event].push(fn);
  }

  emit(event, payload) {
    for (const fn of this._handlers?.[event] || []) {
      try { fn(payload); } catch (e) { console.error(e); }
    }
  }

  /* ---------- 核心：显示第 n 帧 ---------- */

  /**
   * @param {number} n 帧号（0 基）
   * @param {object} opt
   *   confirm: 是否用后端抽帧图「定格确认」（true = 所见即所得，慢 0.2s）
   *   live:    是否是拖动过程中的实时预览（true 时不显示 loading，避免闪烁）
   *   t:       指定播放时间。VFR 视频下 n/fps 不准确，必须由后端换算后传进来
   */
  async showFrame(n, opt = {}) {
    n = Math.max(0, Math.min(Math.round(n), this.total - 1));
    const { confirm = true, live = false } = opt;
    this.frame = n;
    this.emit('frame', n);

    if (this.mode === 'video') {
      const t = opt.t != null ? Number(opt.t) : n / this.fps;
      const v = this.video;
      if (Math.abs(v.currentTime - t) > 0.0005) {
        try { v.currentTime = t; } catch { /* 忽略 */ }
      }
      v.hidden = false;
      if (live) {
        this._hideImg();
        return;
      }
      // 松手后定格：拉一张后端精确帧盖上去
      if (confirm) await this._loadPrecise(n);
      return;
    }

    // frames 模式：没有视频，全靠后端出图
    await this._loadPrecise(n, { live });
  }

  async _loadPrecise(n, { live = false } = {}) {
    const seq = ++this._seq;
    if (this._ctrl) this._ctrl.abort();
    this._ctrl = new AbortController();

    const w = this._previewWidth();
    if (!live) this._setLoading(true);

    try {
      const res = await fetch(
        `/api/frame/${this.sid}?n=${n}&w=${w}&fmt=jpg&q=4`,
        { signal: this._ctrl.signal, cache: 'no-store' }
      );
      if (!res.ok) {
        const t = await res.text();
        throw new Error(t.slice(0, 200) || `HTTP ${res.status}`);
      }
      const blob = await res.blob();
      if (seq !== this._seq) return;      // 已经有更新的请求了，这张作废

      const old = this._imgUrl;
      this._imgUrl = URL.createObjectURL(blob);
      this.img.src = this._imgUrl;
      this.img.hidden = false;
      this.video.hidden = this.mode === 'frames';
      if (old) URL.revokeObjectURL(old);
      this.emit('rendered', n);
    } catch (e) {
      if (e.name === 'AbortError') return;
      this.emit('error', e);
    } finally {
      if (seq === this._seq) this._setLoading(false);
    }
  }

  _previewWidth() {
    // 要的是「画面在屏幕上实际占多宽」，不是「容器有多宽」。
    // 两者在横屏片源上差不多，但竖屏（比如手机录屏 1200×2670）差得很远：
    // 容器 1442×659 里 contain 之后画面只有 296px 宽，还按容器宽度去要 1200 的图，
    // 传输量白多 4 倍，拖动和逐帧步进都会明显发钝。
    const vp = this.viewport;
    const cw = vp?.clientWidth || 960;
    const ch = vp?.clientHeight || 540;
    const dw = this.info.display_width || 1920;
    const dh = this.info.display_height || 1080;
    // contain 的缩放比：取「宽度够不够 / 高度够不够」里更紧的那个
    const scale = Math.min(cw / dw, ch / dh);
    const shownW = dw * scale;

    // 按显示宽度的两倍取（高分屏看得清），上限 1920，再大原片自己会裁
    const w = Math.round(shownW * Math.min(devicePixelRatio || 1, 2));
    return Math.max(320, Math.min(w, 1920, dw));
  }

  _hideImg() {
    this.img.hidden = true;
  }

  _setLoading(on) {
    // 同一时刻只会有「当前这一个」请求在等图 —— 新的发起时旧的立刻被 abort。
    // 所以这里就是个开关，不要用引用计数：被 abort 的旧请求在 finally 里因为
    // seq 对不上会跳过 _setLoading(false)，但它开头的 +1 已经记进去了，
    // 快速连点 +1 / +10 几次，计数就再也回不到 0，「抽帧中」永久挂在画面上。
    if (!this.loadingEl) return;
    this.loadingEl.classList.toggle('hidden', !on);
  }

  /* ---------- 播放（只在 video 模式有意义） ---------- */

  togglePlay() {
    if (this.mode !== 'video') return false;
    const v = this.video;
    if (v.paused) {
      // 已经播到结尾再点播放：先回开头，否则 play() 会立刻又结束，看起来像没反应
      if (v.ended) {
        try { v.currentTime = 0; } catch { /* 忽略 */ }
      }
      v.play().catch(() => {});
    } else {
      v.pause();
    }
    return true;
  }

  pause() {
    try { this.video.pause(); } catch { /* 忽略 */ }
  }

  destroy() {
    // 先立标记，再 pause —— 否则 pause 事件会被当成「用户按了暂停」
    this.dead = true;
    if (this._imgUrl) URL.revokeObjectURL(this._imgUrl);
    this._imgUrl = null;
    if (this._ctrl) this._ctrl.abort();
    try {
      this.video.pause();
      this.video.removeAttribute('src');
      this.video.load();
    } catch { /* 忽略 */ }
  }
}
