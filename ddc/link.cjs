'use strict';
// 地面侧 TCP 客户端：NDJSON、1 Hz 心跳、300 ms ack 重发（同 task_id/seq）、3 s 断链、1/2/5 s 重连。
// 契约：机载 RDK 开热点做服务端（默认 10.42.0.1:9527），地面主动连接。
const net = require('node:net');

const PROTOCOL_VERSION = '1.0';
const HEARTBEAT_TASK_ID = 1;
const MAX_LINE = 4096;
const STATE_CN = { 0: '待发', 1: '已接单', 2: '执行中', 3: '完成', 4: '失败', 5: '超时', 6: '已取消' };

class LineBuffer {
  constructor(max = MAX_LINE) { this.buf = Buffer.alloc(0); this.max = max; }
  feed(chunk) {
    this.buf = Buffer.concat([this.buf, chunk]);
    const lines = [];
    for (;;) {
      const index = this.buf.indexOf(10);
      if (index < 0) {
        if (this.buf.length > this.max) this.buf = Buffer.alloc(0);
        break;
      }
      const line = this.buf.subarray(0, index).toString('utf8').replace(/\r$/u, '').trim();
      this.buf = this.buf.subarray(index + 1);
      if (line) lines.push(line);
    }
    return lines;
  }
}

function create({ host = '10.42.0.1', port = 9527, clock = Date.now, reconnect = [1, 2, 5],
  ackTimeoutMs = 300, retries = 3, linkTimeoutMs = 3000, heartbeatMs = 1000, connectTimeoutMs = 3000 } = {}) {
  const target = `${host}:${port}`;
  let socket = null;
  let connected = false;
  let connecting = false;
  let stopped = false;
  let attempt = 0;
  let seq = 0;
  let nextTaskId = 1001;
  let lastRx = 0;
  let lastStatus = null;
  let lastError = '';
  let current = null; // {task_id, task_type, state}
  const pending = new Map(); // `${task_id}:${seq}` -> {resolve, timer}
  const timers = [];
  let reconnectTimer = null;

  function envelope(msgType, taskId, payload) {
    return JSON.stringify({
      protocol_version: PROTOCOL_VERSION,
      msg_type: msgType,
      task_id: taskId,
      seq: ++seq,
      ts: clock(),
      payload,
    }) + '\n';
  }

  function write(data) {
    if (!socket || !connected) return false;
    try { socket.write(data); return true; } catch { return false; }
  }

  function heartbeat() {
    write(envelope('heartbeat', HEARTBEAT_TASK_ID, { state: current && current.state === 'RUNNING' ? 'FLYING' : 'IDLE', protocol_version: PROTOCOL_VERSION }));
  }

  function onLine(line) {
    let msg;
    try { msg = JSON.parse(line); } catch { return; }
    if (!msg || typeof msg !== 'object') return;
    if (typeof msg.protocol_version === 'string' && msg.protocol_version.split('.')[0] !== PROTOCOL_VERSION.split('.')[0]) {
      lastError = `协议主版本不匹配：${msg.protocol_version}`;
      return;
    }
    if (typeof msg.msg_type !== 'string') return;
    lastRx = clock();
    if (msg.msg_type === 'ack') {
      const key = `${msg.task_id}:${msg.seq}`;
      const waiting = pending.get(key);
      if (waiting) {
        clearTimeout(waiting.timer);
        pending.delete(key);
        const p = msg.payload || {};
        waiting.resolve({ accepted: p.accepted === true, code: Number(p.code ?? -1), reason: String(p.reason || '') });
      }
      return;
    }
    if (msg.msg_type === 'status') {
      const p = msg.payload || {};
      const pose = p.pose;
      if (!Number.isInteger(p.state) || p.state < 0 || p.state > 6) return;
      if (!pose || typeof pose !== 'object') return;
      for (const key of ['x', 'y', 'z', 'timestamp', 'distance', 'yaw_error']) {
        if (!Number.isFinite(pose[key])) return;
      }
      if (!Number.isFinite(p.battery) || p.battery < 0 || p.battery > 100) return;
      if (!Number.isInteger(p.error_code)) return;
      lastStatus = {
        state: p.state,
        phase: typeof p.phase === 'string' ? p.phase : null,
        battery: Math.round(p.battery * 10) / 10,
        height: Math.round(pose.z * 1000) / 1000,
        distance: pose.distance,
        yawError: pose.yaw_error,
        batteryTime: clock(),
      };
      if (current && msg.task_id === current.task_id) current.state = p.state;
    }
  }

  function destroy() {
    if (socket) {
      socket.removeAllListeners();
      try { socket.destroy(); } catch {}
    }
    socket = null;
    connected = false;
  }

  function schedule() {
    if (stopped) return;
    const delay = reconnect[Math.min(attempt, reconnect.length - 1)] * 1000;
    attempt += 1;
    reconnectTimer = setTimeout(connect, delay);
    timers.push(reconnectTimer);
  }

  function connect() {
    if (stopped || connecting || connected) return;
    connecting = true;
    const s = net.createConnection({ host, port });
    socket = s;
    s.setNoDelay(true);
    const timer = setTimeout(() => { try { s.destroy(); } catch {} }, connectTimeoutMs);
    s.once('connect', () => {
      clearTimeout(timer);
      connecting = false;
      attempt = 0;
      connected = true;
      lastError = '';
      lastRx = clock();
      heartbeat();
    });
    s.on('data', chunk => { for (const line of new LineBuffer().feed(chunk)) onLine(line); });
    s.on('error', err => { lastError = err.code || err.message; });
    s.on('close', () => {
      clearTimeout(timer);
      connecting = false;
      if (connected) lastError = lastError || '连接已断开';
      destroy();
      schedule();
    });
  }

  function start() {
    stopped = false;
    connect();
    timers.push(setInterval(() => { if (connected) heartbeat(); }, heartbeatMs));
    timers.push(setInterval(() => {
      if (connected && clock() - lastRx > linkTimeoutMs) {
        lastError = '链路超时';
        destroy();
        schedule();
      }
    }, 250));
    return api;
  }

  function stop() {
    stopped = true;
    for (const t of timers) { try { clearInterval(t); clearTimeout(t); } catch {} }
    timers.length = 0;
    for (const [, w] of pending) { clearTimeout(w.timer); }
    pending.clear();
    destroy();
  }

  async function sendTask({ task_type, params = {}, source_text = '' } = {}) {
    if (!connected) return { ok: false, reason: '链路未连接' };
    const taskId = nextTaskId++;
    const taskSeq = seq + 1;
    const payload = { task_type, params, confirmed: true };
    if (source_text) payload.source_text = source_text;
    const line = JSON.stringify({
      protocol_version: PROTOCOL_VERSION, msg_type: 'task', task_id: taskId, seq: taskSeq, ts: clock(), payload,
    }) + '\n';
    seq = taskSeq;
    current = { task_id: taskId, task_type, state: 'PENDING' };
    for (let i = 0; i <= retries; i += 1) {
      const ack = await new Promise(resolve => {
        const key = `${taskId}:${taskSeq}`;
        const timer = setTimeout(() => { pending.delete(key); resolve(null); }, ackTimeoutMs);
        pending.set(key, { resolve, timer });
        if (!write(line)) { clearTimeout(timer); pending.delete(key); resolve(null); }
      });
      if (ack) return { ok: ack.accepted && ack.code === 0, taskId, code: ack.code, reason: ack.reason, state: ack.accepted ? 'ACCEPTED' : 'FAILED' };
    }
    current.state = 5;
    return { ok: false, taskId, code: null, reason: 'ack 超时（已重发 3 次）', state: 'TIMEOUT' };
  }

  function snapshot() {
    const live = connected && clock() - lastRx <= linkTimeoutMs;
    return {
      online: live,
      device: connected ? { id: 'rdk-x5', ip: target, lastSeen: new Date(lastRx).toISOString() } : null,
      telemetry: live && lastStatus ? {
        flight: `${STATE_CN[lastStatus.state] || lastStatus.state}${lastStatus.phase ? ` / ${lastStatus.phase}` : ''}`,
        battery: lastStatus.battery,
        height: lastStatus.height,
        distance: lastStatus.distance,
        yawError: lastStatus.yawError,
        taskState: STATE_CN[lastStatus.state] || String(lastStatus.state),
      } : null,
      link: { target, error: lastError, connected },
      lastTaskId: current ? current.task_id : 0,
    };
  }

  const api = { start, stop, sendTask, snapshot, target };
  return api;
}

module.exports = { create, LineBuffer, PROTOCOL_VERSION, STATE_CN };
