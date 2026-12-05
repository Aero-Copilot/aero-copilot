"""通信链路测试：ack 成功、超时重发复用 seq、3 s 断链判定思路。"""

import socket
import threading
import time
import unittest

from ground_station.comm import CommLink, LineBuffer
from ground_station.models import Message, MissionTask, TaskType


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def make_takeoff():
    return MissionTask(
        task_id=1001,
        task_type=TaskType.TAKEOFF,
        params={"height_m": 1.2},
        confirmed=True,
    )


class TestCommLink(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.comm = CommLink(
            host="127.0.0.1",
            port=self.port,
            ack_timeout=0.05,
            max_retries=3,
            heartbeat_interval=10.0,
            link_timeout=3.0,
        )
        self.comm.start()
        self.received = []
        self.threads = []

    def tearDown(self):
        self.comm.stop()
        for thread in self.threads:
            thread.join(timeout=2.0)

    def _start_client(self, on_message):
        def run():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            sock.settimeout(1.0)
            buffer = LineBuffer()
            try:
                while len(self.received) < 10:
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    for line in buffer.feed(chunk):
                        message = Message.decode(line)
                        self.received.append(message)
                        on_message(sock, message)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        self.assertTrue(wait_until(self.comm.isLinkUp), "机载端未在超时内连接")

    def test_ack_success(self):
        def reply(sock, message):
            if message.msg_type == "task":
                ack = Message.build("ack", message.task_id, message.seq, {"accepted": True, "code": 0})
                sock.sendall(ack.encode())

        self._start_client(reply)
        result = self.comm.sendTask(make_takeoff())
        self.assertTrue(result.acked)
        self.assertTrue(result.accepted)
        self.assertEqual(result.code, 0)
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0].payload["params"]["height_m"], 1.2)

    def test_ack_timeout_retransmits_same_seq(self):
        self._start_client(lambda sock, message: None)
        started = time.time()
        result = self.comm.sendTask(make_takeoff())
        elapsed = time.time() - started

        self.assertFalse(result.acked)
        self.assertEqual(result.reason, "ack timeout")
        self.assertGreaterEqual(elapsed, 0.05 * 4 - 0.02)
        # 原始 1 次 + 重发 3 次，seq 必须完全相同
        self.assertTrue(wait_until(lambda: len(self.received) >= 4, timeout=1.0))
        self.assertEqual(len(self.received), 4)
        self.assertEqual({message.seq for message in self.received}, {1})
        self.assertEqual({message.task_id for message in self.received}, {1001})

    def test_send_without_client_fails_fast(self):
        result = self.comm.sendTask(make_takeoff())
        self.assertFalse(result.acked)
        self.assertEqual(result.reason, "link down")

    def test_heartbeat_contains_ground_state_name(self):
        heartbeats = []

        def collect(sock, message):
            if message.msg_type == "heartbeat":
                heartbeats.append(message)

        self.comm.local_state = "ARMED"
        self._start_client(collect)
        self.comm.sendHeartbeat()
        self.assertTrue(wait_until(lambda: bool(heartbeats), timeout=1.0))
        self.assertEqual(heartbeats[0].payload["state"], "ARMED")
        self.assertEqual(heartbeats[0].protocol_version, "1.0")


    def test_link_timeout_marks_down_after_silence(self):
        port = free_port()
        comm = CommLink(
            host="127.0.0.1",
            port=port,
            heartbeat_interval=10.0,
            link_timeout=0.2,
        )
        events = []
        comm.on_link_change = events.append
        comm.start()
        sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.assertTrue(wait_until(lambda: comm.isLinkUp(), timeout=1.0))
        self.assertTrue(wait_until(lambda: False in events, timeout=2.0))
        self.assertFalse(comm.isLinkUp())
        sock.close()
        comm.stop()


if __name__ == "__main__":
    unittest.main()
