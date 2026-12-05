"""数据模型与信封测试：参数校验、JSON 往返、NDJSON 拆包。"""

import json
import unittest

from ground_station.comm import LineBuffer
from ground_station.models import (
    InvalidParams,
    Message,
    MissionTask,
    MsgType,
    TaskType,
    UnsupportedTaskType,
)


def make_task(task_type, params, task_id=1001):
    return MissionTask(task_id=task_id, task_type=task_type, params=params).with_defaults()


class TestMissionTaskValidation(unittest.TestCase):
    def test_takeoff_height_out_of_range_rejected(self):
        task = make_task(TaskType.TAKEOFF, {"height_m": 3.5})
        ok, reason = task.validate()
        self.assertFalse(ok)
        self.assertIn("height_m", reason)
        self.assertFalse(task.isValid())

    def test_valid_tasks_and_land_defaults(self):
        takeoff = make_task(TaskType.TAKEOFF, {"height_m": 1.2})
        self.assertTrue(takeoff.isValid())

        land = make_task(TaskType.LAND, {"marker_id": 7})
        self.assertTrue(land.isValid())
        self.assertAlmostEqual(land.params["max_descent_mps"], 0.3)

        follow = MissionTask(task_id=1005, task_type=TaskType.FOLLOW, params={}).with_defaults()
        self.assertTrue(follow.isValid())
        self.assertAlmostEqual(follow.params["follow_distance_m"], 1.5)

    def test_turn_and_marker_bounds(self):
        self.assertFalse(make_task(TaskType.TURN, {"angle_deg": 181}).isValid())
        self.assertFalse(make_task(TaskType.LAND, {"marker_id": 0}).isValid())
        self.assertFalse(make_task(TaskType.BACK, {"distance_m": 0.1}).isValid())

    def test_from_payload_rejects_unknown_type_and_bad_params(self):
        with self.assertRaises(UnsupportedTaskType):
            MissionTask.from_payload(1001, {"task_type": "HOVER", "params": {}})
        with self.assertRaises(InvalidParams):
            MissionTask.from_payload(1002, {"task_type": "TAKEOFF", "params": {"height_m": 9}})


class TestMessageEnvelope(unittest.TestCase):
    def test_roundtrip(self):
        message = Message.build(
            MsgType.TASK,
            task_id=1001,
            seq=1,
            payload={"task_type": "TAKEOFF", "params": {"height_m": 1.2}},
        )
        decoded = Message.decode(message.encode())
        self.assertEqual(decoded.to_dict(), message.to_dict())
        self.assertEqual(decoded.protocol_version, "1.0")

    def test_line_buffer_handles_partial_and_sticky_packets(self):
        first = Message.build("ack", 1001, 1, {"accepted": True, "code": 0}).encode()
        second = Message.build("status", 1001, 2, {"state": 2}).encode()
        stream = first + second

        buffer = LineBuffer()
        self.assertEqual(buffer.feed(stream[:10]), [])
        lines = buffer.feed(stream[10:])
        self.assertEqual(len(lines), 2)
        self.assertEqual(Message.decode(lines[0]).msg_type, "ack")
        self.assertEqual(Message.decode(lines[1]).payload["state"], 2)

        # 单行 JSON 不允许换行美化
        self.assertEqual(json.loads(first.decode("utf-8"))["protocol_version"], "1.0")


if __name__ == "__main__":
    unittest.main()
