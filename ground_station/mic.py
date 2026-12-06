# =====================================================================
# 文件标注（新增注释块）
# 职责：麦克风实时录音：固定 3 秒、16 kHz / 单声道 / 16 bit，写入
#     /tmp/gs-mic-<时间戳>.wav，供 ASR HTTP 后端识别。
# 依赖/被调用：被 ground_station.asr_http.MicRecognizer 调用；
#     优先用第三方 sounddevice，缺失/失败时回落到 afrecord 命令（二选一，不再写第三种）。
# 接口契约：§9-Q1 语音输入侧（地面本地录音 → ASR 后端转文本）；判停逻辑固定时长，无 VAD。
# 对外接口：record_wav()、MicRecordError。
# =====================================================================
"""麦克风录音：sounddevice 优先，afrecord 命令兜底（固定时长，无 VAD）。"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
import wave
from pathlib import Path

log = logging.getLogger("ground.mic")

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16 bit int16


class MicRecordError(RuntimeError):
    """录音不可用：无设备 / 无权限 / 无录音后端。"""


def _record_sounddevice(path: Path, duration: float, rate: int, channels: int) -> bool:
    try:
        import numpy as np
        import sounddevice as sd
    except ImportError as exc:
        log.warning("未安装 sounddevice，改用命令行走录音：%s", exc)
        return False
    try:
        recording = sd.rec(
            int(duration * rate),
            samplerate=rate,
            channels=channels,
            dtype="int16",
            blocking=True,
        )
    except Exception as exc:  # 无设备/无权限/驱动异常等一律降级，不崩
        log.warning("sounddevice 录音失败：%s", exc)
        return False
    data = np.asarray(recording, dtype="int16")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(rate)
        wav.writeframes(data.tobytes())
    return path.exists()


def _record_afrecord(path: Path, duration: float, rate: int, channels: int) -> bool:
    exe = shutil.which("afrecord")
    if not exe:
        log.warning("未找到 afrecord 命令")
        return False
    try:
        subprocess.run(
            [
                exe,
                "-d",
                str(int(duration)),
                "-r",
                str(rate),
                "-c",
                str(channels),
                "-f",
                "LEI16",
                str(path),
            ],
            check=True,
            timeout=duration + 5,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("afrecord 录音失败：%s", exc)
        return False
    return path.exists()


def record_wav(duration: float = 3.0, rate: int = SAMPLE_RATE, channels: int = CHANNELS) -> Path:
    """录一段 WAV 到 /tmp/gs-mic-<时间戳>.wav，失败抛 MicRecordError。

    固定时长，不做 VAD；上层在失败时回落到键盘输入。
    """
    path = Path("/tmp/gs-mic-%s.wav" % time.strftime("%Y%m%d-%H%M%S"))
    if _record_sounddevice(path, duration, rate, channels):
        return path
    if _record_afrecord(path, duration, rate, channels):
        return path
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass
    raise MicRecordError(
        "录音失败：sounddevice 与 afrecord 均不可用（请检查麦克风权限，或安装 sounddevice）"
    )
