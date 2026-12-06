'use strict';
(() => {
  const RATE = 16000, LIMIT = 30;
  const unavailable = '语音暂不可用，请直接键入指令。';
  const silence = '未识别到清晰语音，请重试或键入指令。';

  // 先合并采样，再按完整时间轴转换，避免块边界累积舍入误差。
  function wav(s) {
    const samples = new Float32Array(s.count);
    let cursor = 0;
    for (const chunk of s.chunks) { samples.set(chunk, cursor); cursor += chunk.length; }
    const ratio = s.rate / RATE, n = Math.floor(samples.length / ratio);
    const buffer = new ArrayBuffer(44 + n * 2), view = new DataView(buffer);
    const tag = (pos, text) => { for (let i = 0; i < text.length; i++) view.setUint8(pos+i, text.charCodeAt(i)); };
    tag(0,'RIFF'); view.setUint32(4,36+n*2,true); tag(8,'WAVE'); tag(12,'fmt ');
    view.setUint32(16,16,true); view.setUint16(20,1,true); view.setUint16(22,1,true);
    view.setUint32(24,RATE,true); view.setUint32(28,RATE*2,true); view.setUint16(32,2,true); view.setUint16(34,16,true);
    tag(36,'data'); view.setUint32(40,n*2,true);
    for (let i=0; i<n; i++) {
      const begin=Math.floor(i*ratio), end=Math.min(samples.length,Math.max(begin+1,Math.floor((i+1)*ratio)));
      let sum=0; for (let j=begin; j<end; j++) sum+=samples[j];
      const v=Math.max(-1,Math.min(1,sum/(end-begin)));
      view.setInt16(44+i*2,Math.round(v*(v<0 ? 32768 : 32767)),true);
    }
    return buffer;
  }

  function create({state, draft, finish, fail}) {
    let current = null;
    const active = s => current === s;
    function phase(s, name) { s.phase = name; state(name); }
    function release(s) {
      clearTimeout(s.watch); clearTimeout(s.limit); clearInterval(s.tick);
      if (s.processor) s.processor.onaudioprocess = null;
      for (const node of [s.source,s.processor]) { try { node?.disconnect(); } catch {} }
      for (const track of s.stream?.getTracks() || []) { track.onended=null; track.stop(); }
      if (s.ctx && s.ctx.state !== 'closed') s.ctx.close().catch(() => {});
      s.ctx = s.stream = s.source = s.processor = null;
    }
    function clear(s) {
      if (!active(s)) return false;
      current=null; release(s); s.controller.abort(); s.chunks.length=0;
      if (s.r) {
        s.r.onerror=s.r.onresult=s.r.onend=s.r.onstart=null;
        try { s.r.abort(); } catch {}
      }
      state('idle'); return true;
    }
    function error(s, msg) { if (clear(s)) fail(msg); }
    function done(s, text) {
      if (!clear(s)) return;
      if (text.trim()) finish(text.trim()); else fail(silence);
    }
    async function request(s, path, options, ms) {
      const res=await fetch('/api/asr/'+path,{...options, cache:'no-store', mode:'same-origin', redirect:'error',
        signal:AbortSignal.any([s.controller.signal,AbortSignal.timeout(ms)])});
      if (!res.ok) throw Error('语音识别未完成，请重试或键入指令。');
      return res.json();
    }
    async function decode(s) {
      const data=await request(s,'audio',{method:'POST',headers:{'Content-Type':'audio/wav'},body:wav(s)},55000);
      if (typeof data.text !== 'string') throw Error('未收到有效的语音识别结果。');
      return data.text.trim();
    }
    async function stop() {
      const s=current;
      if (!s || s.phase!=='recording') return;
      phase(s,'finishing'); release(s);
      try {
        if (s.r) {
          s.watch=setTimeout(() => error(s,'未收到最终识别结果，请重试或键入。'),6000);
          s.r.stop(); return;
        }
        if (!s.count || !s.audible) return error(s,silence);
        // 录音已释放。等待在途预览，避免并发占用单实例识别器。
        await s.pending;
        if (active(s)) done(s, await decode(s));
      } catch { error(s,'最终识别未完成，请重试或键入指令。'); }
    }
    function started(s) {
      clearTimeout(s.watch); s.limit=setTimeout(stop,LIMIT*1000); phase(s,'recording');
    }
    async function microphone(s, Context) {
      const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1},video:false});
      if (!active(s)) { stream.getTracks().forEach(t=>t.stop()); return; }
      s.stream=stream;
      stream.getAudioTracks().forEach(t=>{ t.onended=()=>error(s,'麦克风已断开，请检查后重试。'); });
      const ctx=s.ctx=new Context();
      await ctx.resume(); if (!active(s)) return;
      s.rate=ctx.sampleRate; s.source=ctx.createMediaStreamSource(stream);
      s.processor=ctx.createScriptProcessor(2048,1,1);
      s.processor.onaudioprocess=e=>{
        if (!active(s) || s.phase!=='recording') return;
        const data=e.inputBuffer.getChannelData(0), chunk=data.slice(0, Math.min(data.length,LIMIT*s.rate-s.count));
        s.chunks.push(chunk); s.count+=chunk.length;
        if (!s.audible) s.audible=chunk.some(v=>Math.abs(v)>0.001);
        if (s.count>=LIMIT*s.rate) stop();
      };
      // 输出缓冲保持静音；连接输出仅用来驱动浏览器采样回调。
      s.source.connect(s.processor); s.processor.connect(ctx.destination);
      started(s);
      s.tick=setInterval(()=>{
        if (!active(s) || s.phase!=='recording' || s.pending || !s.audible || s.count===s.lastCount) return;
        s.lastCount=s.count;
        s.pending=decode(s).then(text=>{
          if (active(s) && s.phase==='recording' && text) draft(text);
        }).catch(()=>{}).finally(()=>{s.pending=null;});
      },2000);
    }
    async function installedRecognizer(s) {
      const R=window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!R || typeof R.available!=='function') return false;
      const r=new R();
      if (!('processLocally' in r) || await R.available({langs:['zh-CN'],processLocally:true}) !== 'available' || !active(s)) return false;
      r.processLocally=true; if (r.processLocally!==true) return false;
      s.r=r; r.lang='zh-CN'; r.interimResults=true; r.continuous=true; r.maxAlternatives=1;
      r.onstart=()=>{ if (active(s) && s.phase==='starting') started(s); };
      r.onresult=e=>{
        if (!active(s)) return;
        const all=Array.from(e.results); s.final=all.filter(x=>x.isFinal).map(x=>x[0].transcript).join('');
        if (s.phase==='recording') draft(all.map(x=>x[0].transcript).join(''));
      };
      r.onerror=()=>error(s,'未能完成录音，请检查麦克风权限后重试或键入。');
      r.onend=()=>{ if (s.phase==='finishing') done(s,s.final || ''); else error(s,'录音已中断，请重试或键入。'); };
      r.start(); return true;
    }
    async function start() {
      if (current || location.protocol!=='http:' || !['localhost','127.0.0.1'].includes(location.hostname)) return;
      const s=current={controller:new AbortController(),chunks:[],count:0}; phase(s,'starting');
      s.watch=setTimeout(()=>error(s,'语音未启动，请检查麦克风权限后重试。'),30000);
      try {
        const Context=window.AudioContext || window.webkitAudioContext;
        let ready=false;
        if (Context && navigator.mediaDevices?.getUserMedia) {
          try { ready=(await request(s,'ready',{},5000)).ready===true; } catch {}
        }
        if (!active(s)) return;
        if (ready) await microphone(s,Context);
        else if (!(await installedRecognizer(s))) error(s,unavailable);
      } catch (e) { error(s, e.name==='NotAllowedError' ? '麦克风权限被拒绝，请允许使用麦克风或键入指令。' : unavailable); }
    }
    return {start,stop,cancel(){ if (current) clear(current); }};
  }
  window.createVoiceInput=create;
})();
