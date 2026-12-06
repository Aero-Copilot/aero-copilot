# =====================================================================
# 文件标注（新增注释块）
# 职责：清洗 SenseVoice 识别结果里的 `<|zh|>`/`<|NEUTRAL|>` 等标记。
# 依赖/被调用：被 ground_station.station.handleText 用于界面/解析/播报；
#     日志与 source_text 字段保留原始识别串，不做清洗。
# 接口契约：§9-Q1（语音文本在识别后、解析前做本地清洗，不改变线上语义）。
# 对外接口：clean_sensevoice()。
# =====================================================================
"""SenseVoice 标记清洗：只去掉标记，用于界面/解析/播报；日志与 source_text 保留原文。"""

from __future__ import annotations

import re

# SenseVoice 的标记形如 <|zh|>、<|NEUTRAL|>、<|Speech|>、<|woitn|>。
_SENSEVOICE_TAG = re.compile(r"<\|\s*[^|>]*\s*\|>")


def clean_sensevoice(text: str) -> str:
    """去掉 SenseVoice 标记并去除首尾空白，返回干净中文文本。

    只影响展示与解析；原始识别串仍由 handleText 记日志并写入 source_text。
    """
    if text is None:
        return ""
    return _SENSEVOICE_TAG.sub("", text).strip()
