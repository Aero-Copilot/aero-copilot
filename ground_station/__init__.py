"""地面子系统（Ground Station）。

对齐「11-地面与机载接口契约-20261204.md」v1.0。
仅使用 Python 标准库，无板子、无机载端时可用 mock 演示。
"""

from .models import (
    PROTOCOL_VERSION,
    AckCode,
    ErrorCode,
    GroundState,
    LandingPhase,
    Message,
    MissionTask,
    Pose,
    TaskState,
    TaskType,
)

__version__ = "0.1.0"

__all__ = [
    "PROTOCOL_VERSION",
    "AckCode",
    "ErrorCode",
    "GroundState",
    "LandingPhase",
    "Message",
    "MissionTask",
    "Pose",
    "TaskState",
    "TaskType",
]
