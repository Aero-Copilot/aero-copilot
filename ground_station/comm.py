"""TCP 通信链路：NDJSON 收发、ack 超时重发、1 Hz 心跳、3 s 断链判定。

契约要点（§1、§5）：
- 地面是 server（默认 0.0.0.0:9527），机载是 client
- 一行一条 JSON，按 \\n 切分并保留半包缓冲
- ack 超时 300 ms，同 task_id / 同 seq 重发，最多 3 次
- 任一方向 3 s 无消息 → 地面置 IDLE 并播报断链
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from .models import (
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    Message,
    MissionTask,
    MsgType,
    ProtocolError,
)

logger = logging.getLogger("ground.comm")


class LineBuffer:
    """NDJSON 拆包：处理粘包/半包，保留最后一段不完整数据。"""

    def __init__(self, max_line: int = MAX_LINE_BYTES) -> None:
        self._buffer = bytearray()
        self.max_line = max_line

    def feed(self, chunk: bytes) -> List[bytes]:
        self._buffer.extend(chunk)
        lines: List[bytes] = []
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                if len(self._buffer) > self.max_line:
                    logger.warning("单行超过 %d 字节，丢弃缓冲", self.max_line)
                    self._buffer.clear()
                break
            line = bytes(self._buffer[:index]).strip(b"\r")
            del self._buffer[: index + 1]
            if line:
                lines.append(line)
        return lines


@dataclass
class TaskDispatchResult:
    seq: int
    acked: bool
    accepted: bool
    code: Optional[int]
    reason: str

    @property
    def ok(self) -> bool:
        return self.acked and self.accepted and self.code in (0, None)


class _PendingAck:
    __slots__ = ("event", "accepted", "code", "reason")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.accepted = False
        self.code: Optional[int] = None
        self.reason = ""


class CommLink:
    """地面侧通信链路。回调都在后台线程触发，业务侧应只做入队。"""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 9527,
        ack_timeout: float = 0.3,
        max_retries: int = 3,
        heartbeat_interval: float = 1.0,
        link_timeout: float = 3.0,
        protocol_version: str = PROTOCOL_VERSION,
    ) -> None:
        self.host = host
        self.port = port
        self.ack_timeout = ack_timeout
        self.max_retries = max_retries
        self.heartbeat_interval = heartbeat_interval
        self.link_timeout = link_timeout
        self.protocol_version = protocol_version

        # 业务回调
        self.on_status: Optional[Callable[[Message], None]] = None
        self.on_heartbeat: Optional[Callable[[Message], None]] = None
        self.on_link_change: Optional[Callable[[bool], None]] = None
        self.on_protocol_mismatch: Optional[Callable[[str], None]] = None

        self.local_state = "IDLE"

        self._server: Optional[socket.socket] = None
        self._client: Optional[socket.socket] = None
        self._client_addr: Optional[Tuple[str, int]] = None
        self._client_lock = threading.Lock()
        self._send_lock = threading.Lock()

        self._started = False
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []

        self._pending: Dict[Tuple[int, int], _PendingAck] = {}
        self._pending_lock = threading.Lock()

        self._seq = 0
        self._seq_lock = threading.Lock()
        self._last_task_id = 0

        self._last_rx = 0.0
        self._link_up = False
        self._status_seq: Dict[int, int] = {}

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._started:
            return
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((self.host, self.port))
        except OSError:
            server.close()
            raise
        server.listen(1)
        server.settimeout(0.5)
        self._server = server
        self._started = True
        self._spawn(self._accept_loop, "comm-accept")
        self._spawn(self._heartbeat_loop, "comm-heartbeat")
        self._spawn(self._watchdog_loop, "comm-watchdog")
        logger.info("TCP server 监听 %s:%d（NDJSON，协议 %s）", self.host, self.port, self.protocol_version)

    def stop(self) -> None:
        self._stop.set()
        server = self._server
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        self._close_client()
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._threads.clear()
        self._started = False
        logger.info("CommLink 已停止")

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    # ---------- 连接管理 ----------

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            server = self._server
            if server is None:
                break
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.5)
            with self._client_lock:
                old = self._client
                self._client = conn
                self._client_addr = addr
            if old is not None:
                try:
                    old.close()
                except OSError:
                    pass
                logger.info("新连接替换旧连接：%s", addr)
            else:
                logger.info("机载端已连接：%s", addr)
            self._last_rx = time.monotonic()
            self._set_link_up(True)
            self._spawn(lambda c=conn: self._reader_loop(c), "comm-rx")

    def _reader_loop(self, conn: socket.socket) -> None:
        buffer = LineBuffer()
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                for line in buffer.feed(chunk):
                    self._handle_line(line)
        finally:
            self._drop_client(conn)

    def _drop_client(self, conn: socket.socket) -> None:
        with self._client_lock:
            if self._client is not conn:
                return
            self._client = None
            self._client_addr = None
        try:
            conn.close()
        except OSError:
            pass
        logger.warning("机载端连接已断开")
        self._set_link_up(False)

    def _close_client(self) -> None:
        with self._client_lock:
            conn = self._client
            self._client = None
            self._client_addr = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        self._set_link_up(False)

    def _set_link_up(self, up: bool) -> None:
        if self._link_up == up:
            return
        self._link_up = up
        callback = self.on_link_change
        if callback is not None:
            try:
                callback(up)
            except Exception:  # 回调异常不能打断通信线程
                logger.exception("on_link_change 回调异常")

    def isLinkUp(self) -> bool:
        return self._client is not None and self._link_up

    # ---------- 收包 ----------

    def _handle_line(self, line: bytes) -> None:
        try:
            message = Message.decode(line)
        except ProtocolError as exc:
            logger.warning("丢弃非法消息：%s", exc)
            return

        if message.protocol_version.split(".")[0] != self.protocol_version.split(".")[0]:
            logger.error(
                "协议主版本不匹配：收到 %s，本地 %s，拒绝连接",
                message.protocol_version,
                self.protocol_version,
            )
            callback = self.on_protocol_mismatch
            if callback is not None:
                try:
                    callback(message.protocol_version)
                except Exception:
                    logger.exception("on_protocol_mismatch 回调异常")
            with self._client_lock:
                conn = self._client
            if conn is not None:
                self._drop_client(conn)
            return

        self._last_rx = time.monotonic()
        self._set_link_up(True)

        if message.msg_type == MsgType.ACK.value:
            self._handle_ack(message)
        elif message.msg_type == MsgType.STATUS.value:
            self._handle_status(message)
        elif message.msg_type == MsgType.HEARTBEAT.value:
            if self.on_heartbeat is not None:
                try:
                    self.on_heartbeat(message)
                except Exception:
                    logger.exception("on_heartbeat 回调异常")
        else:
            # 契约 §7：未知 msg_type 记日志，不报错
            logger.debug("忽略未知 msg_type=%s", message.msg_type)

    def _handle_ack(self, message: Message) -> None:
        key = (message.task_id, message.seq)
        with self._pending_lock:
            pending = self._pending.get(key)
        if pending is None:
            logger.debug("收到无主 ack：task_id=%s seq=%s", message.task_id, message.seq)
            return
        payload = message.payload
        pending.accepted = bool(payload.get("accepted", False))
        try:
            pending.code = int(payload.get("code", -1))
        except (TypeError, ValueError):
            pending.code = None
        pending.reason = str(payload.get("reason") or "")
        pending.event.set()

    def _handle_status(self, message: Message) -> None:
        last = self._status_seq.get(message.task_id)
        if last is not None and message.seq <= last:
            logger.debug("忽略重复 status：task_id=%s seq=%s", message.task_id, message.seq)
            return
        self._status_seq[message.task_id] = message.seq
        if self.on_status is not None:
            try:
                self.on_status(message)
            except Exception:
                logger.exception("on_status 回调异常")

    # ---------- 发送 ----------

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _send_raw(self, data: bytes) -> bool:
        with self._client_lock:
            conn = self._client
        if conn is None:
            return False
        try:
            with self._send_lock:
                conn.sendall(data)
            return True
        except OSError as exc:
            logger.warning("发送失败：%s", exc)
            self._drop_client(conn)
            return False

    def sendTask(self, task: MissionTask) -> TaskDispatchResult:
        """发送 task 并等待 ack；超时按契约原样重发（同 task_id / 同 seq）。

        返回 acked=False 表示 300 ms × (3 次重发) 均未收到 ack。
        """
        if not self.isLinkUp():
            return TaskDispatchResult(seq=0, acked=False, accepted=False, code=None, reason="link down")

        seq = self._next_seq()
        self._last_task_id = task.task_id
        message = Message.build(
            MsgType.TASK, task.task_id, seq, task.to_payload(), protocol_version=self.protocol_version
        )
        data = message.encode()
        key = (task.task_id, seq)
        pending = _PendingAck()
        with self._pending_lock:
            self._pending[key] = pending
        try:
            for attempt in range(self.max_retries + 1):
                if not self._send_raw(data):
                    return TaskDispatchResult(seq, False, False, None, "send failed")
                if pending.event.wait(self.ack_timeout):
                    return TaskDispatchResult(
                        seq, True, pending.accepted, pending.code, pending.reason
                    )
                logger.warning(
                    "ack 超时（%d/%d）：task_id=%s seq=%s",
                    attempt + 1,
                    self.max_retries + 1,
                    task.task_id,
                    seq,
                )
            return TaskDispatchResult(seq, False, False, None, "ack timeout")
        finally:
            with self._pending_lock:
                self._pending.pop(key, None)

    def sendHeartbeat(self, state: Optional[str] = None) -> bool:
        if not self.isLinkUp():
            return False
        payload = {
            "state": state if state is not None else self.local_state,
            "protocol_version": self.protocol_version,
        }
        # heartbeat 无任务，task_id 填 0（契约未明确，见 README TODO）
        message = Message.build(
            MsgType.HEARTBEAT,
            self._last_task_id or 0,
            self._next_seq(),
            payload,
            protocol_version=self.protocol_version,
        )
        return self._send_raw(message.encode())

    # ---------- 后台线程 ----------

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            if self.isLinkUp():
                self.sendHeartbeat()
            self._stop.wait(self.heartbeat_interval)

    def _watchdog_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(0.5)
            if self._client is None or not self._link_up:
                continue
            silent = time.monotonic() - self._last_rx
            if silent > self.link_timeout:
                logger.warning("链路断开：%.1f s 无任何消息", silent)
                self._set_link_up(False)


def dumps_for_log(message: Message) -> str:
    """日志用：不换行。"""
    return json.dumps(message.to_dict(), ensure_ascii=False, separators=(",", ":"))
