# =====================================================================
# 文件标注（新增注释块）
# 职责：验证 SenseVoice 标记清洗：标记在开头 / 标记夹在中间 / 无标记，
#     以及地面站 handleText 用干净文本解析、日志与 source_text 保留原文。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.text_clean.clean_sensevoice、ground_station.station.GroundStation。
# 接口契约：§9-Q1（识别后、解析前本地清洗，日志与 source_text 保留原始串）。
# 对外接口：无（测试类 TestCleanSensevoice / TestHandleTextClean）。
# =====================================================================
"""标记清洗测试：开头/中间/无标记三种情况，及 source_text 保留原文。"""

import unittest

from ground_station.text_clean import clean_sensevoice


class TestCleanSensevoice(unittest.TestCase):
    def test_tags_at_beginning(self):
        raw = "<|zh|><|NEUTRAL|><|Speech|><|woitn|>右转九十度"
        self.assertEqual(clean_sensevoice(raw), "右转九十度")

    def test_tags_in_middle(self):
        raw = "右转<|zh|>九十度"
        self.assertEqual(clean_sensevoice(raw), "右转九十度")

    def test_no_tags(self):
        raw = "右转九十度"
        self.assertEqual(clean_sensevoice(raw), "右转九十度")

    def test_none_and_blank(self):
        self.assertEqual(clean_sensevoice(None), "")
        self.assertEqual(clean_sensevoice("   "), "")


class TestHandleTextClean(unittest.TestCase):
    """地面站在识别文本带标记时也能正确解析，且 source_text 保留原文。"""

    def test_handle_text_strips_tags_but_keeps_source_text(self):
        from ground_station.comm import TaskDispatchResult
        from ground_station.parser import CommandParser
        from ground_station.station import GroundStation
        from ground_station.models import TaskType

        class FakeComm:
            def __init__(self):
                self.sent = []
                self.on_status = None
                self.on_heartbeat = None
                self.on_link_change = None
                self.local_state = "IDLE"

            def sendTask(self, task):
                self.sent.append(task)
                return TaskDispatchResult(seq=1, acked=True, accepted=True, code=0, reason="")

            def isLinkUp(self):
                return True

        class FakeVoice:
            def __init__(self):
                self.spoken = []
                self.at_eof = False

            def speak(self, text, block=False):
                self.spoken.append(text)

            def ask_confirmation(self, prompt):
                return True

            def startCapture(self):
                pass

            def stopCapture(self):
                pass

            def recognize(self, timeout=0.2):
                return None

        comm = FakeComm()
        voice = FakeVoice()
        station = GroundStation(comm, voice, CommandParser(), auto_confirm=True)
        raw = "<|zh|><|NEUTRAL|><|Speech|><|woitn|>右转九十度"
        station.handleText(raw)

        self.assertEqual(len(comm.sent), 1)
        task = comm.sent[0]
        self.assertEqual(task.task_type, TaskType.TURN)
        self.assertAlmostEqual(task.params["angle_deg"], 90.0)
        # source_text 保留原始识别串（含标记）
        self.assertEqual(task.source_text, raw)


if __name__ == "__main__":
    unittest.main()
