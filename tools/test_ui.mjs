/**
 * test_ui.mjs —— 前端交互自检（走 Chrome DevTools Protocol，不需要装 playwright/puppeteer）
 *
 * 检查什么：
 *   1. 页面加载后没有 JS 报错 / 没有 console.error
 *   2. 关键元素真的渲染出来了（不是白屏）
 *   3. 「+1 帧 / -1 帧」按钮点了之后帧号和画面真的变了
 *   4. 拖时间轴能定位到后段
 *   5. 导出格式切到 JPG 时质量选择器出现（条件显示的联动有没有生效）
 *   6. 各种模式切换后输入组是否正确显示 / 隐藏
 *   7. 播放/暂停真的能双向切换（「点暂停没反应」的回归用例）
 *
 * 用法（先确保本地服务已经在跑）：
 *   node tools/test_ui.mjs "D:\\video.mp4" [http://127.0.0.1:18765/]
 */
import { spawn } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomBytes } from 'node:crypto';

const EDGE_PATHS = [
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
];

const videoPath = process.argv[2];
const baseUrl = process.argv[3] || 'http://127.0.0.1:18765/';
const DBG_PORT = 9333 + Math.floor(Math.random() * 200);

if (!videoPath) {
  console.error('用法: node tools/test_ui.mjs "<视频路径>" [服务地址]');
  process.exit(2);
}

let pass = 0;
let fail = 0;
const failures = [];

function check(name, cond, extra = '') {
  if (cond) {
    pass++;
    console.log(`  ✓ ${name}`);
  } else {
    fail++;
    console.log(`  ✗ ${name}   ${extra}`);
    failures.push(`${name} :: ${extra}`);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** 从元信息栏里抠出帧率（可能是 24、29.97，也可能是 30000/1001 这种分数） */
function parseFps(text) {
  const m = String(text || '').match(/(\d+)\/(\d+)fps/);
  if (m) return Number(m[1]) / Number(m[2]);
  const m2 = String(text || '').match(/(\d+(?:\.\d+)?)fps/i);
  return m2 ? Number(m2[1]) : 25;
}

/* ---------- 简易 CDP 客户端 ---------- */

class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    this.errors = [];
    this.consoleErrors = [];

    ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
        return;
      }
      if (msg.method === 'Runtime.exceptionThrown') {
        const d = msg.params.exceptionDetails;
        this.errors.push(d.exception?.description || d.text || 'unknown');
      }
      if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
        this.consoleErrors.push(
          msg.params.args.map((a) => a.value ?? a.description ?? '').join(' ')
        );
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
      expression,
      returnByValue: true,
      awaitPromise: true,
      userGesture: true,
    });
    if (r.exceptionDetails) {
      throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    }
    return r.result?.value;
  }
}

/* ---------- 主流程 ---------- */

async function getWsUrl(port, retries = 40) {
  for (let i = 0; i < retries; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      const list = await res.json();
      // 优先拿 page 类型的 target
      const page = list.find((t) => t.type === 'page');
      if (page?.webSocketDebuggerUrl) return page.webSocketDebuggerUrl;
    } catch {
      /* 还没起来 */
    }
    await sleep(250);
  }
  throw new Error('连不上 Edge 的调试端口');
}

async function main() {
  const { existsSync } = await import('node:fs');
  const edge = EDGE_PATHS.find((p) => existsSync(p));
  if (!edge) {
    console.error('找不到 Edge，跳过 UI 测试');
    process.exit(0);
  }

  const profile = join(tmpdir(), 'framegrab_uiprof_' + randomBytes(4).toString('hex'));
  console.log('启动无头 Edge…');

  const proc = spawn(edge, [
    '--headless=new',
    '--disable-gpu',
    '--hide-scrollbars',
    '--no-first-run',
    '--no-default-browser-check',
    '--mute-audio',
    // 无头环境没有真实用户手势，play() 会被自动播放策略拦掉。
    // 不加这个，播放/暂停的用例会误报失败。
    '--autoplay-policy=no-user-gesture-required',
    `--remote-debugging-port=${DBG_PORT}`,
    `--user-data-dir=${profile}`,
    '--window-size=1500,1000',
    'about:blank',
  ], { stdio: 'ignore' });

  let cdp;
  try {
    const wsUrl = await getWsUrl(DBG_PORT);
    const ws = new WebSocket(wsUrl);
    await new Promise((res, rej) => {
      ws.addEventListener('open', res, { once: true });
      ws.addEventListener('error', rej, { once: true });
    });
    cdp = new CDP(ws);

    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');

    const { quote } = await import('node:querystring');
    const url = baseUrl + '?open=' + encodeURIComponent(videoPath);

    console.log('\n[1] 加载页面');
    await cdp.send('Page.navigate', { url });
    await sleep(3500);

    // 等会话真的进去（视频加载 + 首帧抽出）
    let ready = false;
    for (let i = 0; i < 40; i++) {
      ready = await cdp.eval(`!document.getElementById('stage').classList.contains('hidden')`);
      if (ready) break;
      await sleep(300);
    }
    check('视频已载入，工作区出现', ready);

    if (!ready) {
      const err = await cdp.eval(`document.getElementById('stageInfo').textContent`);
      console.log('    状态栏内容：', err);
      throw new Error('没能进入工作界面');
    }

    await sleep(1200);   // 等首帧抽出来

    console.log('\n[2] 界面元素');
    const el = await cdp.eval(`(() => {
      const g = id => document.getElementById(id);
      return {
        tcMain: g('tcMain').textContent,
        tcFrame: g('tcFrame').textContent,
        stageInfo: g('stageInfo').textContent,
        badge: g('modeBadge').textContent,
        hasImg: !!g('frameImg').src,
        imgVisible: !g('frameImg').hidden,
        total: g('tcFrame').textContent,
        mode: g('modeBadge').textContent.includes('逐帧') ? 'frames' : 'video',
      };
    })()`);
    check('时间码已显示', /^\d\d:\d\d:\d\d\.\d\d\d$/.test(el.tcMain), el.tcMain);
    check('帧号已显示', /帧 \d+ \/ \d+/.test(el.tcFrame), el.tcFrame);
    check('元信息已渲染', /×/.test(el.stageInfo) && /帧/.test(el.stageInfo),
      el.stageInfo.slice(0, 120));
    check('已有画面（首帧图或视频）', el.hasImg || el.mode === 'video', JSON.stringify(el).slice(0, 200));
    console.log('     时间码:', el.tcMain, '|', el.tcFrame);
    console.log('     模式:', el.mode, '| 徽章:', el.badge);

    console.log('\n[3] 逐帧按钮');
    const before = await cdp.eval(`document.getElementById('tcFrame').textContent`);
    for (let i = 0; i < 3; i++) {
      await cdp.eval(`document.getElementById('btnNext').click()`);
      await sleep(420);
    }
    const after = await cdp.eval(`document.getElementById('tcFrame').textContent`);
    const nBefore = Number((before.match(/帧 (\d+)/) || [])[1]);
    const nAfter = Number((after.match(/帧 (\d+)/) || [])[1]);
    check('点 3 次「+1 帧」前进 3 帧', nAfter === nBefore + 3, `${nBefore} -> ${nAfter}`);

    for (let i = 0; i < 2; i++) {
      await cdp.eval(`document.getElementById('btnPrev').click()`);
      await sleep(420);
    }
    const back = await cdp.eval(`document.getElementById('tcFrame').textContent`);
    const nBack = Number((back.match(/帧 (\d+)/) || [])[1]);
    check('点 2 次「-1 帧」退回 2 帧', nBack === nAfter - 2, `${nAfter} -> ${nBack}`);

    // 后退按钮在首帧时不能越界
    await cdp.eval(`document.getElementById('btnFirst').click()`);
    await sleep(500);
    await cdp.eval(`document.getElementById('btnPrev').click()`);
    await sleep(500);
    const atZero = await cdp.eval(`(document.getElementById('tcFrame').textContent.match(/帧 (\\d+)/)||[])[1]`);
    check('首帧再退不会越界成负数', Number(atZero) === 0, String(atZero));

    // ★ 回归：连点「+1 / +10」（不等每次抽帧完成）。
    // 以前 _setLoading 用引用计数，旧请求被 abort 时 finally 里 seq 对不上、
    // 跳过 _setLoading(false)，可它开头的 +1 已经记进去了 —— 计数回不到 0，
    // 「抽帧中」就永久挂在画面上。现在改成布尔开关，连点再多次也得消失。
    console.log('\n[3b] 连点后的「抽帧中」');
    await cdp.eval(`(() => {
      const next = document.getElementById('btnNext');
      const next10 = document.getElementById('btnNext10');
      for (let i = 0; i < 5; i++) { next.click(); next10.click(); }
    })()`);
    await sleep(3000);
    const loadingHidden = await cdp.eval(`document.getElementById('vpLoading').classList.contains('hidden')`);
    check('连点 +1/+10 后「抽帧中」会消失', loadingHidden,
      await cdp.eval(`document.getElementById('vpLoading').className`));
    // 连点完画面还得是能用的（最后一张图到位、帧号与图一致）
    const afterBurst = await cdp.eval(`(() => {
      const m = document.getElementById('tcFrame').textContent.match(/帧 (\\d+)/);
      return { frame: m ? Number(m[1]) : -1,
               imgVisible: !document.getElementById('frameImg').hidden };
    })()`);
    check('连点后停在最后一帧的画面', afterBurst.frame > 0 && afterBurst.imgVisible,
      JSON.stringify(afterBurst));

    console.log('\n[4] 跳转');
    // 第 1000 帧得片子够长才存在。手机竖屏录屏常常只有两百多帧，
    // 这时正确行为是钳到末帧，所以期望值按实际总帧数取，别写死 1000
    const totalFrames = Number(await cdp.eval(
      `(document.getElementById('tcFrame').textContent.match(/\\/\\s*(\\d+)/)||[])[1]`) || 0);
    const wantJump = Math.min(1000, Math.max(1, totalFrames - 1));
    await cdp.eval(`(() => {
      const i = document.getElementById('jumpInput');
      i.value = '${wantJump}';
      document.getElementById('btnJump').click();
    })()`);
    await sleep(900);
    const jumped = await cdp.eval(`(document.getElementById('tcFrame').textContent.match(/帧 (\\d+)/)||[])[1]`);
    check(`输入 ${wantJump} 跳转到第 ${wantJump} 帧`, Number(jumped) === wantJump, String(jumped));

    console.log('\n[5] 拖时间轴');
    await cdp.eval(`(() => {
      const tl = document.getElementById('timeline');
      const r = tl.getBoundingClientRect();
      const y = r.top + r.height / 2;
      const mk = (type, x) => new PointerEvent(type, {
        pointerId: 1, bubbles: true, cancelable: true, clientX: x, clientY: y,
        pointerType: 'mouse', button: 0, buttons: 1,
      });
      tl.setPointerCapture = () => {};
      tl.releasePointerCapture = () => {};
      tl.dispatchEvent(mk('pointerdown', r.left + r.width * 0.75));
      tl.dispatchEvent(mk('pointermove', r.left + r.width * 0.75));
      tl.dispatchEvent(mk('pointerup', r.left + r.width * 0.75));
    })()`);
    await sleep(1100);
    const scrub = await cdp.eval(`({
      frame: (document.getElementById('tcFrame').textContent.match(/帧 (\\d+)/)||[])[1],
      tc: document.getElementById('tcMain').textContent,
    })`);
    // 拖到 75% 位置，帧号应该在总帧数的 70%~80% 之间
    const total = Number((el.tcFrame.match(/\/ (\d+)/) || [])[1]);
    const f = Number(scrub.frame);
    check('拖到 75% 位置，帧号落在合理区间',
      f > total * 0.68 && f < total * 0.82, `帧 ${f} / 总 ${total}`);

    console.log('\n[6] 导出面板联动');
    const vis = async (id) => cdp.eval(
      `!document.getElementById('${id}').classList.contains('hidden')`);
    check('默认「当前这一帧」：间隔组隐藏', !(await vis('intervalGroup')));
    check('默认「当前这一帧」：帧号组隐藏', !(await vis('listGroup')));

    await cdp.eval(`(() => {
      const s = document.getElementById('modeSelect');
      s.value = 'interval';
      s.dispatchEvent(new Event('change'));
    })()`);
    await sleep(250);
    check('切到「按间隔」：间隔组出现', await vis('intervalGroup'));
    check('切到「按间隔」：帧号组仍隐藏', !(await vis('listGroup')));

    await cdp.eval(`(() => {
      const s = document.getElementById('modeSelect');
      s.value = 'list';
      s.dispatchEvent(new Event('change'));
    })()`);
    await sleep(250);
    check('切到「指定帧号」：帧号组出现', await vis('listGroup'));
    check('切到「指定帧号」：间隔组隐藏', !(await vis('intervalGroup')));

    check('默认 PNG 时质量选择器隐藏', !(await vis('qualityGroup')));
    await cdp.eval(`(() => {
      const s = document.getElementById('fmtSelect');
      s.value = 'jpg';
      s.dispatchEvent(new Event('change'));
    })()`);
    await sleep(250);
    check('切到 JPG 时质量选择器出现', await vis('qualityGroup'));

    console.log('\n[7] 实际导出一次（真实落盘）');
    await cdp.eval(`(() => {
      const f = document.getElementById('fmtSelect'); f.value='png';
      f.dispatchEvent(new Event('change'));
      const m = document.getElementById('modeSelect'); m.value='single';
      m.dispatchEvent(new Event('change'));
      document.getElementById('btnExport').click();
    })()`);

    let exportDone = false;
    let expText = '';
    for (let i = 0; i < 40; i++) {
      await sleep(400);
      expText = await cdp.eval(`document.getElementById('epText').textContent`);
      if (/完成/.test(expText) || /失败/.test(expText) || /取消/.test(expText)) {
        exportDone = true;
        break;
      }
    }
    check('导出任务跑完了', exportDone, expText);
    check('导出成功', /完成 \d+ 张/.test(expText), expText);
    console.log('     ', expText);

    /* ---------------------------------------------------------------
       [8] 播放 / 暂停
       这一节是「点暂停没反应」那个 bug 的回归用例：
       当时的写法是先 pause() 再 togglePlay()，pause() 同步生效，
       导致 togglePlay() 永远走 play() 分支 —— 只能播、停不下来。
       --------------------------------------------------------------- */
    console.log('\n[8] 播放 / 暂停');
    if (el.mode !== 'video') {
      console.log('     当前是「逐帧抽取」模式（这个格式浏览器解不了），播放/暂停不可用，跳过');
    } else {
      const fps = parseFps(el.stageInfo);
      const vstate = () => cdp.eval(`(() => {
        const v = document.getElementById('video');
        const m = document.getElementById('tcFrame').textContent.match(/帧 (\\d+)/);
        return {
          paused: v.paused,
          t: v.currentTime,
          frame: m ? Number(m[1]) : -1,
          icon: document.getElementById('btnPlay').textContent,
        };
      })()`);
      const clickPlay = () => cdp.eval(`document.getElementById('btnPlay').click()`);

      // 播放头得离开片尾：上一节拖过时间轴，而在两秒多的手机录屏里
      // 拖一下就贴在最后一帧 —— 这时点 ▶ 会「播一下立刻结束」，
      // 表现为按钮没反应、图标不变，全是测试数据造成的误报。
      // 先定位到片长 10% 的位置（离开头、也离结尾很远）。
      await cdp.eval(`(() => {
        const tot = document.getElementById('tcFrame').textContent;
        const total = Number((tot.match(/\\/\\s*(\\d+)/)||[])[1] || 0);
        const i = document.getElementById('jumpInput');
        i.value = String(Math.max(0, Math.floor(total * 0.1)));
        document.getElementById('btnJump').click();
      })()`);
      await sleep(800);

      await clickPlay();
      await sleep(1000);
      const s1 = await vstate();
      check('点 ▶ 能开始播放', s1.paused === false, JSON.stringify(s1));
      check('播放时按钮显示暂停图标 ❚❚', s1.icon === '❚❚', s1.icon);

      // ★ 回归点：修复前这一步必定失败（一直在播，停不下来）
      await clickPlay();
      await sleep(1000);
      const s2 = await vstate();
      check('再点一次真的暂停住了（本次 bug 的回归）', s2.paused === true, JSON.stringify(s2));
      check('暂停后按钮变回 ▶', s2.icon === '▶', s2.icon);

      const expect = Math.floor(s2.t * fps + 1e-6);
      check('暂停后帧号对齐到眼前这一帧', Math.abs(s2.frame - expect) <= 1,
        `显示 ${s2.frame}，按时间算 ${expect}（fps=${fps}）`);
      console.log(`     暂停在 ${s2.t.toFixed(3)}s → 帧 ${s2.frame}`);

      // 空格能切换
      await cdp.eval(`document.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }))`);
      await sleep(900);
      const s3 = await vstate();
      check('空格键能开始播放', s3.paused === false, JSON.stringify(s3));

      // 长按空格（repeat=true）不应该把状态反复翻转
      await clickPlay();
      await sleep(1100);
      const s4 = await vstate();
      await cdp.eval(`(() => {
        for (let i = 0; i < 5; i++) {
          document.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', repeat: true, bubbles: true }));
        }
      })()`);
      await sleep(600);
      const s5 = await vstate();
      check('长按空格不会反复翻转播放状态', s5.paused === s4.paused,
        `repeat 前 paused=${s4.paused} → 后 ${s5.paused}`);
    }

    console.log('\n[9] 时间轴缩略图');

    // 把鼠标"放"到时间轴的某个比例位置，读回气泡的状态
    const hoverAt = async (ratio) => cdp.eval(`(() => {
      const tl = document.getElementById('timeline');
      const r = tl.getBoundingClientRect();
      const x = r.left + r.width * ${ratio};
      const y = r.top + r.height / 2;
      tl.dispatchEvent(new PointerEvent('pointermove', {
        pointerId: 1, bubbles: true, cancelable: true,
        clientX: x, clientY: y, pointerType: 'mouse', button: 0, buttons: 0,
      }));
      const h = document.getElementById('tlHover');
      const img = document.getElementById('tlHoverImg');
      const hr = h.getBoundingClientRect();
      const tr = tl.getBoundingClientRect();
      return {
        visible: !h.classList.contains('hidden'),
        noThumb: h.classList.contains('no-thumb'),
        src: img.getAttribute('src') || '',
        natW: img.naturalWidth || 0,
        natH: img.naturalHeight || 0,
        time: document.getElementById('tlHoverTime').textContent,
        imgW: img.offsetWidth || 0,
        imgH: img.offsetHeight || 0,
        overflowL: hr.left < tr.left - 1,
        overflowR: hr.right > tr.right + 1,
      };
    })()`);

    // 缩略图是后台预取的（24 张左右，并发 5），给它最多 20 秒
    let hv = null;
    for (let i = 0; i < 50; i++) {
      hv = await hoverAt(0.5);
      if (!hv.noThumb && hv.src.startsWith('blob:')) break;
      await sleep(400);
    }
    check('悬停时气泡出现', hv.visible);
    check('缩略图已生成（不再是无图状态）', !hv.noThumb, JSON.stringify(hv).slice(0, 160));
    check('缩略图是本地 blob，没走网络', hv.src.startsWith('blob:'), hv.src.slice(0, 40));
    check('缩略图真的解码出来了', hv.natW > 0 && hv.natH > 0, `${hv.natW}x${hv.natH}`);
    check('缩略图有实际显示尺寸', hv.imgW >= 40 && hv.imgH >= 40, `${hv.imgW}x${hv.imgH}`);
    // 缩略图气泡是按片源宽高比算的，竖屏片源出来就是「窄高」的（比如 59×132）。
    // 所以只要求有尺寸且比例对，不能假设它一定是横的
    const srcRatio = hv.natW / (hv.natH || 1);
    const showRatio = hv.imgW / (hv.imgH || 1);
    check('缩略图保持了片源宽高比',
      srcRatio > 0 && Math.abs(showRatio - srcRatio) / srcRatio < 0.08,
      `显示 ${showRatio.toFixed(3)} vs 源 ${srcRatio.toFixed(3)}`);
    console.log(`     缩略图显示 ${hv.imgW}x${hv.imgH}px（源图 ${hv.natW}x${hv.natH}）`);
    check('气泡上有时间码', /^\d\d:\d\d:\d\d\.\d\d\d$/.test(hv.time), hv.time);

    // 时间码要跟着鼠标走
    const midTime = hv.time;
    const left = await hoverAt(0.15);
    check('移到左边后时间码变化', left.time !== midTime, `${midTime} -> ${left.time}`);
    const right = await hoverAt(0.85);
    check('移到右边后时间码变化', right.time !== midTime, `${midTime} -> ${right.time}`);

    // 不同位置应该是不同的画面（同一张说明取样/查表错了）
    check('左右两处显示的是不同缩略图', left.src !== right.src,
      `${left.src.slice(-20)} vs ${right.src.slice(-20)}`);

    // 贴边时气泡要夹在轨道内，不能飘出窗口
    const edgeL = await hoverAt(0.001);
    const edgeR = await hoverAt(0.999);
    check('贴最左时气泡不溢出', !edgeL.overflowL,
      `left=${edgeL.overflowL} time=${edgeL.time}`);
    check('贴最右时气泡不溢出', !edgeR.overflowR,
      `right=${edgeR.overflowR} time=${edgeR.time}`);

    // 鼠标离开要收起
    await cdp.eval(`document.getElementById('timeline')
      .dispatchEvent(new PointerEvent('pointerleave', { pointerId: 1, bubbles: false }))`);
    await sleep(120);
    const gone = await cdp.eval(
      `document.getElementById('tlHover').classList.contains('hidden')`);
    check('鼠标移出后气泡收起', gone);

    // 单独截一张「正悬停在缩略图上」的图，方便肉眼确认效果
    // （最后那张全页截图里气泡是收起的，看不到缩略图）
    await hoverAt(0.62);
    await sleep(250);
    try {
      const { writeFile } = await import('node:fs/promises');
      const { join: j } = await import('node:path');
      const shot = await cdp.send('Page.captureScreenshot', { format: 'jpeg', quality: 90 });
      await writeFile(j(process.cwd(), 'screenshot-thumb.jpg'), Buffer.from(shot.data, 'base64'));
      console.log('     缩略图效果图：screenshot-thumb.jpg');
    } catch (e) {
      console.log('     缩略图截图失败（不影响测试）:', e.message);
    }

    console.log('\n[10] 换视频（不用关标签页重开）');

    // 读当前帧号的辅助：帧号区文案是「帧 N / M」
    const curFrame = async () => Number(
      (await cdp.eval(`document.getElementById('tcFrame').textContent`)).match(/\d+/)[0]);

    check('载入后顶栏出现「换视频」按钮', await vis('btnSwitch'));
    const sid1 = await cdp.eval(`document.body.dataset.sid || ''`);
    const frameBefore = await curFrame();

    await cdp.eval(`document.getElementById('btnSwitch').click()`);
    await sleep(300);
    check('点「换视频」切回选择界面',
      await cdp.eval(`!document.getElementById('dropzone').classList.contains('hidden')
        && document.getElementById('stage').classList.contains('hidden')`));
    check('选择界面告知当前在用哪个视频',
      /当前：/.test(await cdp.eval(`document.getElementById('dzCurrent').textContent`)),
      await cdp.eval(`document.getElementById('dzCurrent').textContent`));
    check('出现「回到当前视频」按钮（可以反悔）', await vis('btnBack'));

    // 选择界面里快捷键必须停用：否则空格会在看不见的地方把视频播起来
    await cdp.eval(`document.dispatchEvent(new KeyboardEvent('keydown',
      { key: 'ArrowRight', bubbles: true }))`);
    await sleep(200);
    const frameWhilePicking = await curFrame();
    check('选择界面里方向键不生效', frameWhilePicking === frameBefore,
      `${frameBefore} -> ${frameWhilePicking}`);

    // 反悔：回到原来的视频，位置不能变
    await cdp.eval(`document.getElementById('btnBack').click()`);
    await sleep(300);
    check('点「回到当前视频」回到工作界面', await vis('stage'));
    const frameBack = await curFrame();
    check('回到当前视频后帧号没被重置', frameBack === frameBefore,
      `${frameBefore} -> ${frameBack}`);

    // 真正换一个：走「输入本地路径」（零拷贝，比重新上传快得多）
    await cdp.eval(`document.getElementById('btnSwitch').click()`);
    await sleep(200);
    await cdp.eval(`document.getElementById('btnByPath').click()`);
    await sleep(250);
    await cdp.eval(`(() => {
      document.getElementById('pathInput').value = ${JSON.stringify(videoPath)};
      document.getElementById('btnPathOk').click();
    })()`);

    let switched = false;
    for (let i = 0; i < 60; i++) {
      const sid = await cdp.eval(`document.body.dataset.sid || ''`);
      const onStage = await cdp.eval(
        `!document.getElementById('stage').classList.contains('hidden')`);
      if (onStage && sid && sid !== sid1) { switched = true; break; }
      await sleep(300);
    }
    check('换视频成功，会话已换新', switched, `旧 ${sid1.slice(0, 6)}`);
    // 新会话要抽完首帧才算真正就位（attach 里有一次取图），别用死等
    let frameAfterSwitch = -1;
    for (let i = 0; i < 40; i++) {
      frameAfterSwitch = await curFrame();
      if (frameAfterSwitch === 0) break;
      await sleep(200);
    }
    check('换视频后帧号归零', frameAfterSwitch === 0, String(frameAfterSwitch));
    check('换视频后回到工作界面', await vis('stage'));
    check('换视频后「换视频」按钮还在', await vis('btnSwitch'));

    // 旧会话是前端主动删的（异步），给它一点时间落地
    let staleStatus = 0;
    for (let i = 0; i < 10; i++) {
      staleStatus = await cdp.eval(`fetch('/api/info/${sid1}').then(r => r.status)`);
      if (staleStatus === 404) break;
      await sleep(200);
    }
    check('旧会话已被清理（不是泄漏在后台）', staleStatus === 404, String(staleStatus));

    console.log('\n[11] 有没有 JS 报错');
    check('没有未捕获异常', cdp.errors.length === 0, cdp.errors.slice(0, 3).join(' | '));
    check('没有 console.error', cdp.consoleErrors.length === 0,
      cdp.consoleErrors.slice(0, 3).join(' | '));
    if (cdp.errors.length) console.log('     异常:', cdp.errors.slice(0, 3));

    // 顺手存一张截图，方便看效果 / 写文档。
    // 先跳到 60% 处 —— 片头经常是黑帧或版权页，拿那个当门面不好看
    try {
      await cdp.eval(`(() => {
        const btn = document.getElementById('btnJump');
        const total = Number(document.getElementById('tcFrame').textContent
          .match(/\\/ (\\d+)/)[1]);
        document.getElementById('jumpInput').value = String(Math.round(total * 0.6));
        btn.click();
        return total;
      })()`);
      await sleep(1200);
    } catch { /* 跳不过去就直接截当前画面 */ }

    try {
      const { writeFile } = await import('node:fs/promises');
      const { join: j } = await import('node:path');
      const shot = await cdp.send('Page.captureScreenshot', { format: 'jpeg', quality: 88 });
      const out = j(process.cwd(), 'screenshot.jpg');
      await writeFile(out, Buffer.from(shot.data, 'base64'));
      console.log('\n界面截图已保存：' + out);
    } catch (e) {
      console.log('\n截图失败（不影响测试结果）:', e.message);
    }

    console.log('\n' + '='.repeat(58));
    console.log(`通过 ${pass} 项，失败 ${fail} 项`);
    if (failures.length) {
      console.log('\n失败明细：');
      failures.forEach((f) => console.log('  -', f));
    }
    console.log('='.repeat(58));
  } finally {
    try { proc.kill(); } catch { /* 忽略 */ }
  }

  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => {
  console.error('\nUI 测试出错:', e.message);
  process.exit(1);
});
