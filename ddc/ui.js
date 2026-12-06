'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const field = $('command'), quick = [...document.querySelectorAll('[data-phrase]')];
  const local = location.protocol === 'http:' && ['127.0.0.1','localhost'].includes(location.hostname);
  if (local) { $('pair').href = '/pair'; $('pair').hidden = false; }
  const toggle = $('voiceToggle'), transcript = $('voiceTranscript');
  let voiceState = 'idle';
  const labels = { accepted:'机载已接单', rejected:'机载拒绝', timeout:'未收到回执' };
  let revision = 0, candidate = null;
  let parsing = false, sending = false, online = false, deviceId = null, stateVersion = 0;
  let voice;
  const dash = '—';
  function message(text, error = false) { $('message').textContent = text; $('message').classList.toggle('error', error); }
  function controls() {
    const locked = !local || sending, busy = voiceState !== 'idle';
    field.disabled = locked || busy;
    quick.forEach(b => { b.disabled = locked || busy; });
    toggle.disabled = locked || !voice || (busy && voiceState !== 'recording');
    toggle.classList.toggle('recording', voiceState === 'recording');
    toggle.setAttribute('aria-pressed', String(voiceState === 'recording'));
    $('voiceLabel').textContent = {idle:'开始说话',starting:'正在准备…',recording:'结束录音',finishing:'正在整理文字…'}[voiceState];
    $('parse').disabled = locked || busy || parsing || !field.value.trim();
    $('send').disabled = locked || busy || !online || !candidate || candidate.text !== field.value.trim();
  }
  function reset() {
    revision++; candidate = null; parsing = false;
    $('wire').textContent = dash; controls(); return revision;
  }
  async function api(path, body, timeout = 5000) {
    const options = { cache:'no-store', signal:AbortSignal.timeout(timeout) };
    if (body !== undefined) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const res = await fetch('/api/' + path, options);
    let data; try { data = await res.json(); } catch { throw new Error('本机服务未返回有效数据。'); }
    if (!res.ok || data.error) throw new Error(data.error || `本机服务错误（${res.status}）。`);
    return data;
  }
  function errorText(e) { return e.name === 'TypeError' || e.name === 'TimeoutError' ? '无法连接本机服务或请求超时。' : e.message; }
  function showTime(value) {
    if (!value) return dash;
    const d = new Date(value);
    return Number.isFinite(d.getTime()) ? d.toLocaleTimeString('zh-CN',{hour12:false}) : dash;
  }
  function applyState(data, failure) {
    const id = data.device?.id ?? null;
    const live = data.online === true && id !== null;
    if (online && (!live || deviceId !== id)) { voice?.cancel(); $('voiceDraft').hidden = true; reset(); message('设备连接已变化，请重新解析并核对指令。', true); }
    online = live; deviceId = id;
    $('badge').textContent = failure ? '服务未连接' : live ? '设备在线' : '设备离线';
    $('badge').classList.toggle('online', live);
    const t = live ? data.telemetry : null;
    $('battery').textContent = Number.isFinite(t?.battery) ? `${t.battery}%` : dash;
    $('height').textContent = Number.isFinite(t?.height) ? `${t.height} m` : dash;
    $('flight').textContent = t?.flight ?? dash;
    $('deviceId').textContent = id ?? dash; $('deviceIp').textContent = data.device?.ip ?? dash;
    $('lastSeen').textContent = showTime(data.device?.lastSeen); $('lan').textContent = data.lan ?? dash;
    const fragment = document.createDocumentFragment();
    for (const item of (data.history || [])) {
      const row = document.createElement('tr'); row.title = `指令编号：${item.id}`;
      for (const text of [showTime(item.time), item.wire, labels[item.status] || '未知状态']) {
        const cell = row.insertCell(); cell.textContent = text;
      }
      fragment.append(row);
    }
    if (!fragment.childNodes.length) {
      const row = document.createElement('tr'), cell = row.insertCell();
      cell.textContent = failure ? '服务未连接，无法读取记录' : '暂无指令记录'; cell.colSpan = 3; cell.className = 'empty'; fragment.append(row);
    }
    $('rows').replaceChildren(fragment); controls();
  }
  async function refresh() {
    const ticket = ++stateVersion;
    try {
      const data = await api('state');
      if (ticket !== stateVersion) return false;
      applyState(data, false); return true;
    } catch { if (ticket === stateVersion) applyState({}, true); return false; }
  }
  async function poll() { if (!sending) await refresh(); setTimeout(poll, 1800); }
  async function preview() {
    if (!local || sending || voiceState !== 'idle' || !field.value.trim()) return;
    const token = reset(), text = field.value.trim(); parsing = true; controls(); message('正在解析指令…');
    try {
      const data = await api('preview', {text});
      if (token !== revision) return;
      if (typeof data.wire !== 'string' || !data.wire) throw new Error('未返回有效的协议指令。');
      candidate = { text, wire:data.wire, requestId:data.requestId || crypto.randomUUID() }; $('wire').textContent = data.wire;
      const heard = typeof data.matched === 'string' && data.matched ? `「${data.matched}」` : '';
      const via = data.source === 'ai' ? '（AI 理解）' : '';
      message(online ? `已识别${heard}${via}，请核对后发送。` : `已识别${heard}${via}。设备离线，不能发送。`);
    } catch (e) { if (token === revision) message(errorText(e), true); }
    finally { if (token === revision) { parsing = false; controls(); } }
  }
  async function send() {
    const cmd = candidate, target = deviceId;
    if (!local || sending || voiceState !== 'idle' || !online || !cmd || cmd.text !== field.value.trim()) return;
    sending = true; controls(); message('正在复核设备连接…');
    try {
      if (!(await refresh()) || !online || target !== deviceId || cmd !== candidate) throw new Error('连接已变化，本次指令未发送。');
      reset(); message('正在提交指令…');
      const r = await api('send', cmd);
      message(r.ok ? '已送达机载，等待执行回执。' : `未送达：${r.reason || '未知原因'}`, !r.ok);
    } catch (e) { reset(); message(`${errorText(e)} 请查看指令记录，不要重复发送。`, true); }
    finally { sending = false; controls(); await refresh(); }
  }
  // 识别回调只产生草稿，发送仍只能由独立确认按钮触发。
  voice = window.createVoiceInput?.({
    state(next) {
      voiceState = next;
      if (next === 'starting') { reset(); message('正在检查语音功能和麦克风权限…'); }
      if (next === 'recording') { transcript.textContent = '等待语音…'; message('正在录音。点击结束后可编辑文字。'); }
      if (next === 'finishing') message('已停止录音，正在识别最终文字…');
      controls();
    },
    draft(text) { transcript.textContent = text; transcript.scrollTop = transcript.scrollHeight; },
    finish(text) {
      $('voiceDraft').hidden = true; transcript.textContent = '';
      reset(); field.value = text; controls();
      if (text.length > field.maxLength) { message('识别文字较长，请编辑为一条简短指令再解析。', true); return; }
      preview();
    },
    fail(text) { $('voiceDraft').hidden = true; transcript.textContent = ''; reset(); message(text, true); }
  });
  toggle.addEventListener('click', () => {
    if (toggle.disabled) return;
    if (voiceState === 'recording') voice.stop(); else if (voiceState === 'idle') {
      $('voiceDraft').hidden = false; transcript.textContent = ''; voice.start();
    }
  });
  window.addEventListener('pagehide', () => { voice?.cancel(); $('voiceDraft').hidden = true; });
  field.addEventListener('input', () => { reset(); message('输入已更新，请解析指令。'); });
  field.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); if (!$('parse').disabled) preview(); } });
  quick.forEach(b => b.addEventListener('click', () => { if (!b.disabled) { reset(); field.value = b.dataset.phrase; preview(); } }));
  $('parse').addEventListener('click', preview); $('send').addEventListener('click', send);
  controls();
  if (local) { message('说出指令、键入文字，或选择快捷短句。'); poll(); }
  else { $('badge').textContent = '只读'; message('控制已锁定。请启动地面站，通过 http://127.0.0.1 的服务地址访问。', true); }
})();
