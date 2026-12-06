# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证 ASR HTTP 客户端 `--asr` 接线：/health 探活成功走 WAV 上传、
#     探活失败/连接异常/非法地址一律降级键盘输入；--asr 与 --keyboard 互斥。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.asr_http.select_asr / WavRecognizer、
#     ground_station.voice.KeyboardRecognizer、ground_station.__main__.build_arg_parser。
# 接口契约：§9-Q1（地面侧语音转文本）、ASR HTTP 服务根地址 + /health + /asr/recognize。
# 对外接口：无（测试类 TestSelectAsr / TestAsrCli）。
# =====================================================================
"""ASR HTTP 接入测试：探活成功接 WAV 上传，失败降级回键盘。"""

import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from ground_station.__main__ import build_arg_parser
from ground_station.asr_http import WavRecognizer, select_asr
from ground_station.voice import KeyboardRecognizer


class FakeResponse:
    """最小 HTTP 响应替身：只提供 response() 用到的上下文管理与 read()。"""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]


class TestSelectAsr(unittest.TestCase):
    def test_health_ok_returns_wav_recognizer(self):
        with patch("ground_station.asr_http.urlopen",
                   return_value=FakeResponse({"status": "ok"})) as opened:
            recognizer = select_asr("http://127.0.0.1:8000/")
        self.assertIsInstance(recognizer, WavRecognizer)
        self.assertEqual(recognizer.base, "http://127.0.0.1:8000")
        self.assertEqual(opened.call_args.args[0], "http://127.0.0.1:8000/health")
        self.assertEqual(opened.call_args.kwargs["timeout"], 2)

    def test_health_not_ok_falls_back_to_keyboard(self):
        with patch("ground_station.asr_http.urlopen",
                   return_value=FakeResponse({"status": "loading"})):
            with self.assertLogs("ground.asr", level="WARNING") as logs:
                recognizer = select_asr("http://127.0.0.1:8000")
        self.assertIsInstance(recognizer, KeyboardRecognizer)
        self.assertIn("回落键盘输入", "\n".join(logs.output))

    def test_connection_error_falls_back_to_keyboard(self):
        with patch("ground_station.asr_http.urlopen", side_effect=ConnectionRefusedError("refused")):
            with self.assertLogs("ground.asr", level="WARNING") as logs:
                recognizer = select_asr("http://127.0.0.1:8000")
        self.assertIsInstance(recognizer, KeyboardRecognizer)
        self.assertIn("refused", "\n".join(logs.output))

    def test_invalid_base_url_falls_back_without_probe(self):
        for url in ("ftp://127.0.0.1", "http://", "http://user@127.0.0.1:8000",
                    "http://127.0.0.1:8000/?token=1", "127.0.0.1:8000"):
            with self.subTest(url=url), \
                    patch("ground_station.asr_http.urlopen") as opened, \
                    self.assertLogs("ground.asr", level="WARNING"):
                self.assertIsInstance(select_asr(url), KeyboardRecognizer)
                opened.assert_not_called()


class TestAsrCli(unittest.TestCase):
    def test_asr_url_is_parsed(self):
        args = build_arg_parser().parse_args(["--asr", "http://127.0.0.1:8000"])
        self.assertEqual(args.asr, "http://127.0.0.1:8000")

    def test_asr_and_keyboard_are_mutually_exclusive(self):
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
            build_arg_parser().parse_args(["--asr", "http://127.0.0.1:8000", "--keyboard"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with argument", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
