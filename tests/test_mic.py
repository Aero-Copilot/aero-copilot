# =====================================================================
# 文件标注（新增注释块）
# 职责：验证 --mic 麦克风输入：回车触发录音、上传识别、录音失败回落键盘。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.asr_http.MicRecognizer / select_asr、
#     ground_station.mic.MicRecordError、ground_station.voice.BLANK_LINE。
# 接口契约：§9-Q1（地面本地录音 → ASR 后端转文本）。
# 对外接口：无（测试类 TestMicRecognizer / TestSelectAsrMic）。
# =====================================================================
"""麦克风输入测试：回车触发录音、上传、失败回落键盘。"""

import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ground_station.asr_http import MicRecognizer, select_asr
from ground_station.mic import MicRecordError
from ground_station.voice import BLANK_LINE


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]


def make_mic():
    mic = MicRecognizer("http://127.0.0.1:8899")
    mic.lines._capturing = True  # 直接向队列注入，不启动真实 stdin 泵
    return mic


class TestMicRecognizer(unittest.TestCase):
    def test_blank_line_triggers_record_and_upload(self):
        mic = make_mic()
        with patch("ground_station.asr_http.record_wav", return_value=Path("/tmp/x.wav")) as rec, \
                patch("ground_station.asr_http.transcribe",
                      return_value="<|zh|><|NEUTRAL|><|Speech|><|woitn|>右转九十度") as tr, \
                patch("builtins.print"):
            mic.lines._queue.put(BLANK_LINE)
            self.assertIsNone(mic.recognize(timeout=0.2))  # 触发录音，返回 None
            text = mic.recognize(timeout=2.0)  # 等后台线程识别完成
        self.assertEqual(text, "<|zh|><|NEUTRAL|><|Speech|><|woitn|>右转九十度")
        self.assertFalse(mic.pending)
        rec.assert_called_once_with(3.0)
        tr.assert_called_once_with("http://127.0.0.1:8899", "/tmp/x.wav")

    def test_record_failure_falls_back_to_keyboard(self):
        mic = make_mic()
        with patch("ground_station.asr_http.record_wav",
                   side_effect=MicRecordError("no mic")), \
                patch("builtins.print"):
            mic.lines._queue.put(BLANK_LINE)
            mic.recognize(timeout=0.2)
            self.assertIsNone(mic.recognize(timeout=2.0))
        self.assertTrue(mic.keyboard_only)
        # 此后文本输入直接作为识别文本返回
        mic.lines._queue.put("右转90度")
        self.assertEqual(mic.recognize(timeout=0.2), "右转90度")

    def test_text_line_returned_directly_in_mic_mode(self):
        mic = make_mic()
        mic.lines._queue.put("起飞一米二")
        self.assertEqual(mic.recognize(timeout=0.2), "起飞一米二")


class TestSelectAsrMic(unittest.TestCase):
    def test_select_asr_mic_returns_mic_recognizer(self):
        with patch("ground_station.asr_http.urlopen",
                   return_value=FakeResponse({"status": "ok"})):
            recognizer = select_asr("http://127.0.0.1:8899", mic=True)
        self.assertIsInstance(recognizer, MicRecognizer)


if __name__ == "__main__":
    unittest.main()
