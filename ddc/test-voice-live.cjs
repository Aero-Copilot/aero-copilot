'use strict';
// 真实链路冒烟测试：浏览器虚拟麦克风播放一段普通话 → 地面站录音 → 本机 SenseVoice 识别 → 可编辑草稿。
// 前置：地面站（80）与识别服务（8899）已启动。全程不点击发送，不使用物理麦克风。
// 复跑：node test-voice-live.cjs
// 可选环境变量：AERO_STATION、AERO_VOICE_SAMPLE（音频文件）、AERO_VOICE_EXPECT（期望包含的文字）、
// AERO_FAKE_RATE（虚拟麦克风采样率）、AERO_RECORD_MS（录音毫秒数）、AERO_TEST_BROWSER。
const assert = require('node:assert/strict');
const { execFileSync, spawn } = require('node:child_process');
const fs = require('node:fs');
const { once } = require('node:events');
const os = require('node:os');
const path = require('node:path');

const STATION = process.env.AERO_STATION || 'http://127.0.0.1';
// 模型和依赖默认在项目外，可用 AERO_MODELS_ROOT / AERO_VENV 覆盖。
const AERO_HOME = path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), '.cache'), 'AeroCopilot');
const MODELS = process.env.AERO_MODELS_ROOT || path.join(AERO_HOME, 'models');
const VENV = process.env.AERO_VENV || path.join(AERO_HOME, 'venv');
const SAMPLE = process.env.AERO_VOICE_SAMPLE || path.join(MODELS, 'iic', 'SenseVoiceSmall', 'example', 'zh.mp3');
const EXPECT = process.env.AERO_VOICE_EXPECT || '开放时间早上9点至下午5点';
const RATE = Number(process.env.AERO_FAKE_RATE || 48000);
const RECORD_MS = Number(process.env.AERO_RECORD_MS || 8000);
// 只做解码和重采样，生成虚拟麦克风需要的 16 位 PCM WAV。
const RESAMPLE = [
  'import math, sys',
  'import soundfile as sf',
  'from scipy.signal import resample_poly',
  'x, sr = sf.read(sys.argv[1], dtype=\'float32\', always_2d=True)',
  'target = int(sys.argv[3])',
  'x = x.mean(axis=1)',
  'if target != sr:',
  '    g = math.gcd(target, sr)',
  '    x = resample_poly(x, target // g, sr // g)',
  'sf.write(sys.argv[2], x, target, subtype=\'PCM_16\', format=\'WAV\')',
].join('\n');

const json = url => fetch(url).then(r => r.json());

async function main() {
  const ready = await json(STATION + '/api/asr/ready').catch(() => null);
  assert.equal(ready?.ready, true, '识别服务未就绪，请先启动 asr_app.py');
  const count = async () => (await json(STATION + '/api/state')).history.length;
  const before = await count();
  const browser = [process.env.AERO_TEST_BROWSER,
    path.join(process.env['ProgramFiles(x86)'] || '', 'Microsoft/Edge/Application/msedge.exe'),
    path.join(process.env.ProgramFiles || '', 'Google/Chrome/Application/chrome.exe')]
    .find(p => p && fs.existsSync(p));
  assert.ok(browser, '未找到本机 Chromium/Edge，可设置 AERO_TEST_BROWSER');
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'aero-voice-live-'));
  const wav = path.join(work, 'voice.wav'), profile = path.join(work, 'profile');
  let child, ws;
  try {
    execFileSync(path.join(VENV, 'Scripts', 'python.exe'), ['-c', RESAMPLE, SAMPLE, wav, String(RATE)],
      { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    child = spawn(browser, ['--headless=new', '--disable-gpu', '--disable-background-networking', '--disable-extensions',
      '--no-first-run', '--no-default-browser-check', '--mute-audio', '--autoplay-policy=no-user-gesture-required',
      '--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream', '--use-file-for-fake-audio-capture=' + wav,
      '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'],
      { windowsHide: true, stdio: ['ignore', 'ignore', 'pipe'] });
    const browserWS = await new Promise((resolve, reject) => {
      let log = ''; const timer = setTimeout(() => reject(Error('等待浏览器调试端口超时')), 15000);
      child.once('error', e => { clearTimeout(timer); reject(e); });
      child.once('exit', code => { clearTimeout(timer); reject(Error(`浏览器提前退出 ${code}`)); });
      child.stderr.on('data', chunk => {
        log = (log + chunk).slice(-8000); const m = log.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[\w-]+)/);
        if (m) { clearTimeout(timer); resolve(m[1]); }
      });
    });
    const targets = await json(`http://${new URL(browserWS).host}/json/list`);
    ws = new WebSocket(targets.find(t => t.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
    let seq = 0; const pending = new Map(), errors = [];
    ws.onmessage = ({ data }) => { const m = JSON.parse(data);
      if (m.id) pending.get(m.id)?.(m);
      if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails.text);
    };
    const call = (method, params = {}) => new Promise((resolve, reject) => {
      const id = ++seq; const timer = setTimeout(() => { pending.delete(id); reject(Error(method + ' 超时')); }, 15000);
      pending.set(id, m => { pending.delete(id); clearTimeout(timer); m.error ? reject(Error(m.error.message)) : resolve(m.result); });
      ws.send(JSON.stringify({ id, method, params }));
    });
    const evaluate = async expression => {
      const r = await call('Runtime.evaluate', { expression, returnByValue: true });
      if (r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
      return r.result.value;
    };
    const until = async (expression, ms = 5000) => {
      const end = Date.now() + ms;
      while (Date.now() < end) { if (await evaluate(expression)) return; await new Promise(r => setTimeout(r, 100)); }
      throw Error('等待页面断言超时：' + expression);
    };
    const text = id => evaluate(`document.querySelector('#${id}').textContent`);
    const click = () => evaluate("document.querySelector('#voiceToggle').click()");

    await call('Runtime.enable'); await call('Page.enable');
    await call('Page.navigate', { url: STATION + '/' });
    await until("document.readyState==='complete' && document.querySelector('#voiceToggle')?.disabled===false");
    assert.equal(await text('voiceLabel'), '开始说话');
    await click();
    await until("document.querySelector('#voiceToggle').classList.contains('recording')", 30000);
    assert.equal(await text('voiceLabel'), '结束录音');
    await new Promise(r => setTimeout(r, RECORD_MS));
    const draft = await text('voiceTranscript');
    const stopped = Date.now();
    await click();
    assert.equal(await evaluate("document.querySelector('#voiceToggle').classList.contains('recording')"), false);
    await until("document.querySelector('#voiceLabel').textContent==='开始说话'", 60000);
    const final = await evaluate("document.querySelector('#command').value");
    console.log(`录音中草稿：${draft || '（空）'}`);
    console.log(`结束后的文字（${((Date.now() - stopped) / 1000).toFixed(1)} 秒）：${final || '（空）'}`);
    console.log(`页面提示：${await text('message')}`);
    assert.ok(final.includes(EXPECT), `识别文字未包含期望内容「${EXPECT}」`);
    assert.equal(await count(), before, '停止录音不应产生任何指令');
    assert.equal(await evaluate("document.querySelector('#send').disabled"), true);
    assert.deepEqual(errors, []);
    console.log('通过：单按钮开始变绿 → 录音 → 再按结束 → 真实模型转写入可编辑输入框；未发送任何指令。');
    await call('Browser.close').catch(() => {});
  } finally {
    ws?.close();
    if (child && child.exitCode === null && child.signalCode === null) {
      const stopped = once(child, 'exit').catch(() => {}); child.kill(); await stopped;
    }
    try { fs.rmSync(work, { recursive: true, force: true, maxRetries: 8, retryDelay: 150 }); }
    catch (e) { console.warn('测试临时目录未清理：', work, e.code); }
  }
}

main().catch(e => { if (e.stderr) process.stderr.write(e.stderr); console.error(e); process.exitCode = 1; });
