'use strict';
// 仅启动隔离的回环 UI 实例；不启动设备服务，拦截所有发送和录音请求。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { station, makeServer } = require('./server.cjs');

async function main() {
  const browser = [process.env.AERO_TEST_BROWSER,
    path.join(process.env['ProgramFiles(x86)'] || '', 'Microsoft/Edge/Application/msedge.exe'),
    path.join(process.env.ProgramFiles || '', 'Google/Chrome/Application/chrome.exe')]
    .find(p => p && fs.existsSync(p));
  assert.ok(browser, '设置 AERO_TEST_BROWSER 为本机 Chromium/Edge 的绝对路径');
  const mock = { online:false, ready:true, failAudio:false, audio:[], sent:[], forbidden:[] };
  const handle = station({ asr:{
    ready:async () => mock.ready,
    async audio(req) {
      const chunks = []; for await (const chunk of req) chunks.push(chunk);
      mock.audio.push({valid:require('./asr-proxy.cjs').validWav(Buffer.concat(chunks)), type:req.headers['content-type']});
      if (mock.failAudio) throw Object.assign(Error('测试模型不可用'),{code:503});
      return {text:'查看状态'};
    }
  }}).handler('ui');
  const json = (res, body) => { res.writeHead(200,{'Content-Type':'application/json','Cache-Control':'no-store'}); res.end(JSON.stringify(body)); };
  const server = makeServer(async (req, res) => {
    if (mock.online && req.url === '/api/state') return json(res, {online:true,device:{id:'mock-ui-only'},history:[]});
    if (req.url === '/api/send') {
      const chunks=[]; for await (const chunk of req) chunks.push(chunk);
      mock.sent.push({method:req.method, body:Buffer.concat(chunks).toString()});
      return json(res,{id:'mock-receipt'});
    }
    if (['/api/listen', '/rdk/exchange'].includes(req.url)) {
      mock.forbidden.push(req.url); res.writeHead(403); return res.end();
    }
    return handle(req, res);
  });
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${server.address().port}`;
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'aero-ui-check-'));
  const child = spawn(browser, ['--headless=new', '--disable-gpu', '--disable-background-networking',
    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream', '--autoplay-policy=no-user-gesture-required',
    '--disable-extensions', '--no-first-run', '--no-default-browser-check', '--mute-audio',
    '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'],
    {windowsHide:true, stdio:['ignore','ignore','pipe']});
  let ws;
  try {
    const browserWS = await new Promise((resolve,reject) => {
      let log = ''; const timer = setTimeout(() => reject(Error('等待浏览器调试端口超时')), 15000);
      child.once('error', e => { clearTimeout(timer); reject(e); });
      child.once('exit', code => { clearTimeout(timer); reject(Error(`浏览器提前退出 ${code}`)); });
      child.stderr.on('data', chunk => {
        log = (log + chunk).slice(-8000); const m = log.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[\w-]+)/);
        if (m) { clearTimeout(timer); resolve(m[1]); }
      });
    });
    const targets = await fetch(`http://${new URL(browserWS).host}/json/list`).then(r => r.json());
    ws = new WebSocket(targets.find(t => t.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve,reject) => { ws.onopen = resolve; ws.onerror = reject; });
    let seq = 0; const pending = new Map(), errors = [];
    ws.onmessage = ({data}) => { const m = JSON.parse(data);
      if (m.id) pending.get(m.id)?.(m);
      if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails.text);
    };
    const call = (method, params={}) => new Promise((resolve,reject) => {
      const id = ++seq; const timer = setTimeout(() => { pending.delete(id); reject(Error(method+' 超时')); }, 5000);
      pending.set(id, m => { pending.delete(id); clearTimeout(timer); m.error ? reject(Error(m.error.message)) : resolve(m.result); });
      ws.send(JSON.stringify({id,method,params}));
    });
    async function evaluate(expression) {
      const r = await call('Runtime.evaluate',{expression,returnByValue:true});
      if (r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
      return r.result.value;
    }
    async function until(expression, timeout=6000) {
      const end = Date.now() + timeout;
      while (Date.now() < end) { if (await evaluate(expression)) return; await new Promise(r => setTimeout(r,80)); }
      throw Error('等待页面断言超时：'+expression+'；当前界面：'+await evaluate("[...document.querySelectorAll('#voiceToggle,#voiceTranscript,#message')].map(el=>el.textContent).join(' / ')"));
    }
    await call('Runtime.enable'); await call('Page.enable');
    await call('Page.navigate',{url:origin});
    await until("document.readyState==='complete' && document.querySelector('#command')?.disabled===false");
    assert.equal(await evaluate("document.querySelector('h1').innerText"),'语音地面站');
    assert.equal(await evaluate("getComputedStyle(document.querySelector('.grid')).display"),'grid');
    await evaluate("document.querySelector('#command').focus()");
    await call('Input.insertText',{text:'查询状态'});
    await until("!document.querySelector('#parse').disabled");
    await evaluate("document.querySelector('#parse').click()");
    await until("document.querySelector('#wire').textContent==='STATUS'");
    assert.equal(await evaluate("document.querySelector('#send').disabled"),true);
    assert.equal(await evaluate("document.querySelector('#battery').textContent"),'—');
    await evaluate("document.querySelector('#send').click()");
    await call('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
    await until('innerWidth===390 && document.documentElement.scrollWidth<=390');
    assert.deepEqual(mock.sent,[]); assert.deepEqual(mock.audio,[]);
    console.log('通过：中文标题与网格、手动解析、离线禁发、遥测占位、390px 无横向溢出。');

    mock.online = true;
    const button = "document.querySelector('#voiceToggle')", field = "document.querySelector('#command')";
    const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
    const active = `${button}.getAttribute('aria-pressed')==='true'`;
    await until(`document.querySelector('#badge').textContent==='设备在线' && !${button}.disabled`);
    assert.equal(await evaluate("[...document.querySelectorAll('button')].filter(b=>/说话|语音|录音|识别/.test(b.textContent)).length"),1);
    const idleColor=await evaluate(`getComputedStyle(${button}).backgroundColor`);
    await click('#voiceToggle');
    await until(`${active} && !${button}.disabled`);
    await until(`(() => {const c=getComputedStyle(${button}).backgroundColor;const [r,g,b]=c.match(/\\d+/g).map(Number);return c!==${JSON.stringify(idleColor)} && g>r && g>b})()`);
    await until(`!document.querySelector('#voiceDraft').hidden && document.querySelector('#voiceTranscript').textContent.includes('查看状态') && ${active}`,18000);
    assert.equal(await evaluate("document.querySelector('#send').disabled"),true);
    assert.deepEqual(mock.sent,[]);
    const partialCount=mock.audio.length;
    await click('#voiceToggle');
    await until(`!(${active}) && !${field}.disabled && !${field}.readOnly && ${field}.value==='查看状态'`,12000);
    assert.ok(mock.audio.length>partialCount,'停止后必须识别最终录音');
    assert.ok(mock.audio.every(a=>a.valid && a.type==='audio/wav'),'必须提交 16kHz 单声道 PCM16 WAV');
    assert.deepEqual(mock.sent,[],'开始、识别、停止均不应发送指令');
    await evaluate(`${field}.focus(); ${field}.select()`);
    await call('Input.insertText',{text:'查询状态'});
    assert.equal(await evaluate("document.querySelector('#send').disabled"),true);
    await click('#parse');
    await until("document.querySelector('#wire').textContent==='STATUS' && !document.querySelector('#send').disabled");
    assert.deepEqual(mock.sent,[],'编辑、解析不得发送');
    await click('#send');
    await until("document.querySelector('#message').textContent.includes('mock-receipt')");
    assert.equal(mock.sent.length,1); assert.equal(mock.sent[0].method,'POST');
    const body=JSON.parse(mock.sent[0].body); assert.equal(body.text,'查询状态'); assert.equal(body.wire,'STATUS');
    console.log('通过：单按钮开始变绿，录音中可见识别草稿，停止不发送；修改后解析并点击发送，模拟端点仅收到 1 次 STATUS。');

    await evaluate("window.originalGUM=navigator.mediaDevices.getUserMedia; navigator.mediaDevices.getUserMedia=() => Promise.reject(new DOMException('测试拒绝录音','NotAllowedError'))");
    const beforeDenied=mock.audio.length;
    await click('#voiceToggle');
    await until(`!(${active}) && !${field}.disabled && document.querySelector('#message').classList.contains('error')`);
    assert.equal(mock.audio.length,beforeDenied); assert.equal(mock.sent.length,1);
    await evaluate('navigator.mediaDevices.getUserMedia=window.originalGUM');
    await click('#voiceToggle');
    await until(`${active} && !document.querySelector('#voiceDraft').hidden && document.querySelector('#voiceTranscript').textContent.includes('查看状态')`,18000);
    mock.failAudio = true;
    const beforeFailure = mock.audio.length;
    await click('#voiceToggle');
    await until(`!(${active}) && !${field}.disabled && document.querySelector('#message').classList.contains('error')`,12000);
    assert.ok(mock.audio.length>beforeFailure,'模型失败用例应收到最终录音'); assert.equal(mock.sent.length,1);
    assert.deepEqual(mock.forbidden,[]); assert.deepEqual(errors,[]);
    console.log('通过：拒绝麦克风权限和识别模型失败均可恢复文字输入，均未发送；设备接口调用 0，脚本异常 0。');
    await call('Browser.close').catch(() => {});
  } finally {
    ws?.close(); if(child.exitCode===null && child.signalCode===null){
      const stopped = once(child,'exit').catch(() => {}); child.kill(); await stopped;
    }
    server.closeAllConnections(); await new Promise(r => server.close(r));
    try { fs.rmSync(profile,{recursive:true,force:true,maxRetries:8,retryDelay:150}); } catch(e) { console.warn('测试浏览器临时目录未清理：',profile,e.code); }
  }
}
main().catch(e => {console.error(e); process.exitCode = 1;});
