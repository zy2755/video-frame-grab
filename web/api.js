/* ============================================================
   api.js —— 后端接口封装 + 通用小工具
   ============================================================ */

export async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { 'Content-Type': 'application/json' } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });

  let data = null;
  const text = await res.text();
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    // 后端返回了非 JSON（一般是 500 的 HTML 错误页），把原文带出来方便排查
    throw new Error(text.slice(0, 300) || `HTTP ${res.status}`);
  }

  if (!res.ok || data.ok === false) {
    const msg = (data && data.error) || `请求失败（HTTP ${res.status}）`;
    const err = new Error(msg);
    err.payload = data;
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---------- 提示条 ---------- */

export function toast(msg, type = 'info', ms = 3200) {
  const wrap = document.getElementById('toastWrap');
  if (!wrap) return;
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .2s, transform .2s';
    el.style.opacity = '0';
    el.style.transform = 'translateY(6px)';
    setTimeout(() => el.remove(), 220);
  }, ms);
  return el;
}

/* ---------- 格式化 ---------- */

/** 秒 -> 00:01:23.456 */
export function fmtTime(sec) {
  sec = Math.max(0, Number(sec) || 0);
  const ms = Math.round(sec * 1000);
  const h = Math.floor(ms / 3600000);
  const m = Math.floor((ms % 3600000) / 60000);
  const s = Math.floor((ms % 60000) / 1000);
  const milli = ms % 1000;
  return `${p2(h)}:${p2(m)}:${p2(s)}.${String(milli).padStart(3, '0')}`;
}

/** 秒 -> 00:01:23:11 （时:分:秒:帧，剪辑软件的习惯写法） */
export function fmtTimecode(sec, fps) {
  const f = Math.max(1, fps || 25);
  const total = Math.round(sec * f);
  const h = Math.floor(total / (f * 3600));
  const m = Math.floor((total % (f * 3600)) / (f * 60));
  const s = Math.floor((total % (f * 60)) / f);
  const ff = total % Math.round(f);
  return `${p2(h)}:${p2(m)}:${p2(s)}:${p2(ff)}`;
}

export function fmtBytes(n) {
  n = Number(n) || 0;
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)} ${u[i]}`;
}

function p2(n) { return String(Math.floor(n)).padStart(2, '0'); }

export const $ = (id) => document.getElementById(id);

export function debounce(fn, ms) {
  let t = 0;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}
