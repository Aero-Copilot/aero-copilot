"""
虚拟平台：Mock Vicon + Mock 机载 RDK X5
========================================
启动: python310\python.exe mock_platform.py

功能:
  ① 本地 TCP :9527 模拟机载 RDK（NDJSON 协议，收 task 回 ack + 发 status 遥测）
  ② 提供 mock_vicon 模块（patch 真实 ViconDataStream）
  ③ 打印所有收发的 NDJSON 消息，方便调试

依赖: 纯标准库，不需要真实 Vicon / 真实板子
"""
import sys, os, time, json, socket, threading, math, random

SDK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "python310")
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
os.environ["PATH"] = SDK_DIR + os.pathsep + os.environ.get("PATH", "")
sys.path.insert(0, THIS_DIR)
sys.path.insert(0, SDK_DIR)


# ═══════════════════════════════════════════════════════════
# Part 1: Mock Vicon — 用标准库 socket 在本地 :801 起一个假的 Vicon 输出
#        但其实 vicon_control_web.py 里 ViconSource 是直接 import vicon_dssdk
#        所以我们走另一条路：patch sys.modules['vicon_dssdk']，替换成假的
# ═══════════════════════════════════════════════════════════
class _FakeViconDataStream:
    """模拟 Vicon SDK 的 Client 类"""

    # 外部注入的 RDK state（闭环关键！）
    external_drone_state_fn = None   # callable → state dict

    class Client:
        def __init__(self):
            self._connected = False
            self._frame = 0
            self._t0 = time.monotonic()
            self._enabled = True
            self._ac = {"x": -1.622, "y": 0.007, "z": 1.5, "yaw": 178.7}
            self._dog = {"x": 0.682, "y": 2.071, "z": 0.352, "yaw": 81.5}

        def SetConnectionTimeout(self, ms): pass
        def Connect(self, target):
            self._connected = True
            print(f"  🎭 [MOCK Vicon] Connect({target}) → OK")
        def IsConnected(self): return self._connected
        def Disconnect(self): self._connected = False
        def GetVersion(self): return (1, 13, 0)
        def EnableSegmentData(self): self._enabled = True
        def GetFrameRate(self): return 100.0

        def GetSubjectNames(self):
            return ["AeroCopilot", "0001"]

        def GetSubjectRootSegmentName(self, name): return name

        def GetFrameNumber(self): return self._frame

        def GetFrame(self):
            """推进一帧（100Hz）"""
            self._frame += 1
            t = time.monotonic() - self._t0

            # ── AeroCopilot: 直接读 RDK state (闭环) ──
            rdk_state = _FakeViconDataStream.external_drone_state_fn()
            if rdk_state is not None:
                self._ac["x"] = rdk_state["x"]
                self._ac["y"] = rdk_state["y"]
                self._ac["z"] = rdk_state["z"]
                self._ac["yaw"] = rdk_state["yaw"]
            else:
                # 没有外部注入 — 简单 PD 自动飞（兼容模式）
                dog = self._dog
                dx = dog["x"] - self._ac["x"]
                dy = dog["y"] - self._ac["y"]
                dist_xy = math.hypot(dx, dy)
                desired_yaw = math.degrees(math.atan2(dy, dx))
                ye = ((desired_yaw - self._ac["yaw"] + 540) % 360) - 180
                dt = 0.01
                if dist_xy > 0.15:
                    if abs(ye) > 5:
                        self._ac["yaw"] += 2.0 * ye * dt
                    else:
                        spd = min(dist_xy * 2.0, 1.5)
                        a = math.radians(self._ac["yaw"])
                        self._ac["x"] += math.cos(a) * spd * dt
                        self._ac["y"] += math.sin(a) * spd * dt
                z_target = 1.5
                dz = z_target - self._ac["z"]
                self._ac["z"] += max(-0.5, min(0.5, dz)) * dt

            # 狗绕圈 (半径 1.8m，角速度 0.5 rad/s)
            angle = t * 0.5
            self._dog["x"] = 1.8 * math.cos(angle)
            self._dog["y"] = 1.8 * math.sin(angle)
            self._dog["z"] = 0.35
            self._dog["yaw"] = math.degrees(angle) + 90

            time.sleep(0.008)
            return True

        def GetSegmentGlobalTranslation(self, subject, segment):
            if subject == "AeroCopilot":
                x, y, z = self._ac["x"]*1000, self._ac["y"]*1000, self._ac["z"]*1000
            elif subject == "0001":
                x, y, z = self._dog["x"]*1000, self._dog["y"]*1000, self._dog["z"]*1000
            else: x = y = z = 0
            return ((x, y, z), False)

        def GetSegmentGlobalRotationQuaternion(self, subject, segment):
            yaw = self._ac["yaw"] if subject == "AeroCopilot" else self._dog["yaw"]
            yr = math.radians(yaw)
            # 只有 yaw 旋转的四元数
            w = math.cos(yr/2); zq = math.sin(yr/2)
            return ((w, 0.0, 0.0, zq), False)

        def GetObjectQuality(self, name): return 0.98

    class DataStreamException(Exception): pass


def install_mock_vicon(rdk_instance=None):
    """替换 sys.modules['vicon_dssdk'] 为假的"""
    import types
    if rdk_instance is not None:
        # 让 FakeViconDataStream 直接读 RDK 的 state — 闭环！
        _FakeViconDataStream.external_drone_state_fn = lambda: rdk_instance.state
    fake = types.ModuleType("vicon_dssdk")
    fake.Client = _FakeViconDataStream.Client
    fake.DataStreamException = _FakeViconDataStream.DataStreamException
    fake.ViconDataStream = _FakeViconDataStream
    sys.modules["vicon_dssdk"] = fake
    print("  ✅ vicon_dssdk → Mock 版本 (100Hz) 闭环跟随已连接")


# ═══════════════════════════════════════════════════════════
# Part 2: Mock 机载 RDK X5 — TCP :9527 NDJSON
# ═══════════════════════════════════════════════════════════
class MockRDK:
    """模拟机载端：收 task → 回 ack → 定期发 status 遥测"""

    def __init__(self, host="127.0.0.1", port=9527):
        self.host, self.port = host, port
        self.sock = None
        self.running = False
        self.clients = []
        self._t0 = time.monotonic()

        # 飞行器模拟状态
        self.state = {
            "phase": "IDLE",
            "battery": 87.5,
            "x": -1.622, "y": 0.007, "z": 0.172,
            "yaw": 178.7,
            "target_yaw": 178.7,
            "vz": 0.0,
            "cycle_count": 0,
            "current_task_type": None,
            "current_task_id": None,
        }

    def start(self):
        self.running = True
        threading.Thread(target=self._serve, daemon=True).start()
        threading.Thread(target=self._heartbeat, daemon=True).start()
        threading.Thread(target=self._dynamics, daemon=True).start()

    def stop(self): self.running = False

    def _serve(self):
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try: srv.bind((self.host, self.port))
        except OSError as e:
            print(f"  ⚠️  Mock RDK :{self.port} 启动失败 (可能端口被占): {e}"); return
        srv.listen(8)
        print(f"  ✅ Mock RDK X5 监听 {self.host}:{self.port}")

        while self.running:
            try:
                c, addr = srv.accept()
                self.clients.append(c)
                c.settimeout(0.1)
                threading.Thread(target=self._handle_client, args=(c, addr), daemon=True).start()
            except: break

    def _handle_client(self, c, addr):
        buf = b""
        while self.running:
            try: chunk = c.recv(4096)
            except: time.sleep(0.1); continue
            if not chunk: break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try: msg = json.loads(line.decode())
                except: continue
                self._on_msg(c, msg, addr)
        if c in self.clients: self.clients.remove(c)
        try: c.close()
        except: pass

    def _on_msg(self, c, msg, addr):
        mt = msg.get("msg_type", "")
        tid = msg.get("task_id", 0)
        seq = msg.get("seq", 0)
        p = msg.get("payload", {})
        remote = addr[0]

        if mt == "heartbeat":
            # ── ✅ 识别 keepalive 心跳并应答 ──
            token = p.get("token", "")
            gs_id = p.get("ground_station_id", "")
            hb_seq = p.get("heartbeat_seq", 0)
            print(f"  💓 [Mock RDK] heartbeat #{hb_seq} gs_id={gs_id} token={token[:30]}...")
            ack = {
                "protocol_version": "1.0",
                "msg_type": "heartbeat_ack",
                "task_id": hb_seq, "seq": seq,
                "ts": int(time.time()*1000),
                "payload": {
                    "token": token,           # 回传 token（地面站校验）
                    "ground_station_id": gs_id,
                    "heartbeat_seq": hb_seq,
                    "drone_id": "AeroCopilot",
                    "uptime_s": round(time.monotonic() - self._t0, 1) if hasattr(self,'_t0') else 0,
                },
            }
            c.sendall((json.dumps(ack) + "\n").encode())
            return

        elif mt == "task":
            ttype = p.get("task_type", "")
            params = p.get("params", {})
            print(f"  📡 [Mock RDK] 收到 task #{tid} seq={seq} "
                  f"{ttype} {params}  ← {remote}")

            # ack
            ack = {
                "protocol_version": "1.0",
                "msg_type": "ack",
                "task_id": tid, "seq": seq,
                "ts": int(time.time()*1000),
                "payload": {"accepted": True, "code": 0, "reason": ""},
            }
            c.sendall((json.dumps(ack) + "\n").encode())

            # 记录当前任务（供动力学线程推进）
            self.state["current_task_type"] = ttype
            self.state["current_task_id"] = tid
            self.state["battery"] = max(0, self.state["battery"] - 0.1)

            # 执行：直接改目标状态
            self._execute(ttype, params)

    def _execute(self, ttype, params):
        s = self.state
        if ttype == "TAKEOFF":
            s["phase"] = "TAKEOFF"
            self.state["target_z"] = params.get("height_m", 1.5)
            self.state["vz"] = 0.8
            print(f"    ➡ 起飞目标 z={self.state['target_z']}m")
        elif ttype == "LAND":
            s["phase"] = "LAND"
            self.state["target_z"] = 0.2
            self.state["vz"] = -0.5
            print(f"    ➡ 降落 #mark={params.get('marker_id','?')}")
        elif ttype == "TURN":
            # 增量角度 —— 直接改 yaw_rate，持续推进直到 yaw_rate_remaining 耗尽
            ang = params.get("angle_deg", 0)
            s["phase"] = "TURN"
            duration = 0.15  # 和后端 COMMAND_RATE_LIMIT 对齐
            self.state["yaw_rate"] = ang / duration if duration > 0 else 0
            self.state["yaw_rate_remaining"] = ang
            print(f"    ➡ 增量转向 {ang:+.1f}° (rate {ang/duration:.0f}°/s)")
        elif ttype == "FORWARD":
            # 增量位移 —— 沿当前 yaw 前飞 distance_m (瞬时推进，不累积速度)
            dist = params.get("distance_m", 0.5)
            a = math.radians(s["yaw"])
            s["phase"] = "FORWARD"
            self.state["vx"] = math.cos(a) * dist  # 瞬时增量 (m per tick)
            self.state["vy"] = math.sin(a) * dist
            self.state["forward_remaining"] = dist
            print(f"    ➡ 增量前飞 {dist:.3f}m (沿 yaw={s['yaw']:.1f}°)")
        elif ttype == "ASCEND":
            h = params.get("height_m", s.get("target_z", 1.0))
            s["phase"] = "ASCEND"
            self.state["target_z"] = h
            self.state["vz"] = 0.8
            print(f"    ➡ 上升到 z={h}m")
        elif ttype == "DESCEND":
            h = params.get("height_m", s.get("target_z", 0.5))
            s["phase"] = "DESCEND"
            self.state["target_z"] = h
            self.state["vz"] = -0.8
            print(f"    ➡ 下降到 z={h}m")
        elif ttype == "STOP":
            s["phase"] = "HOVER"
            self.state["vx"] = self.state["vy"] = self.state["vz"] = 0
            self.state["yaw_rate"] = 0
            self.state["forward_remaining"] = 0
            print(f"    ➡ STOP 悬停")
        elif ttype in ("AUTOLAND", "RETURN", "CANCEL"):
            s["phase"] = "IDLE"
            self.state["vx"] = self.state["vy"] = self.state["vz"] = 0
            self.state["yaw_rate"] = 0
            print(f"    ➡ {ttype}")
        elif ttype == "FOLLOW":
            s["phase"] = "FOLLOW"
            self.state["target_z"] = params.get("height_m", 1.2)
            print(f"    ➡ 跟随 height={self.state['target_z']}m")
        elif ttype in ("ASCEND", "DESCEND", "BACK"):
            # 兼容但打 warning
            print(f"    ➡ {ttype} (兼容) params={params}")

    def _dynamics(self):
        """推进飞行器状态（100Hz）"""
        dt = 0.01
        while self.running:
            s = self.state
            s["cycle_count"] += 1

            # 高度 (PID)
            if "target_z" in s:
                dz = s["target_z"] - s["z"]
                s["vz"] = max(-1.5, min(1.5, dz * 2.0))
            s["z"] += s["vz"] * dt

            # 增量前飞 (FORWARD 是瞬时位移，由 _execute 直接设 vx/vy)
            if s.get("vx", 0) != 0 or s.get("vy", 0) != 0:
                # 每个 tick 推进 dt 时间的位移 (保持 vx/vy 不变直到下一条指令覆盖)
                prev_x, prev_y = s["x"], s["y"]
                s["x"] += s["vx"] * dt * 6.67   # 系数 ~7Hz 发送周期的补偿
                s["y"] += s["vy"] * dt * 6.67
                dist_per_tick = math.hypot(s["x"] - prev_x, s["y"] - prev_y)
                s["forward_remaining"] = max(0, s.get("forward_remaining", 0) - dist_per_tick)
                if s["forward_remaining"] <= 0:
                    s["vx"] = s["vy"] = 0
                    if s["phase"] == "FORWARD":
                        s["phase"] = "FOLLOW"  # 回到跟随态

            # 增量转向 (TURN 是瞬时角速度)
            if s.get("yaw_rate", 0) != 0:
                prev_yaw = s["yaw"]
                s["yaw"] += s["yaw_rate"] * dt
                # 用 yaw_rate_remaining 跟踪剩余角度，耗尽后停
                if "yaw_rate_remaining" in s:
                    s["yaw_rate_remaining"] -= abs(s["yaw_rate"]) * dt
                    if s["yaw_rate_remaining"] <= 0:
                        s["yaw_rate"] = 0
                        s["yaw_rate_remaining"] = 0
                        if s["phase"] == "TURN":
                            s["phase"] = "FOLLOW"

            # 到达高度后切状态
            if abs(s.get("vz",0)) < 0.05 and "target_z" in s and abs(s["target_z"] - s["z"]) < 0.05:
                if s["phase"] in ("TAKEOFF", "LAND", "ASCEND", "DESCEND"):
                    s["phase"] = "HOVER" if s["phase"] != "LAND" else "LANDED"
                    s["vz"] = 0

            time.sleep(dt)

    def _heartbeat(self):
        """向所有客户端发 status 遥测（1Hz）"""
        while self.running:
            s = self.state
            msg = {
                "protocol_version": "1.0",
                "msg_type": "status",
                "task_id": s.get("current_task_id", 0),
                "seq": 0,
                "ts": int(time.time()*1000),
                "payload": {
                    "state": 3 if s["phase"] in ("HOVER","IDLE","LANDED") else 2,  # 2=执行中 3=完成
                    "phase": s["phase"],
                    "battery": round(s["battery"], 1),
                    "error_code": 0,
                    "pose": {
                        "x": round(s["x"], 4),
                        "y": round(s["y"], 4),
                        "z": round(s["z"], 4),
                        "yaw_error": 0.0,
                        "distance": 0.0,
                        "timestamp": int(time.time()*1000),
                    },
                },
            }
            line = json.dumps(msg) + "\n"
            for c in list(self.clients):
                try: c.sendall(line.encode())
                except: pass
            time.sleep(1.0)


def main():
    print(f"\n{'='*55}")
    print(f"🎭  虚拟平台启动（闭环跟随版）")
    print(f"{'='*55}")

    # 1. 先建 RDK（这样可以把 state 传给 FakeViconDataStream）
    rdk = MockRDK(host="127.0.0.1", port=9527)
    rdk.start()

    # 2. Patch Vicon SDK — 直接读 RDK state 实现闭环
    install_mock_vicon(rdk)

    # 3. 环境变量
    os.environ["ONBOARD_HOST"] = "127.0.0.1"
    os.environ["ONBOARD_PORT"] = "9527"

    # 4. 启动主 Web 控制中心
    print(f"\n🚀  启动 Web 控制中心 ...\n")
    import vicon_control_web as vcw
    vcw.main()


if __name__ == "__main__":
    main()
