'use strict';
// 按《地面与机载接口契约 v1.0》把一句话解析成 MissionTask。
// 与官方 ground_station/parser.py 对齐：多字关键词、长度必须带单位、范围严格校验。
const MAX_LEN = 200;

function fail(reason, message) {
  const error = Error(message);
  error.reason = reason;
  throw error;
}

const UNSUPPORTED = [
  ['上升', 'ASCEND', ['上升', '升高', '爬升']],
  ['下降', 'DESCEND', ['下降', '降低']],
  ['左移', 'STRAFE_LEFT', ['向左平移', '左移', '左侧移']],
  ['右移', 'STRAFE_RIGHT', ['向右平移', '右移', '右侧移']],
  ['前进', 'FORWARD', ['往前走', '向前走', '向前进', '前进', '向前']],
  ['停止', 'STOP', ['停止', '停下', '停住', '急停', '紧急停止', '悬停', '别动']],
  ['自动降落', 'AUTOLAND', ['自动降落', '自动着陆']],
  ['返航', 'RETURN', ['返航', '回航']],
  ['取消', 'CANCEL', ['取消', '中止']],
];
const KEYWORDS = [
  ['TAKEOFF', ['起飞', '升空', '飞起来', '升起来', '起航', '上天', '离地']],
  ['TURN', ['向左转', '向右转', '左转', '右转', '转向', '调头']],
  ['BACK', ['往后退', '向后退', '后退', '退后', '倒退', '向后', '往后']],
  ['LAND', ['降落', '着陆', '落下', '落地']],
  ['FOLLOW', ['跟着我', '跟随', '跟着', '跟踪', '跟上']],
];
const NEGATION = /(不要|不用|不必|不能|不可以|不许|禁止|先不|暂不|别|算了|等一下|等会|稍等|不了)/u;
const UNSURE = /(能不能|可不可以|要不要|是不是|是否可以|可以吗|好吗|行吗|对不对|该不该)/u;
const DIGITS = { 零: 0, 〇: 0, 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9 };
const UNITS = { 十: 10, 百: 100, 千: 1000 };
const NUM = '\\d+(?:\\.\\d+)?|[零〇一二两三四五六七八九十百]+(?:点[零〇一二三四五六七八九]+)?';

function cnInteger(text) {
  let total = 0, section = 0, number = 0;
  for (const ch of text) {
    if (ch in DIGITS) number = DIGITS[ch];
    else if (ch in UNITS) {
      const unit = UNITS[ch];
      if (number === 0) number = 1;
      section += number * unit;
      number = 0;
    } else return null;
  }
  return section + number;
}

function cnNumber(text) {
  if (!text) return null;
  if (text === '半') return 0.5;
  if (/^-?\d+(?:\.\d+)?$/u.test(text)) return Number(text);
  if (text.includes('点')) {
    const [whole, frac] = text.split('点');
    const w = whole ? cnInteger(whole) : 0;
    if (w === null) return null;
    let digits = '';
    for (const ch of frac || '') {
      if (!(ch in DIGITS)) return null;
      digits += DIGITS[ch];
    }
    return digits ? Number(`${w}.${digits}`) : w;
  }
  return cnInteger(text);
}

// 长度必须带单位；支持「一米二」「1米2」「200厘米」。
function meters(s) {
  const m = new RegExp(`(${NUM})\\s*(公分|厘米|cm|CM|米|m|M)\\s*([0-9零〇一二两三四五六七八九])?`).exec(s);
  if (!m) return null;
  let base = cnNumber(m[1]);
  if (base === null) return null;
  const [, , unit, tail] = m;
  if (['公分', '厘米', 'cm', 'CM'].includes(unit)) return base / 100;
  if (tail && !/[.点]/.test(m[1])) {
    const extra = cnNumber(tail);
    if (extra !== null) base += extra / 10;
  }
  return base;
}

function angle(s) {
  if (/调头/u.test(s)) return 180;
  const m = new RegExp(`(向左|向右|左|右)?\\s*(?:转|拐|转向)\\s*(${NUM})\\s*度?`).exec(s);
  if (!m) return null;
  const value = cnNumber(m[2]);
  if (value === null) return null;
  return /左/u.test(m[1] || '') ? -Math.abs(value) : Math.abs(value);
}

function marker(s) {
  const m = new RegExp(`(?:降落到?|着陆到?|落至?|降|落地到?)\\s*(?:第)?(${NUM})\\s*(?:号|号码|号标记)?`).exec(s);
  if (!m) return null;
  const value = cnNumber(m[1]);
  return value === null ? null : Math.round(value);
}

function matchKeyword(norm) {
  let best = null;
  for (const [type, words] of KEYWORDS) {
    for (const word of words) {
      if (norm.includes(word) && (!best || word.length > best.word.length)) best = { word, type };
    }
  }
  for (const [label, expected, words] of UNSUPPORTED) {
    for (const word of words) {
      if (norm.includes(word) && (!best || word.length > best.word.length)) best = { word, label, expected };
    }
  }
  return best;
}

function understand(text) {
  if (typeof text !== 'string') fail('EMPTY', '没有听到内容，请再说一次');
  if (text.length > MAX_LEN) fail('TOO_LONG', '这句话太长了，请只说一条指令');
  const norm = text.normalize('NFKC')
    .replace(/[\s\u3000]+/gu, '')
    .replace(/[，。、,!！?？；;：:"“”'‘’《》〈〉【】\[\]…—–_~～·（）()]/gu, '')
    .replace(/\.(?!\d)/gu, '')
    .replace(/(?<!\d)\./gu, '');
  if (!norm) fail('EMPTY', '没有听到内容，请再说一次');
  if (UNSURE.test(norm)) fail('UNSURE', '听起来像是在询问，未生成指令');
  if (NEGATION.test(norm)) fail('NEGATION', '这句话里有否定或犹豫的说法，未生成指令');

  const hit = matchKeyword(norm);
  if (!hit) fail('NO_MATCH', '这句话里没有听出任务，可说：起飞一米二、右转90度、后退两米、降落到七号码、跟随、停止');
  if (!hit.type) {
    fail('UNSUPPORTED', `识别到「${hit.label}」，但协议里还没有 ${hit.expected} 这类任务，暂不能下发`);
  }

  const task = { task_type: hit.type, params: {} };
  if (hit.type === 'TAKEOFF') {
    const height = meters(norm);
    if (height === null) fail('PARAM', '起飞要说明高度（0.3–3 米），例如「起飞一米二」');
    if (!(height >= 0.3 && height <= 3.0)) fail('RANGE', '起飞高度需在 0.3–3 米之间');
    task.params.height_m = Math.round(height * 100) / 100;
  } else if (hit.type === 'TURN') {
    const value = angle(norm);
    if (value === null) fail('PARAM', '转向要说明角度，例如「右转90度」');
    if (!(Math.abs(value) <= 180)) fail('RANGE', '转向角度需在 ±180 度以内');
    task.params.angle_deg = value;
  } else if (hit.type === 'BACK') {
    const distance = meters(norm);
    if (distance === null) fail('PARAM', '后退要说明距离（带单位），例如「后退两米」');
    if (!(distance >= 0.2 && distance <= 5)) fail('RANGE', '后退距离需在 0.2–5 米之间');
    task.params.distance_m = Math.round(distance * 100) / 100;
  } else if (hit.type === 'LAND') {
    const id = marker(norm);
    if (id === null) fail('PARAM', '降落要说明标记编号，例如「降落到七号码」');
    if (!(id >= 1 && id <= 99)) fail('RANGE', '标记编号需在 1–99 之间');
    task.params.marker_id = id;
    task.params.max_descent_mps = 0.3;
  } else if (hit.type === 'FOLLOW') {
    const distance = meters(norm);
    task.params.follow_distance_m = distance !== null && distance >= 0.8 && distance <= 3 ? distance : 1.5;
    task.params.follow_speed_mps = 0.5;
    task.params.height_m = 1.0;
    task.params.lost_timeout_s = 3.0;
  }

  return { task, wire: describe(task), matched: label(hit.type), keyword: hit.word };
}

const NAMES = { TAKEOFF: '起飞', TURN: '转向', BACK: '后退', LAND: '降落', FOLLOW: '跟随' };

function label(type) {
  return NAMES[type] || type;
}

function describe(task) {
  const p = task.params;
  if (task.task_type === 'TAKEOFF') return `TAKEOFF ${p.height_m} 米`;
  if (task.task_type === 'TURN') return `TURN ${p.angle_deg}°`;
  if (task.task_type === 'BACK') return `BACK ${p.distance_m} 米`;
  if (task.task_type === 'LAND') return `LAND #${p.marker_id}`;
  if (task.task_type === 'FOLLOW') return `FOLLOW ${p.follow_distance_m} 米`;
  return task.task_type;
}

function encode(text) {
  return understand(text).wire;
}

module.exports = { encode, understand, describe };
