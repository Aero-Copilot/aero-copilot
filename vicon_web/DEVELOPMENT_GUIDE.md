# Vicon AeroCopilot 无人机自动跟随 — 开发与集成手册

> 最后更新：2026-12-06
> 作者：开发团队
> 状态：**虚拟平台端到端通过 · 等真实 RDK X5 硬件集成**

---

## 📑 目录

1. [系统架构](#1-系统架构)
2. [快速启动](#2-快速启动)
3. [协议与契约](#3-协议与契约)
4. [通信协议详解](#4-通信协议详解)
5. [API 参考](#5-api-参考)
6. [控制算法](#6-控制算法)
7. [虚拟平台使用](#7-虚拟平台使用)
8. [真实硬件切换](#8-真实硬件切换)
9. [机载端 (RDK X5) 集成指引](#9-机载端-rdk-x5-集成指引)
10. [常见问题](#10-常见问题)

---

## 1. 系统架构

```
┌────────────────────┐  TCP :801   ┌─────────────────────────────────────────────┐  TCP :9527   ┌────────────────┐
│  Vicon Tracker      │────────────►│  PC  Python 控制中心 (vicon_control_web.py)    │─────────────►│  RDK X5 机载   │
│                     │  100Hz 6DoF │                                             │  NDJSON      │                │
│  AeroCopilot (01)   │             │  ┌─ ViconSource (100Hz 拉帧)                │              │  飞控执行      │
│  0001 (机器狗)      │             │  ├─ Autopilot (每 n ms 决策 TURN/FOLLOW/...) │              │  Mock/真飞控   │
└────────────────────┘             │  ├─ OnboardLink (TCP + keepalive 心跳)       │              │                │
                                   │  └─ HTTP Server :8765 (Web UI + API)          │              └────────────────┘
                                   └─────────────────────────────────────────────┘
                                              │  HTTP :8765
                                              ▼
                                    ┌───────────────────┐
                                    │  浏览器前端         │
                                    │  Canvas 3D 视图    │
                                    │  手动指令面板       │
                                    │  自动飞行状态       │
                                    │  指令历史/日志      │
                                    └───────────────────┘
```

### 关键参数

| 项 | 默认 | 说明 |
|---|---|---|
| Vicon 帧率 | 100 Hz | Tracker 相机输出 |
| Rigid Body | `AeroCopilot` (无人机) · `0001` (机器狗) | 名字由 Vicon Tracker 里配 |
| 机载 TCP | `10.42.0.1:9527` | RDK X5 默认 |
| Web UI | `http://localhost:8765/` | 控制中心 |
| 控制周期 | 100 ms | 每 n ms 跑一次自动飞行决策 |
| 心跳间隔 | 1.0 s | Keepalive 心跳 |
| 心跳超时 | 3.0 s | 超过此时间没收到 ack → 触发重连 |
| 地面站 ID | `PC_VICON_CTRL_01` | 可通过环境变量 `GS_ID` 改 |

---

## 2. 快速启动

### 2.1 虚拟平台（无硬件）

```bat
cd E:\vicon_bridge
python310\python.exe mock_platform.py
```

然后浏览器访问 **http://localhost:8765/**

虚拟平台包含：
- ✅ Mock Vicon Tracker (100Hz 输出 AeroCopilot + 0001)
- ✅ Mock 机载 RDK X5 (TCP :9527 NDJSON)
- ✅ Mock AeroCopilot 动力学 (自动飞向狗)
- ✅ Mock 狗绕圈运动
- ✅ 完整 keepalive 心跳 + RTT 测量 + watchdog 超时重连
- ✅ 自动飞行闭环 + 手动指令面板 + 历史轨迹

### 2.2 真实硬件

```bat
cd E:\vicon_bridge
set ONBOARD_HOST=10.42.0.1
set ONBOARD_PORT=9527
python310\python.exe vicon_control_web.py
```

前提：
- Vicon Tracker 运行 → **System → DataStream → Enabled** ✅
- Vicon 有 `AeroCopilot` 和 `0001` 两个 Rigid Body
- RDK X5 机载服务在 `:9527` 监听

---

## 3. 协议与契约

### 3.1 NDJSON 信封格式

所有消息（地面站 ↔ 机载）使用 **NDJSON**（每行一条 JSON，`\n` 分隔）：

```json
{
  "protocol_version": "1.0",
  "msg_type":         "task | heartbeat | heartbeat_ack | ack | status",
  "task_id":          1001,
  "seq":              42,
  "ts":               1796535510545,
  "payload":          { ... }
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `protocol_version` | string | 固定 `"1.0"`，协议版本号（升级时改） |
| `msg_type` | string | 消息类型（见 §4） |
| `task_id` | int | 任务唯一标识（心跳用自增序号） |
| `seq` | int | 本机发送序号（每发一条 +1） |
| `ts` | int | 发送时刻（毫秒时间戳，Unix epoch） |
| `payload` | object | 消息体（不同 msg_type 结构不同） |

### 3.2 版本兼容性

- 机载端只认 `"protocol_version": "1.0"` 的信封
- 未来协议升级 → 新版本号 + 机载端先兼容旧版（双版本并行一段时间）

---

## 4. 通信协议详解

### 4.1 Keepalive 心跳（可识别）

**方向**：地面站 → 机载  
**频率**：每秒 1 次  
**msg_type**：`"heartbeat"`

```jsonc
// 地面站发
{
  "protocol_version": "1.0",
  "msg_type": "heartbeat",
  "task_id": 16,                               // 心跳自增序号
  "seq": 16,
  "ts": 1796535510545,
  "payload": {
    "state":           "IDLE",                 // 地面站状态 (IDLE / RUNNING / ERROR)
    "protocol_version": "1.0",
    "ground_station_id": "PC_VICON_CTRL_01",   // ✅ 地面站唯一标识（机载用来识别"这是正确的地面站"）
    "heartbeat_seq":    16,                    // 心跳序号（机载回 ack 时原样带回来）
    "token":            "PC_VICON_CTRL_01:1796535510545:16",  // ✅ 每次心跳唯一 token（防伪造）
    "vicon_subjects":   ["AeroCopilot", "0001"]              // 地面站正在追踪的 subject
  }
}
```

**机载应答**：
```jsonc
// 机载回 heartbeat_ack
{
  "protocol_version": "1.0",
  "msg_type": "heartbeat_ack",
  "task_id": 16,
  "seq": 17,
  "ts": 1796535510546,
  "payload": {
    "token":             "PC_VICON_CTRL_01:1796535510545:16",  // 原样回传（地面站校验）
    "ground_station_id": "PC_VICON_CTRL_01",                   // ✅ 确认我在跟哪个地面站对话
    "heartbeat_seq":     16,
    "drone_id":          "AeroCopilot",
    "uptime_s":          127.5,                                // 机载运行时长
    "battery":           87.5
  }
}
```

**识别机制**：

| 校验点 | 机载端 | 地面站端 |
|---|---|---|
| `ground_station_id` | 记住第一次连的地面站 ID → 后续只有 ID 匹配才接受指令 | 校验 ack 里的 gs_id 必须等于自己的 gs_id |
| `token` | 回传时原样带回来（不生成） | 校验 ack token 必须等于刚才发的 token（**防伪造/重放**） |
| `heartbeat_seq` | 跟踪最大值，如果突然变小或缺失 → 警告 | 跟踪最大值 |

### 4.2 任务指令（地面站 → 机载）

```jsonc
{
  "protocol_version": "1.0",
  "msg_type": "task",
  "task_id": 1001,
  "seq": 42,
  "ts": 1796535510545,
  "payload": {
    "task_type":   "TURN | FORWARD | TAKEOFF | LAND | FOLLOW | STOP | BACK | CANCEL | AUTOLAND | RETURN",
    "params":      { ... },            // 见下表
    "confirmed":   true,               // 必须为 true（防误触）
    "source_text": "auto:偏航-136°→转-30°"  // 可选：指令来源（自动飞行/手动）
  }
}
```

#### 任务类型与 params

| task_type | params | 说明 |
|---|---|---|
| `TAKEOFF` | `height_m: float` | 起飞/飞到指定高度 (0.3~3.0 m) |
| `LAND` | `marker_id: int` | 降落到指定 AprilTag 标记 |
| `FORWARD` | `distance_m: float` | 沿当前 yaw 前飞指定距离 (m) |
| `BACK` | `distance_m: float` | 后退指定距离 (m) |
| `TURN` | `angle_deg: float` | 左转/右转 (±180°, 正=左转) |
| `FOLLOW` | `follow_distance_m`, `height_m` | 跟随目标 |
| `STOP` | (空) | 停止移动，悬停 |
| `ASCEND` | `height_m` | 升高到指定高度 |
| `DESCEND` | `height_m` | 降低到指定高度 |
| `AUTOLAND` | (空) | 自动降落 |
| `RETURN` | (空) | 返航到起点 |
| `CANCEL` | (空) | 取消当前任务 |

### 4.3 任务 ACK（机载 → 地面站）

```jsonc
{
  "protocol_version": "1.0",
  "msg_type": "ack",
  "task_id": 1001,
  "seq": 43,
  "ts": 1796535510546,
  "payload": {
    "accepted": true,            // true=接受, false=拒绝
    "code":     0,               // 错误码（0=ok）
    "reason":   "",              // 拒绝原因（如果 rejected）
    "executing": true,           // 是否开始执行
    "current_task_type": "TURN"  // 机载当前正在执行的任务
  }
}
```

### 4.4 状态遥测（机载 → 地面站，1Hz）

```jsonc
{
  "protocol_version": "1.0",
  "msg_type": "status",
  "task_id": 1001,
  "seq": 0,
  "ts": 1796535510545,
  "payload": {
    "state":        3,               // 0=待发 1=已接单 2=执行中 3=完成 4=失败 5=超时 6=取消
    "phase":        "TURN",          // 任务阶段 (IDLE/TAKEOFF/FORWARD/TURN/LAND/FOLLOW/HOVER/...)
    "battery":      87.5,
    "error_code":   0,
    "pose": {
      "x":           -0.2100,        // m
      "y":           +1.7490,        // m
      "z":           +1.5000,        // m
      "yaw_error":   -30.0,          // 当前任务的 yaw 误差 (°)
      "distance":    0.85,           // 当前任务还剩距离 (m)
      "timestamp":   1796535510540
    }
  }
}
```

---

## 5. API 参考

### 5.1 HTTP API（Web 控制中心）

| 端点 | Method | 说明 |
|---|---|---|
| `/` | GET | 返回前端 HTML（单文件内嵌，无外部依赖） |
| `/api/state` | GET | 返回完整状态快照（Vicon + Link + Auto + Log + Tasks） |
| `/api/cmd` | POST | 发送手动指令 → 机载 |
| `/api/auto/toggle` | POST | 启动/停止自动飞行 |

#### POST /api/cmd

```json
// Request
{"task_type": "TURN", "params": {"angle_deg": -30.0}}

// Response
{"ok": true, "task_id": 1002}
```

#### POST /api/auto/toggle

```json
// 启动
{"target_z": 1.5, "cycle_ms": 100}

// 停止（空 body 也行）
{"target_z": 1.5, "cycle_ms": 100}
```

### 5.2 /api/state 返回结构（节选）

```json
{
  "vicon": {
    "connected": true, "hz": 100.0,
    "subjects": ["AeroCopilot", "0001"],
    "drone":  {"x_m": -1.622, "y_m": 0.007, "z_m": 1.496,
               "yaw_deg": 178.7, "quat_wxyz": [0.003, 0.012, 1.0, 0.017],
               "occluded": false, "frame": 152642},
    "target": {"x_m": 0.682, "y_m": 2.071, "z_m": 0.352, ...},
    "history": [{"x":-1.622,"y":0.007,"z":1.496,"ts":...}, ...]  // 最多 300 帧
  },
  "link": {
    "online": true, "target": "127.0.0.1:9527", "ground_station_id": "PC_VICON_CTRL_01",
    "heartbeat_sent": true, "hb_seq": 16, "hb_token": "PC_VICON_CTRL_01:...",
    "heartbeat_ok": true, "last_hb_ack_ms": 1796535510546,
    "rtt_ms": 0.0, "token_ok": true, "gs_id_match": true,
    "telemetry": {"phase": "TURN", "battery": 87.5, "x": -0.21, ...}
  },
  "auto": {
    "enabled": true, "target_z": 1.5, "cycle_ms": 100,
    "last_action": "TURN", "last_decision": "偏航 -136° → 转 -30°",
    "cycle_count": 1495, "drone_dist": 1.676, "yaw_err": 15.16
  },
  "tasks": [...]    // 最近 100 条已发送指令
}
```

---

## 6. 控制算法

### 6.1 自动飞行决策（每 n ms）

```
每 cycle_ms (默认 100ms):
  读 AeroCopilot (x,y,z,yaw) + 0001 (x,y)
  ──────────────────────────────────────
  dx = target.x - drone.x
  dy = target.y - drone.y
  dz = target_z - drone.z
  dist_xy = hypot(dx, dy)
  desired_yaw = atan2(dy, dx)
  yaw_err = normalize(desired_yaw - drone.yaw)  // [-180, 180]

  ┌─ dist_xy > 0.15m  (还没到狗正上方)
  │   ├─ |yaw_err| > 15°  → 发 TURN  clamp(yaw_err, ±30°)
  │   └─ |yaw_err| ≤ 15°  → 发 FORWARD  min(dist_xy, 0.1m)
  │
  └─ dist_xy ≤ 0.15m  (已到正上方)
      ├─ |dz| > 0.08m      → 发 TAKEOFF target_z
      └─ |dz| ≤ 0.08m      → 发 STOP (悬停，完成!)

  节流: 同一指令 300ms 内不重复发（避免抖）
```

### 6.2 阈值表（代码顶部可调）

| 常量 | 默认 | 说明 |
|---|---|---|
| `YAW_TURN_THRESHOLD` | 15° | 偏航超过此值才发转向 |
| `XY_REACHED_THRESHOLD` | 0.15 m | 水平距离小于此值认为到正上方 |
| `ALT_THRESHOLD` | 0.08 m | 高度误差小于此值视为到位 |
| `TURN_ANGLE_MAX` | 30° | 每次最多转多少度 |
| `FORWARD_SPEED` | 0.5 m/s | 估算前飞速度（算 FORWARD distance_m） |
| HEARTBEAT_INTERVAL | 1.0 s | 心跳间隔 |
| HEARTBEAT_TIMEOUT | 3.0 s | 心跳超时 → 触发重连 |

---

## 7. 虚拟平台使用

### 7.1 虚拟平台包含什么

```
┌──────────────────────────────────────────────────────┐
│ mock_platform.py                                      │
│  ├─ Fake Vicon SDK (patch sys.modules)                │
│  │    ├─ 100Hz 输出 AeroCopilot + 0001                │
│  │    ├─ AeroCopilot: PD 控制自动飞行（TURN→FORWARD）│
│  │    └─ 0001: 1.8m 半径绕圈                          │
│  └─ Mock RDK X5 (TCP 127.0.0.1:9527)                  │
│       ├─ NDJSON 协议收发                              │
│       ├─ 识别 heartbeat 回 heartbeat_ack               │
│       ├─ 收 task 回 ack + 推进动力学状态              │
│       └─ 1Hz 发 status 遥测                           │
└──────────────────────────────────────────────────────┘
```

### 7.2 虚拟平台实测（运行 2 分钟）

| 指标 | 值 |
|---|---|
| Vicon | 100Hz ✅ |
| Link | online=True, 心跳 RTT=0ms, token_ok ✅ |
| Auto | 1495 条指令（TURN/FORWARD 交替闭环） |
| Drone 起点 | (-1.622, 0.007, 0.172) m |
| Drone 终点 | (0.318, -0.450, 1.496) m（飞向狗） |
| 狗 | 1.8m 半径绕圈 |
| 所有指令 | ok=True ✅, Mock RDK 每条都 ack |

### 7.3 虚拟平台 vs 真实硬件对比

| 项 | 虚拟 | 真实 |
|---|---|---|
| Vicon 数据源 | Fake SDK 100Hz | ViconDataStream SDK 100Hz |
| TCP 目标 | 127.0.0.1:9527 | 10.42.0.1:9527 |
| 机载执行 | Mock 动力学推进 | 飞控实际执行 |
| 切换命令 | `mock_platform.py` | `vicon_control_web.py` |

---

## 8. 真实硬件切换

### 8.1 环境变量（零代码修改）

```bat
REM → 真实 Vicon + 真实 RDK
set VICON_HOST=192.168.10.1
set VICON_PORT=801
set ONBOARD_HOST=10.42.0.1
set ONBOARD_PORT=9527
set GS_ID=PC_VICON_CTRL_01
python310\python.exe vicon_control_web.py
```

### 8.2 Vicon Tracker 配置清单

- [ ] **System → DataStream → Enabled** ✅
- [ ] Rigid Body `AeroCopilot` 存在（区分大小写）
- [ ] Rigid Body `0001` 存在（或机器狗的 Rigid Body 叫其他名字 → 改代码 `TARGET_NAME`）
- [ ] Tracker 主机防火墙放行 TCP 801
- [ ] Tracker 主机 IP 确认

### 8.3 RDK X5 机载配置清单

- [ ] TCP 服务监听 `:9527`
- [ ] NDJSON 协议实现（见 §4）
- [ ] 识别 `msg_type: "heartbeat"` → 回 `heartbeat_ack`
- [ ] 识别 `msg_type: "task"` → 回 `ack` → 执行飞控动作
- [ ] 1Hz 发 `msg_type: "status"` 遥测

---

## 9. 机载端 (RDK X5) 集成指引

### 9.1 机载端协议处理伪代码（Python）

```python
import socket, json, time, threading

sock = socket.socket()
sock.bind(("0.0.0.0", 9527))
sock.listen(4)

# ── 状态 ──
ground_station_id = None   # 记住第一次连的地面站
last_hb_token = None
state = {"phase": "IDLE", "battery": 87.5}

def handle_client(c):
    global ground_station_id, last_hb_token
    buf = b""
    while True:
        data = c.recv(4096)
        if not data: break
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try: msg = json.loads(line.decode())
            except: continue

            mt = msg.get("msg_type")
            p = msg.get("payload", {})

            if mt == "heartbeat":
                # ── 识别地面站 ──
                gs_id = p.get("ground_station_id", "")
                if ground_station_id is None:
                    ground_station_id = gs_id
                    print(f"✅ 地面站识别: {gs_id}")
                elif gs_id != ground_station_id:
                    print(f"⚠️  收到非预期地面站心跳: {gs_id} ≠ {ground_station_id}")
                    # 可选：拒绝或隔离处理

                token = p.get("token", "")
                hb_seq = p.get("heartbeat_seq", 0)
                last_hb_token = token

                ack = {
                    "protocol_version": "1.0",
                    "msg_type": "heartbeat_ack",
                    "task_id": hb_seq, "seq": msg.get("seq", 0),
                    "ts": int(time.time()*1000),
                    "payload": {
                        "token": token, "ground_station_id": gs_id,
                        "heartbeat_seq": hb_seq,
                        "drone_id": "AeroCopilot",
                        "battery": state["battery"]
                    }
                }
                c.sendall((json.dumps(ack) + "\n").encode())

            elif mt == "task":
                task_type = p.get("task_type", "")
                params = p.get("params", {})

                # ── 回 ACK ──
                ack = {
                    "protocol_version": "1.0",
                    "msg_type": "ack",
                    "task_id": msg.get("task_id"), "seq": msg.get("seq", 0),
                    "ts": int(time.time()*1000),
                    "payload": {
                        "accepted": True, "code": 0, "reason": "",
                        "executing": True, "current_task_type": task_type
                    }
                }
                c.sendall((json.dumps(ack) + "\n").encode())

                # ── 执行飞控动作 ──
                execute_task(task_type, params)   # ← 调用飞控 API

# ── 状态遥测线程 (1Hz) ──
def status_broadcast(clients):
    while True:
        pose = get_fc_pose()   # ← 从飞控读位姿
        st = {
            "protocol_version": "1.0", "msg_type": "status",
            "task_id": 0, "seq": 0, "ts": int(time.time()*1000),
            "payload": {
                "state": 3, "phase": state["phase"],
                "battery": state["battery"], "error_code": 0,
                "pose": pose
            }
        }
        line = json.dumps(st) + "\n"
        for c in clients:
            try: c.sendall(line.encode())
            except: pass
        time.sleep(1.0)
```

### 9.2 机载端任务执行映射

| task_type | 机载端对应 | 示例参数 |
|---|---|---|
| `TAKEOFF` | 调用飞控起飞 API | `{"height_m": 1.5}` |
| `LAND` | 调用 AprilTag 降落 API | `{"marker_id": 7}` |
| `FORWARD` | 前飞指定距离（沿当前 yaw） | `{"distance_m": 0.5}` |
| `TURN` | 相对转向（角度 ±180°） | `{"angle_deg": -30.0}` |
| `STOP` | 悬停 | `{}` |
| `FOLLOW` | 跟随目标 | `{"follow_distance_m": 1.5}` |

### 9.3 安全建议

- **双地面站**：如果同时有多个 PC 连到无人机 → 无人机只接受第一个 `ground_station_id` 的指令，其他的忽略或告警
- **`confirmed: true`**：必须带这个字段才执行（防止误触）
- **超时保护**：超过 3 秒没收到心跳 → 进入 FAILSAFE（返航或悬停）
- **电量保护**：`battery < 20%` → 拒绝新任务，自动返航

---

## 10. 常见问题

### Q1: Vicon 连不上？
检查 Vicon Tracker → System → DataStream → Enabled。端口默认 801。防火墙放行。

### Q2: Rigid Body 名字不匹配？
改 `vicon_control_web.py` 顶部的 `DRONE_NAME` / `TARGET_NAME`。或者前端 /api/state 看 `vicon.subjects` 实际名字。

### Q3: 心跳一直 token_ok=False？
说明机载端没有原样回传 token。检查机载 heartbeat_ack payload 里有没有 `token` 字段。

### Q4: Link 绿灯但心跳 RTT 一直 -1ms？
机载版本太旧，不识别 `heartbeat` msg_type。升级机载端到 v1.0 协议。

### Q5: 自动飞行抖动？
调大 `YAW_TURN_THRESHOLD`（默认 15° → 25°）或调小 `TURN_ANGLE_MAX`。或者调大 `HEARTBEAT_INTERVAL`。

### Q6: 想换地面站 ID？
```bat
set GS_ID=MY_GROUND_STATION_02
python310\python.exe mock_platform.py
```

### Q7: 想换 Vicon/机载 IP 但不改代码？
```bat
set VICON_HOST=192.168.1.100
set ONBOARD_HOST=192.168.1.50
python310\python.exe vicon_control_web.py
```

---

## 📁 项目文件清单

```
E:\vicon_bridge\
├── vicon_control_web.py    # 统一后端 + 内嵌 HTML 前端（生产用）
├── mock_platform.py        # 虚拟平台入口（开发/测试用）
├── vicon_web.py            # 早期版本（Vicon 监控 only，保留参考）
├── vicon_autopilot.py      # 早期版本（CLI 自动飞行，保留参考）
├── python310/              # Python 3.10 + vicon_dssdk 1.13.0
│   ├── python.exe
│   ├── Lib/site-packages/vicon_dssdk/
│   └── ...
├── voice_ground/ddc/       # "语音地面" 通信协议参考（原版 NDJSON 协议定义）
└── report/                 # 日志/历史输出
```
