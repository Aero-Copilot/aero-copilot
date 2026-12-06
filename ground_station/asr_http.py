"""HTTP ASR input: --asr 下每行输入 WAV 路径；--mic 下按回车录音；确认仍走文本。"""
import http.client
import json
import logging
from pathlib import Path
import queue
import threading
import uuid
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from .voice import BLANK_LINE, KeyboardRecognizer, SpeechRecognizer
from .mic import MicRecordError, record_wav

log = logging.getLogger('ground.asr')
LIMIT = 16 * 1024 * 1024
ERRORS = (ValueError, OSError, http.client.HTTPException)


def response(req, timeout):
    with urlopen(req, timeout=timeout) as r:
        body = r.read(65537)
    if len(body) > 65536:
        raise ValueError('ASR response too large')
    obj = json.loads(body)
    if not isinstance(obj, dict):
        raise ValueError('expected JSON object')
    return obj


def select_asr(url, mic=False):
    try:
        u = urlsplit(url)
        if u.scheme not in ('http', 'https') or not u.hostname or u.query or u.fragment or u.username is not None:
            raise ValueError('expected HTTP(S) service base URL')
        base = url.rstrip('/')
        if response(base + '/health', 2).get('status') != 'ok':
            raise ValueError('health.status != ok')
    except ERRORS as exc:
        log.warning('ASR 探活失败，回落键盘输入：%s', exc)
        return KeyboardRecognizer()
    if mic:
        log.info('ASR 已就绪：按回车录音 3 秒，识别结果自动下发；确认时输入 y/n')
        return MicRecognizer(base)
    log.info('ASR 已就绪：每行输入一个 WAV 文件路径，确认时输入 y/n')
    return WavRecognizer(base)


def transcribe(base, name):
    path = Path(name).expanduser()
    if path.suffix.lower() != '.wav' or not path.is_file():
        raise ValueError('请输入本地 WAV 文件路径')
    with path.open('rb') as f:
        data = f.read(LIMIT + 1)
    if len(data) > LIMIT or data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        raise ValueError('无效 WAV 或超过 16 MiB')
    boundary = uuid.uuid4().hex
    header = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
              'Content-Type: audio/wav\r\n\r\n').encode()
    body = header + data + f'\r\n--{boundary}--\r\n'.encode()
    req = Request(base + '/asr/recognize', body, {'Content-Type': 'multipart/form-data; boundary=' + boundary})
    text = response(req, 30).get('text')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('ASR response has no text')
    return text.strip()


class WavRecognizer(SpeechRecognizer):
    def __init__(self, base):
        self.base = base
        self.lines = KeyboardRecognizer()
        self.results = queue.Queue()
        self.pending = False
        self.keyboard_only = False

    def startCapture(self):
        self.lines.startCapture()

    def stopCapture(self):
        self.lines.stopCapture()

    def askYesNo(self, prompt, timeout=30):
        return self.lines.askYesNo(prompt, timeout)

    @property
    def atEof(self):
        return not self.pending and self.lines.atEof

    def _upload(self, path):
        result = None
        try:
            result = transcribe(self.base, path)
        except (OSError, http.client.HTTPException) as exc:
            self.keyboard_only = True
            log.warning('ASR 请求失败，未下发任务；后续回落键盘输入：%s', exc)
        except ValueError as exc:
            log.warning('WAV 识别失败，未下发任务：%s', exc)
        finally:
            self.results.put(result)

    def recognize(self, timeout=0.2):
        if not self.pending:
            if self.keyboard_only:
                return self.lines.recognize(timeout)
            path = self.lines.recognize(timeout)
            if path is None:
                return None
            self.pending = True
            threading.Thread(target=self._upload, args=(path,), daemon=True).start()
            return None
        try:
            text = self.results.get(timeout=timeout)
        except queue.Empty:
            return None
        self.pending = False
        return text


class MicRecognizer(SpeechRecognizer):
    """按回车录制 3 秒 → 上传 ASR → 返回识别原文（清洗由 station 负责）。"""

    def __init__(self, base, duration=3.0):
        self.base = base
        self.duration = duration
        self.lines = KeyboardRecognizer(blank_token=True)
        self.results = queue.Queue()
        self.pending = False
        self.keyboard_only = False

    def startCapture(self):
        self.lines.startCapture()

    def stopCapture(self):
        self.lines.stopCapture()

    def askYesNo(self, prompt, timeout=30):
        return self.lines.askYesNo(prompt, timeout)

    @property
    def atEof(self):
        return not self.pending and self.lines.atEof

    def recognize(self, timeout=0.2):
        if self.pending:
            try:
                text = self.results.get(timeout=timeout)
            except queue.Empty:
                return None
            self.pending = False
            return text

        item = self.lines.read_item(timeout)
        if item is None:
            return None
        if item is BLANK_LINE:
            if not self.keyboard_only:
                self.pending = True
                threading.Thread(target=self._record_and_upload, daemon=True).start()
            return None
        # 非空文本：键盘兜底（录音失败后 / 直接键入指令）
        return item

    def _record_and_upload(self):
        try:
            path = record_wav(self.duration)
        except MicRecordError as exc:
            self.keyboard_only = True
            log.warning('%s；后续回落键盘输入', exc)
            print('无法录音：%s（此后请用键盘输入指令）' % exc)
            self.results.put(None)
            return
        print('录音 %.1fs → 识别中…' % self.duration)
        result = None
        try:
            result = transcribe(self.base, str(path))
        except (OSError, http.client.HTTPException) as exc:
            self.keyboard_only = True
            log.warning('ASR 请求失败，未下发任务；后续回落键盘输入：%s', exc)
        except ValueError as exc:
            log.warning('WAV 识别失败，未下发任务：%s', exc)
        finally:
            self.results.put(result)
