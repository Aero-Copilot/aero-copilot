'use strict';
// 只在规则认不出时调用本机理解服务；不联网、不读取音频。
const INTENTS = new Set(['takeoff', 'hover', 'land', 'status', 'none']);

function adapter(url = 'http://127.0.0.1:8899', timeout = 3000) {
  return {
    async understand(text) {
      try {
        const r = await fetch(url + '/ai/understand', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text }),
          redirect: 'error',
          signal: AbortSignal.timeout(timeout),
        });
        if (!r.ok) return null;
        const d = await r.json();
        if (!d || !INTENTS.has(d.intent)) return null;
        if (d.height != null && !Number.isFinite(d.height)) return null;
        return { intent: d.intent, height: d.height ?? null };
      } catch {
        return null;
      }
    },
  };
}

module.exports = { adapter };
