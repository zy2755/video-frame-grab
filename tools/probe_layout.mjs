/**
 * probe_layout.mjs —— 量一下预览区里画面到底是怎么摆的
 *
 * 起因：竖屏视频（1280×2670）拖进来后画面像是被横向拉宽了。
 * 这个脚本把 viewport / video / img 的尺寸、computed style 全打出来，
 * 顺便截一张图，方便判断是「比例失真」还是「被裁切」。
 *
 * 用法（服务已经跑着）：
 *   node tools/probe_layout.mjs "D:\\xxx.mp4" [http://127.0.0.1:18765/]
 */
import { spawn } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomBytes } from 'node:crypto';
import { existsSync, writeFileSync } from 'node:fs';

const EDGE_PATHS = [
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
];

const videoPath = process.argv[2];
const baseUrl = process.argv[3] || 'http://127.0.0.1:18765/';
const DBG_PORT = 9600 + Math.floor(Math.random() * 200);

if (!videoPath) {
  console.error('用法: node tools/probe_layout.mjs "<视频路径>" [服务地址]');
  process.exit(2);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
      }
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`CDP 超时: ${method}`));
        }
      }, 30000);
    });
  }
  async eval(expression) {
    const r = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true, userGesture: true,
    });
    if (r.exceptionDetails) {
      throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    }
    return r.result?.value;
  }
}

async function getWsUrl(port, retries = 40) {
  for (let i = 0; i < retries; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      const list = await res.json();
      const page = list.find((t) => t.type === 'page');
      if (page?.webSocketDebuggerUrl) return page.webSocketDebuggerUrl;
    } catch { /* 还没起来 */ }
    await sleep(250);
  }
  throw new Error('连不上 Edge 的调试端口');
}

const edge = EDGE_PATHS.find((p) => existsSync(p));
if (!edge) { console.error('找不到 Edge'); process.exit(2); }

const profile = join(tmpdir(), 'framegrab_probe_' + randomBytes(4).toString('hex'));
const proc = spawn(edge, [
  '--headless=new',
  '--hide-scrollbars',
  '--no-first-run',
  '--no-default-browser-check',
  '--mute-audio',
  `--remote-debugging-port=${DBG_PORT}`,
  `--user-data-dir=${profile}`,
  '--window-size=1500,1000',
  'about:blank',
], { stdio: 'ignore' });

try {
  const ws = new WebSocket(await getWsUrl(DBG_PORT));
  await new Promise((res, rej) => {
    ws.addEventListener('open', res, { once: true });
    ws.addEventListener('error', rej, { once: true });
  });
  const cdp = new CDP(ws);
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');

  const url = baseUrl + '?open=' + encodeURIComponent(videoPath);
  await cdp.send('Page.navigate', { url });

  for (let i = 0; i < 40; i++) {
    const ok = await cdp.eval(`!document.getElementById('stage').classList.contains('hidden')`);
    if (ok) break;
    await sleep(300);
  }
  await sleep(2500);   // 等首帧

  // 无头模式里 HEVC 有时要更久才有 videoWidth，先确认元数据真的到位
  for (let i = 0; i < 30; i++) {
    const ready = await cdp.eval(`(() => {
      const v = document.getElementById('video');
      return { w: v.videoWidth, h: v.videoHeight, rs: v.readyState, err: v.error?.code || 0 };
    })()`);
    if (ready.w > 0) { console.log('video 元数据到位:', JSON.stringify(ready)); break; }
    if (i === 29) console.log('video 始终没读出元数据:', JSON.stringify(ready));
    await sleep(400);
  }

  const data = await cdp.eval(`(() => {
    const g = id => document.getElementById(id);
    const box = (el) => {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      return {
        w: Math.round(r.width), h: Math.round(r.height),
        left: Math.round(r.left), top: Math.round(r.top),
        ratio: +(r.width / (r.height || 1)).toFixed(4),
        hidden: el.hidden,
        objectFit: cs.objectFit,
        maxW: cs.maxWidth, maxH: cs.maxHeight,
        width: cs.width, height: cs.height,
        alignSelf: cs.alignSelf, justifySelf: cs.justifySelf,
        natural: el.videoWidth ? el.videoWidth + 'x' + el.videoHeight
          : (el.naturalWidth ? el.naturalWidth + 'x' + el.naturalHeight : '-'),
      };
    };
    const vp = g('viewport');
    return {
      stageInfo: g('stageInfo').textContent.replace(/\\s+/g, ' ').trim(),
      badge: g('modeBadge')?.textContent,
      viewport: box(vp),
      video: box(g('video')),
      img: box(g('frameImg')),
      winW: innerWidth, winH: innerHeight, dpr: devicePixelRatio,
    };
  })()`);

  console.log(JSON.stringify(data, null, 2));

  const shot = await cdp.send('Page.captureScreenshot', { format: 'png' });
  const out = join(tmpdir(), 'framegrab_layout.png');
  writeFileSync(out, Buffer.from(shot.data, 'base64'));
  console.log('\n截图：' + out);
} finally {
  proc.kill();
}
