"""基于团队 ground_station 的语音控制端（Windows）。

把 voice.py 里缺的「真语音识别」补上：麦克风采集 → 本机 SenseVoice(8899) → 文本 →
团队 CommandParser/CommLink/GroundStation（协议 v1.0，NDJSON over TCP）。

用法：
    python voice_console.py --mode client --host 10.42.0.1 --port 9527
    python voice_console.py --mock --auto-confirm --no-tts          # 本机自测（假机载）
    python voice_console.py --keyboard                              # 键盘代替语音
    python voice_console.py --wav sample.wav --once                 # 用一段录音自测
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

DEFAULT_GROUND = r"D:\下载文件\郭沐和的团队网盘\郭沐和的团队网盘\飞行滑板系统工程126\aero-copilot-code-地面"
GROUND = Path(os.environ.get("AERO_GROUND_DIR") or DEFAULT_GROUND)
if not (GROUND / "ground_station" / "__init__.py").is_file():
    sys.exit("找不到 ground_station 代码，可用 AERO_GROUND_DIR 指定：%s" % GROUND)
sys.path.insert(0, str(GROUND))

from ground_station.__main__ import wait_for_link  # noqa: E402
from ground_station.comm import CommLink  # noqa: E402
from ground_station.mock_onboard import MockOnboard  # noqa: E402
from ground_station.parser import CommandParser  # noqa: E402
from ground_station.station import GroundStation  # noqa: E402
from ground_station.voice import (  # noqa: E402
    KeyboardRecognizer,
    SpeechRecognizer,
    TextToSpeech,
    VoiceManager,
)

ASR_URL = os.environ.get("AERO_ASR_URL", "http://127.0.0.1:8899").rstrip("/")
RATE = 16000
LOG = logging.getLogger("voice_console")


def asr_ready() -> bool:
    try:
        with urllib.request.urlopen(ASR_URL + "/health", timeout=1.5) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("model_loaded"))
    except Exception:
        return False


def pcm_to_wav(samples) -> bytes:
    """float32 [-1,1] → 16 kHz 单声道 PCM16 WAV。"""
    import numpy as np

    pcm = np.clip(np.round(np.asarray(samples) * 32767), -32768, 32767).astype("<i2")
    buf = __import__("io").BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def transcribe(wav_bytes: bytes, timeout: float = 30.0) -> str:
    boundary = "----aero%d" % int(time.time() * 1000)
    head = (
        "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voice.wav\"\r\n"
        "Content-Type: audio/wav\r\n\r\n" % boundary
    ).encode("utf-8")
    body = head + wav_bytes + ("\r\n--%s--\r\n" % boundary).encode("utf-8")
    req = urllib.request.Request(
        ASR_URL + "/asr/recognize?language=zh",
        data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return (json.loads(resp.read().decode("utf-8")).get("text") or "").strip()


class MicRecognizer(SpeechRecognizer):
    """麦克风 → 端点检测 → 本机识别。识别失败只丢这一段，不影响后续。"""

    def __init__(self, silence_ms: int = 700, min_ms: int = 300, max_s: float = 8.0, threshold: float = 0.012):
        self.silence_ms = silence_ms
        self.min_ms = min_ms
        self.max_s = max_s
        self.threshold = threshold
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._stop = threading.Event()
        self._thread = None
        self._failed = False

    def startCapture(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mic-asr", daemon=True)
        self._thread.start()

    def stopCapture(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as exc:  # 缺库/缺端口音频
            self._failed = True
            LOG.error("无法使用麦克风（%s），请改用 --keyboard 或 --wav。", exc)
            return
        frame = int(RATE * 0.05)
        buffer = []
        speaking = False
        silent = 0.0
        try:
            with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=frame) as stream:
                while not self._stop.is_set():
                    data, _ = stream.read(frame)
                    chunk = np.asarray(data, dtype="float32").reshape(-1) / 32768.0
                    rms = float(np.sqrt(float(np.mean(chunk * chunk))))
                    if rms >= self.threshold:
                        speaking = True
                        silent = 0.0
                        buffer.append(chunk)
                    elif speaking:
                        buffer.append(chunk)
                        silent += 0.05
                        done = silent * 1000 >= self.silence_ms or len(buffer) * 0.05 >= self.max_s
                        if done:
                            clip = np.concatenate(buffer) if buffer else None
                            buffer = []
                            speaking = False
                            if clip is not None and len(clip) >= RATE * self.min_ms / 1000:
                                try:
                                    text = transcribe(pcm_to_wav(clip))
                                    if text:
                                        self._queue.put(text)
                                except Exception as exc:
                                    LOG.warning("识别失败：%s", exc)
                    else:
                        buffer.clear()
        except Exception as exc:
            self._failed = True
            LOG.error("麦克风采集异常：%s", exc)

    def recognize(self, timeout: float = 0.2):
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def askYesNo(self, prompt: str, timeout: float = 30.0) -> bool:
        print(prompt, end="", flush=True)
        answer = []

        def read() -> None:
            try:
                answer.append(sys.stdin.readline())
            except Exception:
                answer.append("")

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        thread.join(timeout)
        text = (answer[0] if answer else "").strip().lower()
        print(text or "N（超时）")
        return text in {"y", "yes", "是", "确认", "好", "好的", "执行", "ok"}


class WavRecognizer(SpeechRecognizer):
    """用一段 16 kHz 单声道 WAV 代替麦克风，用于无麦克风自测。"""

    def __init__(self, path: str):
        self.path = path
        self._text = None
        self._used = False

    def startCapture(self) -> None:
        if self._used:
            return
        with wave.open(self.path, "rb") as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
                raise SystemExit("WAV 需为 16 kHz 单声道 PCM16：%s" % self.path)
        self._text = transcribe(Path(self.path).read_bytes())
        self._used = True

    def recognize(self, timeout: float = 0.2):
        if self._text:
            text, self._text = self._text, None
            return text
        return None

    @property
    def atEof(self) -> bool:
        return self._used and self._text is None


def build_recognizer(args) -> SpeechRecognizer:
    if getattr(args, "wav", None):
        return WavRecognizer(args.wav)
    if args.keyboard:
        return KeyboardRecognizer()
    if not asr_ready():
        LOG.warning("本机识别服务未就绪（%s/health），改用键盘输入。", ASR_URL)
        return KeyboardRecognizer()
    LOG.info("使用麦克风 + 本机 SenseVoice（%s）", ASR_URL)
    return MicRecognizer()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="voice_console", description="语音控制端（基于 ground_station + 本机 ASR）")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--mode", choices=("server", "client"), default=None)
    parser.add_argument("--mock", action="store_true", help="同时启动假机载端（仅 server 模式）")
    parser.add_argument("--keyboard", action="store_true", help="用键盘代替语音")
    parser.add_argument("--wav", default=None, help="用一段 16 kHz 单声道 WAV 代替麦克风")
    parser.add_argument("--scale", type=float, default=0.15)
    parser.add_argument("--no-tts", action="store_true")
    parser.add_argument("--auto-confirm", action="store_true", help="跳过二次确认（演示用）")
    parser.add_argument("--exit-on-eof", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    env = os.environ
    mode = (args.mode or env.get("GROUND_STATION_MODE") or ("server" if args.mock else "client")).lower()
    if args.mock and mode == "client":
        mode = "server"
    host = args.host or env.get("GROUND_STATION_HOST") or ("127.0.0.1" if mode == "server" else "10.42.0.1")
    port = args.port or int(env.get("GROUND_STATION_PORT") or 9527)

    recognizer = build_recognizer(args)
    tts = TextToSpeech(enabled=not args.no_tts)
    voice = VoiceManager(recognizer, tts)
    command_parser = CommandParser(requireConfirmation=not args.auto_confirm)

    comm = CommLink(host=host, port=port, mode=mode)
    try:
        comm.start()
    except OSError as exc:
        LOG.error("%s %s:%d 失败：%s", "监听" if mode == "server" else "连接", host, port, exc)
        return 1

    mock = None
    if args.mock:
        mock = MockOnboard(host="127.0.0.1" if host in ("0.0.0.0", "") else host, port=port, time_scale=args.scale)
        mock.start()

    station = GroundStation(comm, voice, command_parser, auto_confirm=args.auto_confirm,
                            exit_on_eof=args.exit_on_eof)
    print("=" * 66)
    print(" 语音控制端 · 协议 1.0 · %s %s:%d（mode=%s）" % ("监听" if mode == "server" else "连接", host, port, mode))
    print(" 识别：%s | mock=%s | TTS=%s" % (type(recognizer).__name__, "ON" if args.mock else "OFF",
                                          "ON" if tts.enabled else "OFF（日志）"))
    print(" 示例：起飞一米二 / 右转90度 / 后退三米 / 跟着我 / 降落到七号码")
    print("=" * 66)
    sys.stdout.flush()

    if mock is not None and not wait_for_link(comm, timeout=3.0):
        LOG.warning("mock 机载端 3 s 内未连上，首条指令可能失败")

    code = 0
    try:
        station.runEventLoop()
    except KeyboardInterrupt:
        print("\n收到 Ctrl-C，退出")
    except Exception:
        LOG.exception("事件循环异常退出")
        code = 1
    finally:
        station.stop()
        if mock is not None:
            mock.stop()
        comm.stop()
        station.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
