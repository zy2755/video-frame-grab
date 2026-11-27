/* ============================================================
   timeline.js —— 自绘时间轴

   为什么不用 <input type="range">：
   一个 2 小时 24fps 的视频有 17 万帧，range 的步进根本给不了
   像素级精度，也没法在上面画刻度、缓冲和播放头。
   自己画一条 div 轨，用 pointer 事件拿坐标，反而简单又准。
   ============================================================ */

import { fmtTime } from './api.js';

export class Timeline {
  constructor(root, opts = {}) {
    this.root = root;
    this.head = root.querySelector('#tlHead') || root.querySelector('.tl-head');
    this.progress = root.querySelector('#tlProgress') || root.querySelector('.tl-progress');
    this.hover = root.querySelector('#tlHover') || root.querySelector('.tl-hover');
    this.hoverImg = root.querySelector('#tlHoverImg');
    this.hoverTime = root.querySelector('#tlHoverTime');

    this.duration = opts.duration || 0;
    this.fps = opts.fps || 25;
    this.ratio = 0;
    this.dragging = false;

    /** @type {import('./thumbs.js').ThumbnailStrip|null} */
    this.thumbs = null;

    this._onScrub = [];
    this._onSeek = [];

    this._bind();
    this._applyThumbSize(opts);
  }

  /**
   * 缩略图气泡的尺寸。
   *
   * 固定成 160x90 的话，竖拍视频（1080x1920）会缩成窄窄一条看不清；
   * 反过来让高度自由长，又会在 9:16 时把气泡顶到画面区去。
   * 所以按视频真实宽高比算，并给高度一个上限。
   */
  _applyThumbSize(opts = {}) {
    const dw = Number(opts.displayWidth) || 16;
    const dh = Number(opts.displayHeight) || 9;
    let w = 160;
    let h = Math.round(w * (dh / dw));
    if (h > 132) {              // 太高就反过来以高度为准
      h = 132;
      w = Math.round(h * (dw / dh));
    }
    this._thumbW = w;
    this._thumbH = h;
    if (this.hoverImg) {
      this.hoverImg.style.width = `${w}px`;
      this.hoverImg.style.height = `${h}px`;
    }
  }

  /** 接上预取好的缩略图（由 thumbs.js 生成） */
  setThumbs(thumbs) {
    this.thumbs = thumbs;
  }

  onScrub(fn) { this._onScrub.push(fn); }
  onSeek(fn) { this._onSeek.push(fn); }

  setDuration(d) {
    this.duration = Math.max(0, Number(d) || 0);
  }

  /** 按比例设置播放头位置（0~1） */
  setRatio(r) {
    this.ratio = Math.max(0, Math.min(1, r || 0));
    const pct = `${this.ratio * 100}%`;
    if (this.head) this.head.style.left = pct;
    if (this.progress) this.progress.style.width = pct;
  }

  /** 按时间设置播放头 */
  setTime(t) {
    if (!this.duration) return;
    this.setRatio(t / this.duration);
  }

  /* ---------- 交互 ---------- */

  _bind() {
    const root = this.root;
    root.style.touchAction = 'none';

    // 用 AbortController 统一管理这几组监听器：
    // 换视频时会 new 一个新的 Timeline，如果旧的监听器不摘掉，
    // 同一个 pointerdown 会触发两遍（拖一次跳两次），很难查。
    this._ac = new AbortController();
    const sig = { signal: this._ac.signal };

    const ratioAt = (clientX) => {
      const rect = root.getBoundingClientRect();
      if (rect.width <= 0) return 0;
      return Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    };

    root.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      root.setPointerCapture(e.pointerId);
      this.dragging = true;
      const r = ratioAt(e.clientX);
      this.setRatio(r);
      this._emit(this._onScrub, r, true);
      e.preventDefault();
    }, sig);

    root.addEventListener('pointermove', (e) => {
      const r = ratioAt(e.clientX);
      this._showHover(e.clientX, r);

      if (this.dragging) {
        this.setRatio(r);
        this._emit(this._onScrub, r, false);
      }
    }, sig);

    const end = (e) => {
      if (!this.dragging) return;
      this.dragging = false;
      try { root.releasePointerCapture(e.pointerId); } catch { /* 忽略 */ }
      this._emit(this._onSeek, this.ratio);
    };

    root.addEventListener('pointerup', end, sig);
    root.addEventListener('pointercancel', end, sig);

    root.addEventListener('pointerleave', () => {
      if (this.hover) this.hover.classList.add('hidden');
    }, sig);
  }

  /** 拆掉监听器，换视频时调用（否则同一事件会被多个 Timeline 重复处理） */
  destroy() {
    try { this._ac?.abort(); } catch { /* 忽略 */ }
    this._ac = null;
    this.thumbs = null;
    this._onScrub = [];
    this._onSeek = [];
  }

  _showHover(clientX, ratio) {
    if (!this.hover || !this.duration) return;
    const root = this.root;
    const rect = root.getBoundingClientRect();
    const x = clientX - rect.left;

    // 1) 时间码：始终是「鼠标指向的时间」，不是缩略图那张的采样时间
    if (this.hoverTime) this.hoverTime.textContent = fmtTime(ratio * this.duration);

    // 2) 缩略图：从预取好的那排里挑最近的，纯查表，不发请求
    this._paintThumb(ratio);

    // 3) 定位并夹在轨道范围内，别跑到窗口外面去
    this.hover.classList.remove('hidden');
    const w = this.hover.offsetWidth || (this._thumbW || 160);
    const half = w / 2;
    const left = rect.width <= w
      ? rect.width / 2
      : Math.max(half, Math.min(rect.width - half, x));
    this.hover.style.left = `${left}px`;
  }

  /**
   * 把最近的缩略图贴到气泡上。
   *
   * 只有 url 变了才改 src —— 否则每次 pointermove 都赋值一次 src，
   * 浏览器会以为换了图，出现闪烁。
   */
  _paintThumb(ratio) {
    const img = this.hoverImg;
    if (!img) return;

    const item = this.thumbs && this.thumbs.state === 'ready'
      ? this.thumbs.nearest(ratio)
      : null;

    if (!item) {
      // 还在生成 / 生成失败：退回纯文字气泡
      this.hover.classList.add('no-thumb');
      return;
    }

    this.hover.classList.remove('no-thumb');
    if (img.dataset.url !== item.url) {
      img.src = item.url;
      img.dataset.url = item.url;
    }
  }

  _emit(list, ratio, immediate) {
    for (const fn of list) {
      try { fn(ratio, immediate); } catch (e) { console.error(e); }
    }
  }
}
