"""命令行入口：python3 -m ground_station [--mock] [--keyboard]"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from typing import Optional, Sequence

from .comm import CommLink
from .mock_onboard import MockOnboard
from .parser import CommandParser
from .station import GroundStation
from .voice import TextToSpeech, VoiceManager, build_default_recognizer


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ground_station",
        description="无人机地面子系统骨架（协议 1.0，无第三方依赖）",
    )
    parser.add_argument("--host", default="0.0.0.0", help="TCP 监听地址，默认 0.0.0.0")
    parser.add_argument("--port", type=int, default=9527, help="TCP 端口，默认 9527")
    parser.add_argument("--mock", action="store_true", help="同时启动假机载端（本机演示）")
    parser.add_argument(
        "--keyboard",
        action="store_true",
        help="用键盘输入模拟语音识别（无 macOS 原生识别时自动降级）",
    )
    parser.add_argument("--scale", type=float, default=0.15, help="mock 任务时长缩放，默认 0.15")
    parser.add_argument("--no-tts", action="store_true", help="关闭 say 播报（只打日志）")
    parser.add_argument("--auto-confirm", action="store_true", help="跳过二次确认（演示用）")
    parser.add_argument(
        "--exit-on-eof",
        action="store_true",
        help="stdin 结束且无任务时退出（脚本化自测用）",
    )
    parser.add_argument("--verbose", action="store_true", help="DEBUG 日志")
    return parser


def wait_for_link(comm: CommLink, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if comm.isLinkUp():
            return True
        time.sleep(0.02)
    return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    tts = TextToSpeech(enabled=not args.no_tts)
    recognizer = build_default_recognizer(prefer_keyboard=args.keyboard)
    voice = VoiceManager(recognizer, tts)
    command_parser = CommandParser(requireConfirmation=not args.auto_confirm)

    comm = CommLink(host=args.host, port=args.port)
    try:
        comm.start()
    except OSError as exc:
        logging.error("无法监听 %s:%d：%s（端口被占用？）", args.host, args.port, exc)
        return 1

    mock: Optional[MockOnboard] = None
    if args.mock:
        connect_host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
        mock = MockOnboard(host=connect_host, port=args.port, time_scale=args.scale)
        mock.start()

    station = GroundStation(
        comm,
        voice,
        command_parser,
        auto_confirm=args.auto_confirm,
        exit_on_eof=args.exit_on_eof,
    )

    print("=" * 66)
    print(" 地面子系统 GroundStation v0.1 · 协议 1.0 · 仅标准库")
    print(
        " 监听 %s:%d | mock=%s | 输入=%s | TTS=%s"
        % (
            args.host,
            args.port,
            "ON" if args.mock else "OFF",
            type(recognizer).__name__,
            "ON" if tts.enabled else "OFF",
        )
    )
    print(" 示例：起飞一米二 / 右转90度 / 后退三米 / 跟着我 / 降落到七号码")
    print(" Ctrl-C 退出")
    print("=" * 66)
    sys.stdout.flush()

    if mock is not None and not wait_for_link(comm, timeout=3.0):
        logging.warning("mock 机载端 3 s 内未连上，继续运行（首条指令可能失败）")

    exit_code = 0
    try:
        station.runEventLoop()
    except KeyboardInterrupt:
        print("\n收到 Ctrl-C，退出")
    except Exception:
        logging.exception("事件循环异常退出")
        exit_code = 1
    finally:
        station.stop()
        if mock is not None:
            mock.stop()
        comm.stop()
        station.close()

    task = station.last_task
    if task is not None:
        print(
            "最后任务：task_id=%s %s state=%s params=%s"
            % (task.task_id, task.task_type.value, int(task.state), task.params)
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
