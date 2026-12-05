# 地面子系统（ground_station）

按 [11-地面与机载接口契约-20261204.md](../11-地面与机载接口契约-20261204.md) 搭的骨架。
Python 3.9+，**只用标准库**；没有板子/机载端也能用 mock 演示。

## 跑起来

```bash
cd ~/skatefly
python3 -m ground_station --mock --keyboard      # 本机演示（键盘当语音）
python3 -m ground_station --mock --keyboard --scale 0.3   # 慢一点，看清状态行
python3 -m ground_station                        # 只起 TCP server，等真机载连
```

可输入：`起飞一米二` / `右转90度` / `后退三米` / `跟着我` / `降落到七号码`。
起飞、降落、跟随会二次确认（`y`）；`--auto-confirm` 可跳过。Ctrl-C 退出。

## 测试

```bash
cd ~/skatefly
python3 -m unittest discover tests -v
```

## 文件

| 文件 | 职责 |
|---|---|
| `models.py` | MissionTask / TaskType(含 FOLLOW) / Pose / GroundState / LandingPhase / 消息信封 / 参数范围 |
| `parser.py` | CommandParser：keywordTable + 正则 + 滑窗模糊匹配 + requestConfirmation |
| `voice.py` | SpeechRecognizer 抽象、KeyboardRecognizer 兜底、macOS `say` TTS、MacOSSpeechRecognizer 占位 |
| `comm.py` | CommLink：TCP server :9527、NDJSON 拆包、ack 300 ms、同 seq 重发 3 次、1 Hz 心跳、3 s 断链 |
| `station.py` | GroundStation：状态机、runEventLoop、displayStatus |
| `mock_onboard.py` | 假机载：接单/ack/5 Hz status/TAKEOFF·TURN·BACK·LAND·FOLLOW 模拟 |
| `__main__.py` | 命令行入口（`--mock` / `--keyboard` / `--scale` / `--no-tts`） |
| `../tests/` | 31 个 unittest：解析、参数拒绝、超时重发、断链、状态流转、重复任务 |

## 协议实现口径

- 发送 seq 单调递增；ack 超时按**原字节**重发，复用同 `task_id` / `seq`。
- ack 超时 300 ms ×（1 次原发 + 3 次重发）≈ 1.2 s，失败置 `TIMEOUT(5)` 并播报「指令未送达」。
- 机载 5 Hz `status`，终态只发一次；重复 `(task_id, seq)` task 只补 ack 不重跑。
- 心跳 1 Hz；3 s 无任何消息判断链，地面回 IDLE 并播报。
- `landingPhase` 只从 LAND 的 status `phase` 读取；其余任务忽略。

## TODO（必须等真机/机载确认）

1. **macOS 语音识别**：`voice.MacOSSpeechRecognizer` 仅检测 PyObjC `Speech` 是否安装，未实现采集；本机无第三方库，暂用键盘。真机需 AVFoundation/SFSpeechRecognizer 或板端离线 ASR。
2. **真机载联调**：`mock_onboard.py` 的位姿是理想曲线；需替换为真飞控反馈（ENU、米、机载时钟）。
3. **FOLLOW 结束条件**：mock 模拟「丢目标 → 5101」；真机 `CANCELED`（state=6）尚未定义消息体。
4. **心跳 task_id**：契约要求所有消息带 1–2147483647 的 task_id，但 heartbeat 无任务，当前填 `0`（或最近 task_id），需与机载约定。
5. **断链后飞控行为**：3 s 断链后悬停/降落/返航由机载决定，地面目前只置 IDLE，不发送 CANCELED。
6. **重连退避**：机载侧 mock 已按 1/2/5 s；地面 server 不主动重连，等待 client。
7. **`FOLLOW.follow_distance_m`**：契约写「必填」又给默认 1.5，当前缺省填 1.5，联调时需统一。
8. **TTS 并发**：`say` 异步播放，多条播报可能叠音，现场可改串行队列。
