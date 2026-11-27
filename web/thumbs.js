/* ============================================================
   thumbs.js —— 时间轴缩略图预取

   为什么不在「鼠标移到时间轴上」时才去抽帧：
     ffmpeg 抽一帧要走「起进程 + seek + 解码」，冷启动实测 150~300ms。
     如果每次 hover 都请求，鼠标一划就是一串请求排队，图会一张张迟到，
     体验比没有还糟。

   所以改成「载入视频后偷偷预取一排」：
     按约每 96px 一张的密度均匀取样，并发 5 个请求抓回来，
     全部转成 blob URL 存在内存里。之后悬停只是查表 + 换 src，
     零延迟、零网络。

   代价：24 张 160px 的 JPG 大约 240KB 内存，可以忽略。
   ============================================================ */

/** 每张缩略图的显示宽度（px）。和 styles.css 里的 .tl-hover-img 保持一致 */
const THUMB_W = 160;

/** 时间轴上大概隔多远放一张（px）。越大张数越少、生成越快 */
const PER_PX = 96;

/** 同时最多几个请求。太高会把 ffmpeg 进程堆满，反而更慢 */
const CONCURRENCY = 5;

/** 张数上下限。太少没参考价值，太多纯属浪费 */
const MIN_COUNT = 8;
const MAX_COUNT = 32;

export class ThumbnailStrip {
  /**
   * @param {string} sid   会话 id
   * @param {object} meta  后端返回的 session 信息（要 duration）
   * @param {object} opt
   *   trackWidth: 时间轴当前像素宽度，用来决定张数
   */
  constructor(sid, meta, opt = {}) {
    this.sid = sid;
    this.duration = Number(meta?.duration) || 0;
    this.trackWidth = Number(opt.trackWidth) || 1200;

    /** @type {{ratio:number, url:string}[]} 按 ratio 升序 */
    this.items = [];
    this.state = 'idle';        // idle | building | ready | failed
    this._urls = [];
    this._abort = null;
    this._onReady = [];
  }

  /** 生成完了想刷新 UI 就挂在这儿 */
  whenReady(fn) {
    if (this.state === 'ready') { try { fn(this); } catch (e) { console.error(e); } }
    else this._onReady.push(fn);
  }

  /** 根据时间轴宽度决定抓几张 */
  get count() {
    const n = Math.round(this.trackWidth / PER_PX);
    return Math.max(MIN_COUNT, Math.min(MAX_COUNT, n));
  }

  /**
   * 后台开始抓图。可以重复调用，已经抓好就直接返回。
   */
  async build() {
    if (this.state === 'building' || this.state === 'ready') return;
    if (!this.sid || !this.duration || this.duration <= 0.05) {
      this.state = 'failed';
      return;
    }

    this.state = 'building';
    this._abort = new AbortController();

    const n = this.count;
    // 取样点从「半格」开始、到「倒数半格」结束：避开首尾常见的纯黑/纯白帧，
    // 也让每张图代表它自己那一格，而不是格子边界
    const ratios = [];
    for (let i = 0; i < n; i++) ratios.push((i + 0.5) / n);

    const results = new Array(n).fill(null);
    let cursor = 0;

    const worker = async () => {
      while (cursor < n) {
        if (this.state !== 'building') return;   // 被 destroy 了
        const i = cursor++;
        try {
          const url = await this._fetchOne(ratios[i]);
          if (url) results[i] = { ratio: ratios[i], url };
        } catch {
          // 单张失败不影响整体，缺的那格会退回「用相邻图顶着」
        }
      }
    };

    try {
      await Promise.all(
        Array.from({ length: Math.min(CONCURRENCY, n) }, worker)
      );
    } catch { /* 已在 worker 内部吞掉 */ }

    if (this.state !== 'building') return;      // 期间被销毁

    this._urls = results.filter(Boolean).map((r) => r.url);
    this.items = results.filter(Boolean);

    if (this.items.length === 0) {
      this.state = 'failed';
    } else {
      this.state = 'ready';
    }

    for (const fn of this._onReady) {
      try { fn(this); } catch (e) { console.error(e); }
    }
    this._onReady = [];
  }

  async _fetchOne(ratio) {
    const t = (ratio * this.duration).toFixed(3);
    const url = `/api/frame/${this.sid}?t=${t}&w=${THUMB_W}&q=6&fmt=jpg`;
    const res = await fetch(url, { signal: this._abort?.signal });
    if (!res.ok) return null;
    const blob = await res.blob();
    if (!blob.size) return null;
    return URL.createObjectURL(blob);
  }

  /**
   * 给一个 0~1 的比例，返回最贴近的那张缩略图。
   * items 是按 ratio 升序的，用二分找，几十次 hover/秒也不会成为瓶颈。
   */
  nearest(ratio) {
    const a = this.items;
    if (!a.length) return null;
    const r = Math.max(0, Math.min(1, ratio));

    let lo = 0, hi = a.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (a[mid].ratio < r) lo = mid + 1; else hi = mid;
    }
    // lo 是第一个 >= r 的，和它前一个比谁更近
    if (lo > 0 && Math.abs(a[lo - 1].ratio - r) <= Math.abs(a[lo].ratio - r)) {
      return a[lo - 1];
    }
    return a[lo];
  }

  destroy() {
    this.state = 'failed';
    try { this._abort?.abort(); } catch { /* 忽略 */ }
    for (const u of this._urls) {
      try { URL.revokeObjectURL(u); } catch { /* 忽略 */ }
    }
    this._urls = [];
    this.items = [];
    this._onReady = [];
  }
}
