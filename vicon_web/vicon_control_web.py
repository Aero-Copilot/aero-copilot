"""
统一前端：Vicon 实时监控 + 自动飞行 + 手动指令
================================================
启动: python310\python.exe vicon_control_web.py
访问: http://localhost:8765/

合并自: vicon_web.py (Vicon 监控) + vicon_autopilot.py (控制) + 机载 TCP
"""
import sys, os, time, math, json, socket, threading, argparse, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from collections import deque

# ── SDK ──
SDK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "python310")
os.environ["PATH"] = SDK_DIR + os.pathsep + os.environ.get("PATH", "")
sys.path.insert(0, SDK_DIR)
try: os.add_dll_directory(SDK_DIR)
except: pass
from vicon_dssdk import ViconDataStream

# ═══════════════════════════════════════════════════════════
# 配置
# ═══════════════════════════════════════════════════════════
VICON_HOST, VICON_PORT = os.environ.get("VICON_HOST", "192.168.10.1"), int(os.environ.get("VICON_PORT", "801"))
ONBOARD_HOST, ONBOARD_PORT = os.environ.get("ONBOARD_HOST", "10.42.0.1"), int(os.environ.get("ONBOARD_PORT", "9527"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8765"))
DRONE_NAME = "AeroCopilot"
TARGET_NAME = "0001"
HISTORY_LEN = 300

# 自动飞行参数（连续闭环跟随，无论多远都能追）
YAW_TURN_THRESHOLD = 5.0      # ≤ 5° 视为对准
XY_STOP_THRESHOLD = 0.05      # ≤ 5cm 视为"已到"（仅用于悬停判定）
ALT_THRESHOLD = 0.05          # ≤ 5cm 高度误差
TURN_RATE_MAX = 90.0          # °/s 最大转向角速度
FLIGHT_SPEED_MAX = 2.0        # m/s 最大前飞速度
YAW_KP = 2.0                  # 偏航 P 增益 (°/s 每 °yaw_err)
DIST_KP = 1.5                 # 距离 P 增益 (m/s 每 m 距离)
Z_KP = 2.0                    # 高度 P 增益 (m/s 每 m 高度差)
COMMAND_RATE_LIMIT = 0.06      # 指令发送节流：每 60ms 发一条

PROTOCOL_VERSION = "1.0"
STATE_CN = {0: "待发", 1: "已接单", 2: "执行中", 3: "完成", 4: "失败", 5: "超时", 6: "已取消"}


# ═══════════════════════════════════════════════════════════
# 全局状态
# ═══════════════════════════════════════════════════════════
_state_lock = threading.Lock()
_state = {
    "vicon": {"connected": False, "hz": 0, "subjects": [],
              "drone": None, "target": None, "history": deque(maxlen=HISTORY_LEN)},
    "link":  {"online": False, "target": f"{ONBOARD_HOST}:{ONBOARD_PORT}",
              "telemetry": None, "last_error": ""},
    "auto":  {"enabled": False, "target_z": 1.5, "cycle_ms": 1,
              "last_action": None, "last_decision": None, "cycle_count": 0,
              "drone_dist": 0.0, "yaw_err": 0.0},
    "log":   deque(maxlen=200),     # {"ts","level","msg"}
    "tasks": deque(maxlen=100),     # 已发送的指令历史
}


def log(level, msg):
    _state["log"].append({
        "ts": int(time.time()*1000), "level": level, "msg": msg})


def normalize_yaw(d):
    d = d % 360
    return d - 360 if d > 180 else d


# ═══════════════════════════════════════════════════════════
# 1. Vicon 拉帧线程
# ═══════════════════════════════════════════════════════════
def vicon_pull_thread():
    c = ViconDataStream.Client()
    c.SetConnectionTimeout(5000)
    try: c.Connect(f"{VICON_HOST}:{VICON_PORT}")
    except Exception as e:
        log("ERR", f"Vicon Connect 异常: {e}"); return
    t0 = time.monotonic()
    while not c.IsConnected() and time.monotonic() - t0 < 10:
        time.sleep(0.2)
    if not c.IsConnected():
        log("ERR", "Vicon 连不上"); return
    c.EnableSegmentData()
    log("OK", f"Vicon 连上 {VICON_HOST}:{VICON_PORT}")

    t0 = time.monotonic(); got = False
    while not got and time.monotonic() - t0 < 5:
        got = c.GetFrame(); time.sleep(0.02)

    hz = 0
    try: hz = c.GetFrameRate()
    except: pass
    subs = []
    try: subs = list(c.GetSubjectNames())
    except: pass
    log("INFO", f"Vicon {hz} Hz  subjects={subs}")

    with _state_lock:
        _state["vicon"]["connected"] = True
        _state["vicon"]["hz"] = hz
        _state["vicon"]["subjects"] = subs

    def get_subject(c, name):
        if name not in c.GetSubjectNames(): return None
        try:
            root = c.GetSubjectRootSegmentName(name)
            tv, to = c.GetSegmentGlobalTranslation(name, root)
            rv, ro = c.GetSegmentGlobalRotationQuaternion(name, root)
        except Exception: return None
        tx, ty, tz = tv; rw, rx, ry, rz = rv
        yaw = math.degrees(math.atan2(2*(rw*rz+rx*ry), 1 - 2*(ry*ry+rz*rz)))
        return {
            "name": name, "x_m": round(tx/1000, 4), "y_m": round(ty/1000, 4), "z_m": round(tz/1000, 4),
            "yaw_deg": round(yaw, 2),
            "quat_wxyz": [round(rw,6), round(rx,6), round(ry,6), round(rz,6)],
            "occluded": bool(to),
            "ts_ms": int(time.time()*1000),
            "frame": c.GetFrameNumber(),
        }

    while True:
        if not c.GetFrame(): continue
        drone = get_subject(c, DRONE_NAME)
        target = get_subject(c, TARGET_NAME)
        with _state_lock:
            if drone:
                _state["vicon"]["drone"] = drone
                _state["vicon"]["history"].append({
                    "x": drone["x_m"], "y": drone["y_m"], "z": drone["z_m"],
                    "ts": drone["ts_ms"]})
            if target:
                _state["vicon"]["target"] = target


# ═══════════════════════════════════════════════════════════
# 2. 机载 TCP 客户端（含可识别 keepalive 心跳）
# ═══════════════════════════════════════════════════════════
GROUND_STATION_ID = os.environ.get("GS_ID", "PC_VICON_CTRL_01")   # 地面站唯一标识
HEARTBEAT_INTERVAL = 1.0    # 心跳间隔 (秒)
HEARTBEAT_TIMEOUT = 3.0     # 超时判定阈值 (秒)

class OnboardLink:
    def __init__(self):
        self.sock = None; self.seq = 0; self.task_id = 1000
        self.online = False; self._buf = b""; self._lock = threading.Lock()
        # Keepalive 状态
        self._hb_seq = 0
        self._last_hb_sent = 0     # 发送时刻 (monotonic)
        self._last_hb_ack = 0      # 收到 ack 时刻 (monotonic)
        self._hb_token = None      # 每次心跳唯一 token
        self._rtt_ms = -1          # 往返延迟
        self._consecutive_misses = 0

    def start(self):
        threading.Thread(target=self._reconn_loop, daemon=True).start()
        threading.Thread(target=self._recv_loop, daemon=True).start()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()

    def _reconn_loop(self):
        while True:
            if self.sock and self.online:
                with _state_lock:
                    _state["link"]["online"] = True
                time.sleep(3); continue
            try:
                s = socket.socket(); s.settimeout(3.0)
                s.connect((ONBOARD_HOST, ONBOARD_PORT))
                s.setblocking(False); s.settimeout(None)
                self.sock = s; self.online = True
                self._last_hb_sent = self._last_hb_ack = time.monotonic()
                log("OK", f"机载连上 {ONBOARD_HOST}:{ONBOARD_PORT}")
                with _state_lock:
                    _state["link"]["online"] = True; _state["link"]["last_error"] = ""
                    _state["link"]["ground_station_id"] = GROUND_STATION_ID
                threading.Thread(target=self._heartbeat_loop, daemon=True).start()
            except Exception as e:
                self.online = False
                err = str(e)[:80]
                with _state_lock:
                    _state["link"]["online"] = False
                    if _state["link"]["last_error"] != err:
                        _state["link"]["last_error"] = err
                time.sleep(5)

    def _recv_loop(self):
        while True:
            if not self.sock: time.sleep(0.2); continue
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    self.online = False; time.sleep(0.5); continue
                self._buf += chunk
                while b"\n" in self._buf:
                    line, self._buf = self._buf.split(b"\n", 1)
                    try: msg = json.loads(line.decode())
                    except: continue
                    self._on_msg(msg)
            except BlockingIOError:
                time.sleep(0.05)
            except Exception as e:
                self.online = False; time.sleep(0.5)

    def _on_msg(self, msg):
        t = msg.get("msg_type", "")
        p = msg.get("payload", {})

        if t == "heartbeat_ack":
            # ── ✅ Keepalive 应答：无人机收到心跳后回这个 ──
            received_token = p.get("token")
            gs_id = p.get("ground_station_id")
            rtt = (time.monotonic() - self._last_hb_sent) * 1000
            self._rtt_ms = round(rtt, 1)
            self._last_hb_ack = time.monotonic()
            self._consecutive_misses = 0
            # 识别校验：token 必须等于刚才发出去的
            token_ok = (received_token == self._hb_token) if self._hb_token else True
            gs_ok = (gs_id == GROUND_STATION_ID) if gs_id else True
            with _state_lock:
                _state["link"]["heartbeat_ok"] = True
                _state["link"]["last_hb_ack_ms"] = int(time.time()*1000)
                _state["link"]["rtt_ms"] = self._rtt_ms
                _state["link"]["token_ok"] = token_ok
                _state["link"]["gs_id_match"] = gs_ok
            if not token_ok or not gs_ok:
                log("WARN", f"心跳识别异常: token_ok={token_ok} gs_ok={gs_ok}")

        elif t == "status":
            pose = p.get("pose", {})
            with _state_lock:
                _state["link"]["telemetry"] = {
                    "state": p.get("state"), "phase": p.get("phase"),
                    "battery": p.get("battery"),
                    "x": pose.get("x"), "y": pose.get("y"),
                    "z": pose.get("z"), "yaw_error": pose.get("yaw_error"),
                    "distance": pose.get("distance"),
                }

        elif t == "ack":
            log("INFO", f"机载 ack #{msg.get('task_id')}: accepted={p.get('accepted')} code={p.get('code')}")

    def _heartbeat_loop(self):
        """发送可识别 keepalive 心跳（每秒）"""
        while self.online:
            self._hb_seq += 1
            self._hb_token = f"{GROUND_STATION_ID}:{int(time.time()*1000)}:{self._hb_seq}"
            payload = {
                "state": "IDLE",
                "protocol_version": PROTOCOL_VERSION,
                "ground_station_id": GROUND_STATION_ID,
                "heartbeat_seq": self._hb_seq,
                "token": self._hb_token,
                "vicon_subjects": ["AeroCopilot", TARGET_NAME],
            }
            ok = self._send("heartbeat", self._hb_seq, payload)
            self._last_hb_sent = time.monotonic()
            with _state_lock:
                _state["link"]["heartbeat_sent"] = True
                _state["link"]["last_hb_sent_ms"] = int(time.time()*1000)
                _state["link"]["hb_seq"] = self._hb_seq
                _state["link"]["hb_token"] = self._hb_token
            if not ok:
                self._consecutive_misses += 1
            time.sleep(HEARTBEAT_INTERVAL)

    def _watchdog_loop(self):
        """超时检测：超过 HEARTBEAT_TIMEOUT 没收到 ack → 判死，触发重连"""
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            if self.online and self._last_hb_sent > 0:
                since_ack = now - self._last_hb_ack if self._last_hb_ack > 0 else 99
                since_sent = now - self._last_hb_sent
                if since_sent > HEARTBEAT_TIMEOUT and since_ack > HEARTBEAT_TIMEOUT:
                    self._consecutive_misses += 1
                    log("WARN", f"心跳超时 ({since_sent:.1f}s) → 触发重连")
                    self.online = False
                    self._consecutive_misses = 0

    def _send(self, msg_type, task_id, payload):
        if not self.sock or not self.online: return False
        with self._lock:
            self.seq += 1
        line = json.dumps({
            "protocol_version": PROTOCOL_VERSION,
            "msg_type": msg_type, "task_id": task_id, "seq": self.seq,
            "ts": int(time.time()*1000), "payload": payload,
        }) + "\n"
        try:
            self.sock.sendall(line.encode("utf-8")); return True
        except Exception:
            self.online = False; return False

    def send_task(self, task_type, params, source_text=""):
        self.task_id += 1
        payload = {"task_type": task_type, "params": params, "confirmed": True}
        if source_text: payload["source_text"] = source_text
        ok = self._send("task", self.task_id, payload)
        entry = {
            "ts_ms": int(time.time()*1000), "task_id": self.task_id,
            "task_type": task_type, "params": params, "ok": ok,
            "online": self.online,
        }
        with _state_lock:
            _state["tasks"].append(entry)
        log("OK" if ok else "WARN", f"发 {task_type} {params} → {'OK' if ok else 'OFFLINE'}")
        return entry


# ═══════════════════════════════════════════════════════════
# 3. 自动飞行线程
# ═══════════════════════════════════════════════════════════
def autopilot_thread(link):
    """
    连续闭环跟随模式 —— 无论狗在 1m 还是 100m 外都能追
    控制周期 = cycle_ms (默认 10ms)，但指令发送节流到 ~7Hz (COMMAND_RATE_LIMIT)
    机载飞控需要能接受"相对速度指令"（TURN angle + FORWARD distance）
    """
    last_send_t = 0.0
    last_sent_cmd = None
    while True:
        with _state_lock:
            enabled = _state["auto"]["enabled"]
            cycle_ms = _state["auto"]["cycle_ms"]
            target_z = _state["auto"]["target_z"]
        if not enabled:
            time.sleep(0.2); continue

        cycle_s = cycle_ms / 1000.0
        t0 = time.monotonic()

        with _state_lock:
            drone = _state["vicon"]["drone"]
            target = _state["vicon"]["target"]
        if drone is None or target is None:
            time.sleep(0.05); continue

        # ── 1. 目标向量 ──
        dx = target["x_m"] - drone["x_m"]
        dy = target["y_m"] - drone["y_m"]
        dz = target_z - drone["z_m"]        # 无人机相对目标高度的期望差 = target_z - 当前 z
        dist_xy = math.hypot(dx, dy)
        desired_yaw = math.degrees(math.atan2(dy, dx))
        yaw_err = normalize_yaw(desired_yaw - drone["yaw_deg"])

        # ── 2. P 控制：计算期望角速度 + 期望前飞速度 ──
        yaw_rate = YAW_KP * yaw_err                               # °/s
        yaw_rate = max(-TURN_RATE_MAX, min(TURN_RATE_MAX, yaw_rate))

        forward_speed = DIST_KP * dist_xy                         # m/s
        forward_speed = min(FLIGHT_SPEED_MAX, forward_speed)
        # 边转边飞 —— 不再因为偏航大就停飞（让无人机对准目标的同时也往前逼近）

        # 高度控制（简单升降）
        z_speed = Z_KP * dz
        z_speed = max(-1.5, min(1.5, z_speed))

        # ── 3. 节流 + 发送 ──
        now = time.monotonic()
        if now - last_send_t >= COMMAND_RATE_LIMIT:
            last_send_t = now

            cmds_this_tick = []

            # 3a. 转向指令（始终发，哪怕很小）
            if abs(yaw_rate) > 0.5:
                ang = round(yaw_rate * COMMAND_RATE_LIMIT, 1)
                ang = max(-30.0, min(30.0, ang))
                cmds_this_tick.append(("TURN", {"angle_deg": ang},
                    f"yaw_err {yaw_err:+.1f}° → TURN {ang:+.1f}°"))

            # 3b. 前飞指令（边转边飞：偏航 ≤ 45° 就飞，不管多远都追）
            if dist_xy > XY_STOP_THRESHOLD and forward_speed > 0.05:
                fwd_dist = round(forward_speed * COMMAND_RATE_LIMIT, 3)
                fwd_dist = min(fwd_dist, 0.5)
                cmds_this_tick.append(("FORWARD", {"distance_m": fwd_dist},
                    f"dist_xy {dist_xy:.2f}m yaw_err {yaw_err:+.1f}° → FORWARD {fwd_dist:.3f}m @ {forward_speed:.2f}m/s"))

            # 3c. 高度指令（升降）
            if abs(dz) > ALT_THRESHOLD and abs(z_speed) > 0.05:
                if dz > 0:
                    h = round(drone["z_m"] + z_speed * COMMAND_RATE_LIMIT, 2)
                    cmds_this_tick.append(("ASCEND", {"height_m": max(0.3, h)},
                        f"dz {dz:+.2f}m → ASCEND"))
                else:
                    h = round(drone["z_m"] + z_speed * COMMAND_RATE_LIMIT, 2)
                    cmds_this_tick.append(("DESCEND", {"height_m": max(0.2, h)},
                        f"dz {dz:+.2f}m → DESCEND"))

            # 3d. 全部到了 → STOP 悬停
            if not cmds_this_tick:
                cmds_this_tick.append(("STOP", {},
                    f"已跟随  dist_xy={dist_xy:.3f}m  dz={dz:+.3f}m"))

            # 发送全部指令（TURN + FORWARD + ASCEND/DESCEND 可以同时发）
            for cmd, params, reason in cmds_this_tick:
                link.send_task(cmd, params, source_text=f"auto:{reason}")

            with _state_lock:
                _state["auto"]["last_action"] = cmds_this_tick[0][0]
                _state["auto"]["last_action_t"] = now
                _state["auto"]["cycle_count"] += 1
                _state["auto"]["drone_dist"] = round(dist_xy, 3)
                _state["auto"]["yaw_err"] = round(yaw_err, 2)
                _state["auto"]["last_decision"] = reason
                # 额外诊断
                _state["auto"]["yaw_rate"] = round(yaw_rate, 1)
                _state["auto"]["forward_speed"] = round(forward_speed, 2)
                _state["auto"]["z_speed"] = round(z_speed, 2)
                _state["auto"]["dz"] = round(dz, 3)

        remain = cycle_s - (time.monotonic() - t0)
        if remain > 0: time.sleep(remain)


# ═══════════════════════════════════════════════════════════
# 4. 内嵌前端 HTML
# ═══════════════════════════════════════════════════════════
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Vicon AeroCopilot · 控制中心</title>
<style>
:root{--bg:#0f172a;--card:#1e293b;--border:#334155;--text:#e2e8f0;--dim:#94a3b8;--accent:#38bdf8;--good:#22c55e;--warn:#f59e0b;--bad:#ef4444}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Segoe UI',-apple-system,sans-serif;background:var(--bg);color:var(--text);padding:14px;min-height:100vh}
.topbar{display:flex;align-items:center;gap:14px;margin-bottom:14px;flex-wrap:wrap}
.topbar h1{font-size:20px;font-weight:600;display:flex;align-items:center;gap:8px}
.dot{width:10px;height:10px;border-radius:50%;background:var(--bad);box-shadow:0 0 8px currentColor}
.dot.good{background:var(--good)} .dot.warn{background:var(--warn)}
.topbar .sep{width:1px;height:20px;background:var(--border)}
.chip{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:3px 10px;font-size:12px;color:var(--dim)}
.chip b{color:var(--text)}
.grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px}
@media(max-width:1200px){.grid{grid-template-columns:1fr 1fr}}
@media(max-width:800px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.8px;color:var(--dim);margin-bottom:8px;font-weight:600}
canvas{width:100%;height:320px;background:#020617;border:1px solid var(--border);border-radius:8px;display:block}
.kpi-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:6px}
.kpi{background:#0f172a;border:1px solid var(--border);border-radius:6px;padding:8px 10px}
.kpi .v{font-size:18px;font-weight:700;color:var(--accent);font-family:'Consolas',monospace}
.kpi .l{font-size:10px;color:var(--dim);margin-top:2px;text-transform:uppercase;letter-spacing:.5px}
table{width:100%;border-collapse:collapse;font-family:'Consolas',monospace;font-size:12px}
td{padding:5px 8px;border-bottom:1px solid #334155}
td:first-child{color:var(--dim);text-transform:uppercase;letter-spacing:.5px;font-size:10px;width:35%}
button{background:#0f172a;border:1px solid var(--border);color:var(--text);padding:8px 12px;border-radius:6px;cursor:pointer;font-size:13px;font-family:inherit;transition:.15s}
button:hover{border-color:var(--accent);color:var(--accent)}
button.primary{background:var(--accent);color:#0f172a;border-color:var(--accent);font-weight:600}
button.primary:hover{background:#7dd3fc}
button.danger{border-color:var(--bad);color:var(--bad)}
button.danger:hover{background:rgba(239,68,68,.1)}
button.on{background:var(--good);color:#0f172a;border-color:var(--good);font-weight:600}
button.small{padding:4px 10px;font-size:12px}
input[type=number],input[type=text]{background:#0f172a;border:1px solid var(--border);color:var(--text);padding:6px 8px;border-radius:5px;font-family:'Consolas',monospace;font-size:12px;width:80px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0}
.row label{font-size:12px;color:var(--dim);min-width:70px}
.row .spacer{flex:1}
.section{border-top:1px solid var(--border);margin-top:10px;padding-top:10px}
.section h3{font-size:12px;color:var(--dim);margin-bottom:8px}
.log-area{background:#020617;border:1px solid var(--border);border-radius:6px;padding:8px;font-family:'Consolas',monospace;font-size:11px;color:#94a3b8;height:120px;overflow-y:auto;line-height:1.5}
.log-area .ok{color:var(--good)} .log-area .warn{color:var(--warn)} .log-area .err{color:var(--bad)} .log-area .info{color:var(--accent)}
.btngroup{display:flex;flex-wrap:wrap;gap:6px}
</style>
</head>
<body>

<div class="topbar">
  <h1><span class="dot" id="viconDot"></span>Vicon 控制中心</h1>
  <span class="sep"></span>
  <span class="chip">Vicon <b id="viconHz">—</b> Hz</span>
  <span class="chip">Link <b id="linkState">—</b></span>
  <span class="chip">Target <b id="targetName">0001</b></span>
  <span class="chip" id="distChip">dist_xy <b>—</b> m</span>
  <span class="chip" id="yawChip">yaw_err <b>—</b>°</span>
</div>

<div class="grid">
  <!-- 左: 3D 视图 + 自动飞行 -->
  <div>
    <div class="card">
      <h2>🎯 3D 世界视图 (俯视 XY + 侧视 XZ)</h2>
      <canvas id="cv"></canvas>
    </div>
    <div class="card" style="margin-top:12px">
      <h2>🤖 自动飞行 → 飞到狗正上方</h2>
      <div class="row">
        <label>目标高度 Z:</label>
        <input type="number" id="autoZ" value="1.5" step="0.1" min="0.3" max="3"/>
        <label style="margin-left:12px">周期:</label>
        <input type="number" id="autoCycle" value="100" step="10" min="10" max="1000"/> ms
        <div class="spacer"></div>
        <button id="autoToggle" class="primary">▶ 启动自动飞行</button>
      </div>
      <div class="row" id="autoStatus" style="display:none">
        <div class="chip">状态 <b id="autoState">RUNNING</b></div>
        <div class="chip">cycle <b id="autoCycleCount">0</b></div>
        <div class="chip">dist_xy <b id="autoDist">—</b> m</div>
        <div class="chip">yaw_err <b id="autoYaw">—</b>°</div>
        <div class="chip" style="flex:1">决策 → <b id="autoDecision">—</b></div>
      </div>
    </div>
  </div>

  <!-- 中: 手动指令面板 -->
  <div>
    <div class="card">
      <h2>🎮 手动指令 (机载 TCP)</h2>
      <div class="section">
        <h3>基础动作</h3>
        <div class="btngroup">
          <button data-cmd="TAKEOFF" data-params='{"height_m":1.2}'>🚀 起飞 1.2m</button>
          <button data-cmd="TAKEOFF" data-params='{"height_m":2.0}'>🚀 起飞 2.0m</button>
          <button data-cmd="LAND" data-params='{"marker_id":1}'>🛬 降落到 #1</button>
          <button data-cmd="LAND" data-params='{"marker_id":7}'>🛬 降落到 #7</button>
        </div>
      </div>
      <div class="section">
        <h3>方向移动 (Forward)</h3>
        <div class="btngroup">
          <button data-cmd="FORWARD" data-params='{"distance_m":0.5}'>↑ 前飞 0.5m</button>
          <button data-cmd="FORWARD" data-params='{"distance_m":1.0}'>↑ 前飞 1.0m</button>
          <button data-cmd="FORWARD" data-params='{"distance_m":2.0}'>↑ 前飞 2.0m</button>
        </div>
      </div>
      <div class="section">
        <h3>转向 (Turn)</h3>
        <div class="btngroup">
          <button data-cmd="TURN" data-params='{"angle_deg":-90}'>⬅ 左转 90°</button>
          <button data-cmd="TURN" data-params='{"angle_deg":-30}'>⬅ 左转 30°</button>
          <button data-cmd="TURN" data-params='{"angle_deg":30}'>➡ 右转 30°</button>
          <button data-cmd="TURN" data-params='{"angle_deg":90}'>➡ 右转 90°</button>
          <button data-cmd="TURN" data-params='{"angle_deg":180}'>↩ 调头 180°</button>
        </div>
      </div>
      <div class="section">
        <h3>其他</h3>
        <div class="btngroup">
          <button data-cmd="FOLLOW" data-params='{"follow_distance_m":1.5,"height_m":1.2}'>🐕 跟随 1.5m</button>
          <button data-cmd="STOP" data-params='{}'>⏸ 停止 / 悬停</button>
          <button class="danger" data-cmd="AUTOLAND" data-params='{}'>⚠ 自动降落</button>
          <button class="danger" data-cmd="RETURN" data-params='{}'>🏠 返航</button>
        </div>
      </div>
    </div>

    <div class="card" style="margin-top:12px">
      <h2>📋 指令历史</h2>
      <div class="log-area" id="taskLog">—</div>
    </div>
  </div>

  <!-- 右: 实时数据面板 -->
  <div>
    <div class="card">
      <h2>🛩 AeroCopilot (无人机)</h2>
      <div class="kpi-grid">
        <div class="kpi"><div class="v" id="droneX">—</div><div class="l">X (m)</div></div>
        <div class="kpi"><div class="v" id="droneY">—</div><div class="l">Y (m)</div></div>
        <div class="kpi"><div class="v" id="droneZ">—</div><div class="l">Z (m)</div></div>
        <div class="kpi"><div class="v" id="droneYaw">—</div><div class="l">Yaw (°)</div></div>
      </div>
    </div>
    <div class="card" style="margin-top:12px">
      <h2>🐕 0001 (机器狗)</h2>
      <div class="kpi-grid">
        <div class="kpi"><div class="v" id="targetX">—</div><div class="l">X (m)</div></div>
        <div class="kpi"><div class="v" id="targetY">—</div><div class="v" style="font-size:12px;font-weight:500;color:var(--dim)">target y (m)</div></div>
        <div class="kpi"><div class="v" id="targetZ">—</div><div class="l">Z (m)</div></div>
        <div class="kpi"><div class="v" id="targetYaw">—</div><div class="l">Yaw (°)</div></div>
      </div>
    </div>
    <div class="card" style="margin-top:12px">
      <h2>📐 完整 6DoF</h2>
      <table>
        <tr><td>Frame</td><td id="tFrame">—</td></tr>
        <tr><td>Timestamp</td><td id="tTs">—</td></tr>
        <tr><td>Drone Pos</td><td id="tDrone">—</td></tr>
        <tr><td>Drone Quat</td><td id="tQuat">—</td></tr>
        <tr><td>Target Pos</td><td id="tTarget">—</td></tr>
        <tr><td>Dist XY</td><td id="tDist">—</td></tr>
        <tr><td>Yaw Err</td><td id="tYawErr">—</td></tr>
        <tr><td>Target Z diff</td><td id="tDz">—</td></tr>
        <tr><td>Occluded</td><td id="tOcc">—</td></tr>
      </table>
    </div>
  </div>
</div>

<script>
const cv = document.getElementById('cv');
const ctx = cv.getContext('2d');
function resize(){const r=cv.getBoundingClientRect();cv.width=r.width*devicePixelRatio;cv.height=r.height*devicePixelRatio;ctx.setTransform(devicePixelRatio,0,0,devicePixelRatio,0,0)}
resize(); window.addEventListener('resize',resize);

const WS=540, HS=320;
function proj(x,y,z,view){
  const cx=WS/2, hz=HS/4, cz=HS*3/4, scale=100;
  if(view==='xy') return {x:cx+x*scale, y:hz-y*scale};
  return {x:cx+x*scale, y:cz-z*scale};
}
function drawView(drone, target, hist, view, title, y0, h){
  ctx.save();
  ctx.fillStyle='#020617'; ctx.fillRect(0,y0,WS,h);
  ctx.strokeStyle='#1e293b'; ctx.lineWidth=1;
  for(let i=-6;i<=6;i++){const c=WS/2+i*50;ctx.beginPath();ctx.moveTo(c,y0);ctx.lineTo(c,y0+h);ctx.stroke()}
  for(let i=-6;i<=6;i++){const c=y0+h/2+i*50;ctx.beginPath();ctx.moveTo(0,c);ctx.lineTo(WS,c);ctx.stroke()}
  ctx.strokeStyle='#64748b'; ctx.lineWidth=1;
  ctx.beginPath();ctx.moveTo(WS/2-8,y0+h/2);ctx.lineTo(WS/2+8,y0+h/2);ctx.stroke();
  ctx.beginPath();ctx.moveTo(WS/2,y0+h/2-8);ctx.lineTo(WS/2,y0+h/2+8);ctx.stroke();
  if(hist.length>1){
    ctx.beginPath();
    for(let i=0;i<hist.length;i++){
      const p=proj(hist[i].x,hist[i].y,hist[i].z,view);
      const py=y0+(p.y-(view==='xy'?HS/4:HS*3/4))*(h/2)/(HS/4)+h/2;
      if(i===0) ctx.moveTo(p.x,py); else ctx.lineTo(p.x,py);
    }
    ctx.strokeStyle='rgba(56,189,248,.45)'; ctx.lineWidth=2; ctx.stroke();
  }
  if(target){
    const p=proj(target.x,target.y,target.z,view);
    const py=y0+(p.y-(view==='xy'?HS/4:HS*3/4))*(h/2)/(HS/4)+h/2;
    ctx.beginPath();ctx.fillStyle='#f59e0b';ctx.arc(p.x,py,9,0,Math.PI*2);ctx.fill();
    ctx.fillStyle='#f59e0b';ctx.font='bold 11px Consolas';ctx.fillText('🐕',p.x+11,py+4);
  }
  if(drone){
    const p=proj(drone.x,drone.y,drone.z,view);
    const py=y0+(p.y-(view==='xy'?HS/4:HS*3/4))*(h/2)/(HS/4)+h/2;
    ctx.beginPath();ctx.fillStyle='#22c55e';ctx.arc(p.x,py,7,0,Math.PI*2);ctx.fill();
    const a=-drone.yaw*Math.PI/180;
    ctx.strokeStyle='#fbbf24';ctx.lineWidth=2;
    ctx.beginPath();ctx.moveTo(p.x,py);ctx.lineTo(p.x+Math.cos(a)*22,py+Math.sin(a)*22);ctx.stroke();
    ctx.fillStyle='#22c55e';ctx.font='bold 11px Consolas';ctx.fillText('🛩',p.x-18,py-10);
  }
  ctx.fillStyle='#94a3b8';ctx.font='11px Consolas';ctx.fillText(title,8,y0+14);
  ctx.restore();
}
function draw(){
  ctx.clearRect(0,0,WS,HS);
  drawView(window._drone,window._target,window._hist,'xy','俯视图 XY (Y-up)',0,HS/2);
  drawView(window._drone,window._target,window._hist,'xz','侧视图 XZ (Z-up)',HS/2,HS/2);
}
function fmt(v,d=3){return v===null||v===undefined?'—':Number(v).toFixed(d)}
function deg(v){return v===null?'—':(Number(v).toFixed(1)+'°')}

async function loop(){
  try{
    const r=await fetch('/api/state',{cache:'no-store'});
    const s=await r.json();
    const v=s.vicon||{}, d=v.drone||null, t=v.target||null, l=s.link||{}, a=s.auto||{};
    const hist=(v.history||[]).map(p=>({x:p.x,y:p.y,z:p.z}));
    window._drone={x:d&&d.x_m,y:d&&d.y_m,z:d&&d.z_m,yaw:d&&d.yaw_deg};
    window._target={x:t&&t.x_m,y:t&&t.y_m,z:t&&t.z_m,yaw:t&&t.yaw_deg};
    window._hist=hist;

    // Topbar
    const vdot=document.getElementById('viconDot');
    vdot.className='dot '+(v.connected?'good':'');
    document.getElementById('viconHz').textContent=v.hz||'—';
    document.getElementById('linkState').innerHTML=l.online?'<span style="color:var(--good)">● 在线</span>':'<span style="color:var(--bad)">● 离线</span>';
    if(d&&t){
      const dx=t.x_m-d.x_m, dy=t.y_m-d.y_m;
      const dist=Math.hypot(dx,dy).toFixed(3);
      const yaw=Math.atan2(dy,dx)*180/Math.PI;
      const ye=((yaw-d.yaw_deg+540)%360)-180;
      document.getElementById('distChip').innerHTML='dist_xy <b>'+dist+'</b> m';
      document.getElementById('yawChip').innerHTML='yaw_err <b>'+ye.toFixed(1)+'</b>°';
    }

    // Drone KPI
    if(d){
      document.getElementById('droneX').textContent=fmt(d.x_m);
      document.getElementById('droneY').textContent=fmt(d.y_m);
      document.getElementById('droneZ').textContent=fmt(d.z_m);
      document.getElementById('droneYaw').textContent=deg(d.yaw_deg);
    }
    if(t){
      document.getElementById('targetX').textContent=fmt(t.x_m);
      document.getElementById('targetY').textContent=fmt(t.y_m);
      document.getElementById('targetZ').textContent=fmt(t.z_m);
      document.getElementById('targetYaw').textContent=deg(t.yaw_deg);
    }

    // 6DoF Table
    if(d&&t){
      document.getElementById('tFrame').textContent=d.frame;
      document.getElementById('tTs').textContent=new Date(d.ts_ms).toISOString().slice(11,23);
      document.getElementById('tDrone').textContent='('+fmt(d.x_m)+','+fmt(d.y_m)+','+fmt(d.z_m)+') m';
      document.getElementById('tQuat').textContent=d.quat_wxyz.map(v=>Number(v).toFixed(5)).join(', ');
      document.getElementById('tTarget').textContent='('+fmt(t.x_m)+','+fmt(t.y_m)+','+fmt(t.z_m)+') m';
      const dx=t.x_m-d.x_m, dy=t.y_m-d.y_m, dz=a.target_z-d.z_m;
      document.getElementById('tDist').textContent=fmt(Math.hypot(dx,dy))+' m';
      document.getElementById('tDz').textContent=fmt(dz)+' m';
      const yaw=Math.atan2(dy,dx)*180/Math.PI;
      const ye=((yaw-d.yaw_deg+540)%360)-180;
      document.getElementById('tYawErr').textContent=deg(ye);
      document.getElementById('tOcc').textContent=d.occluded?'⚠ YES':'✅ OK';
    }

    // Auto status
    if(a.enabled){
      document.getElementById('autoStatus').style.display='flex';
      document.getElementById('autoState').textContent='RUNNING';
      document.getElementById('autoCycleCount').textContent=a.cycle_count;
      document.getElementById('autoDist').textContent=a.drone_dist.toFixed(3);
      document.getElementById('autoYaw').textContent=a.yaw_err.toFixed(1);
      document.getElementById('autoDecision').textContent=a.last_decision||'—';
      document.getElementById('autoToggle').textContent='⏹ 停止自动飞行';
      document.getElementById('autoToggle').classList.add('on');
    }else{
      document.getElementById('autoStatus').style.display='none';
      document.getElementById('autoToggle').textContent='▶ 启动自动飞行';
      document.getElementById('autoToggle').classList.remove('on');
    }

    // Task log
    const ta=(s.tasks||[]).slice(-20).reverse();
    if(ta.length){
      document.getElementById('taskLog').innerHTML=ta.map(t=>{
        const ts=new Date(t.ts_ms).toISOString().slice(11,23);
        const cls=t.ok?'ok':'err';
        return `<div class="${cls}">[${ts}] #${t.task_id} ${t.task_type} ${JSON.stringify(t.params)} → ${t.ok?'OK':'OFFLINE'}</div>`;
      }).join('');
    }
  }catch(e){}
  draw();
  requestAnimationFrame(loop);
}
loop();

// Auto toggle
document.getElementById('autoToggle').onclick=async()=>{
  const r=await fetch('/api/auto/toggle',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({target_z:+document.getElementById('autoZ').value,cycle_ms:+document.getElementById('autoCycle').value})});
  console.log(await r.json());
};

// Manual cmd buttons
document.querySelectorAll('button[data-cmd]').forEach(btn=>{
  btn.onclick=async()=>{
    const cmd=btn.dataset.cmd; const params=JSON.parse(btn.dataset.params);
    const r=await fetch('/api/cmd',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({task_type:cmd,params})});
    console.log(await r.json());
  };
});
</script>
</body>
</html>""".replace("WS=540, HS=320;", f"WS={540}; HS={320};").replace("HISTORY_LEN", str(HISTORY_LEN))


# ═══════════════════════════════════════════════════════════
# 5. HTTP Handler
# ═══════════════════════════════════════════════════════════
# ── 前端：从磁盘读 vicon_web3d.html ──
_HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vicon_web3d.html")
try:
    _HTML_PAGE_CACHED = open(_HTML_FILE, "rb").read()
except FileNotFoundError:
    _HTML_PAGE_CACHED = b"<h1>Error: vicon_web3d.html not found</h1>"

# /static/ 目录 → E:\vicon_bridge\web_lib\
_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_lib")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass

    def _send(self, obj, code=200):
        body = json.dumps(obj, default=str, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = _HTML_PAGE_CACHED
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/static/"):
            # 静态资源 (Three.js)
            fname = self.path[8:]
            full = os.path.join(_STATIC_DIR, fname)
            try:
                body = open(full, "rb").read()
                mime = "text/javascript" if fname.endswith(".js") else "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError:
                self.send_response(404); self.end_headers()
        elif self.path == "/api/state":
            with _state_lock:
                v = dict(_state["vicon"])
                v["history"] = list(_state["vicon"]["history"])
                st = dict(_state)
                st["vicon"] = v
                st["tasks"] = list(_state["tasks"])
                st["log"] = list(_state["log"])[-50:]
                self._send(st)
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(size) if size > 0 else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
        except:
            self._send({"error": "invalid json"}, 400); return

        if self.path == "/api/cmd":
            task_type = body.get("task_type")
            params = body.get("params", {})
            if not task_type:
                self._send({"error": "task_type required"}, 400); return
            entry = LINK.send_task(task_type, params)
            self._send({"ok": entry["ok"], "task_id": entry["task_id"]})

        elif self.path == "/api/auto/toggle":
            with _state_lock:
                enabled = _state["auto"]["enabled"]
                if enabled:
                    _state["auto"]["enabled"] = False
                    log("INFO", "⏹ 自动飞行已停止")
                    self._send({"enabled": False})
                else:
                    _state["auto"]["enabled"] = True
                    _state["auto"]["target_z"] = body.get("target_z", 1.5)
                    _state["auto"]["cycle_ms"] = body.get("cycle_ms", 100)
                    log("INFO", f"▶ 自动飞行启动 z={_state['auto']['target_z']}m cycle={_state['auto']['cycle_ms']}ms")
                    self._send({"enabled": True, "target_z": _state["auto"]["target_z"],
                                "cycle_ms": _state["auto"]["cycle_ms"]})
        else:
            self._send({"error": "no such endpoint"}, 404)


# ═══════════════════════════════════════════════════════════
# 6. 主入口
# ═══════════════════════════════════════════════════════════
LINK = None

def main():
    global LINK
    LINK = OnboardLink()

    # 启动三个后台线程
    threading.Thread(target=vicon_pull_thread, daemon=True).start()
    LINK.start()
    threading.Thread(target=autopilot_thread, args=(LINK,), daemon=True).start()

    # 启动 HTTP
    httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    print(f"\n{'='*60}")
    print(f"🖥️  Vicon 控制中心")
    print(f"   Web   : http://localhost:{HTTP_PORT}/")
    print(f"   API   : /api/state  /api/cmd  /api/auto/toggle")
    print(f"   Vicon : {VICON_HOST}:{VICON_PORT}")
    print(f"   机载  : {ONBOARD_HOST}:{ONBOARD_PORT}")
    print(f"{'='*60}\n")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n⏹  停止")
        httpd.shutdown()


if __name__ == "__main__":
    main()
