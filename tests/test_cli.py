# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证命令行/环境变量网络参数解析：默认 client 连机载热点 10.42.0.1:9527、
#     server 模式默认监听 0.0.0.0、命令行 > 环境变量优先级、非法端口/模式报错。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.__main__.build_arg_parser / resolve_network_config。
# 接口契约：§1（端口 9527）、§9-Q2（机载热点：机载 server、地面 client）。
# 对外接口：无（测试类 TestNetworkConfig）。
# =====================================================================
"""命令行 / 环境变量网络参数测试（默认 client 连机载热点 10.42.0.1:9527）。"""

import io
import os
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from ground_station.__main__ import build_arg_parser, resolve_network_config


def resolve(argv, env=None):
    args = build_arg_parser().parse_args(argv)
    return resolve_network_config(args, env or {})


class TestFollowTimeout(unittest.TestCase):
    def test_precedence(self):
        for argv, env, expected in (
            ([], {}, 15),
            ([], {"GROUND_STATION_FOLLOW_TIMEOUT": "12.5"}, 12.5),
            (["--follow-timeout", "25"], {"GROUND_STATION_FOLLOW_TIMEOUT": "invalid"}, 25),
        ):
            with self.subTest(argv=argv, env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(build_arg_parser().parse_args(argv).follow_timeout, expected)

    def test_invalid_timeout_exits_with_error(self):
        for raw in ("0", "-1", "abc", "inf", "-inf", "nan", ""):
            for argv, env in (([f"--follow-timeout={raw}"], {}),
                              ([], {"GROUND_STATION_FOLLOW_TIMEOUT": raw})):
                with self.subTest(argv=argv, env=env), patch.dict(os.environ, env, clear=True):
                    errors = io.StringIO()
                    with redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
                        build_arg_parser().parse_args(argv)
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn("必须是大于零的有限秒数", errors.getvalue())


class TestNetworkConfig(unittest.TestCase):
    def test_defaults_to_aircraft_hotspot_client(self):
        # 机载 RDK 开热点做 server，地面默认作为 client 连 10.42.0.1:9527。
        self.assertEqual(resolve([]), ("10.42.0.1", 9527, "client"))

    def test_server_mode_defaults_to_listen_all(self):
        self.assertEqual(resolve(["--mode", "server"]), ("0.0.0.0", 9527, "server"))

    def test_env_variables_are_used(self):
        env = {
            "GROUND_STATION_HOST": "192.168.4.20",
            "GROUND_STATION_PORT": "9600",
            "GROUND_STATION_MODE": "server",
        }
        self.assertEqual(resolve([], env), ("192.168.4.20", 9600, "server"))

    def test_cli_overrides_env(self):
        env = {"GROUND_STATION_HOST": "192.168.4.20", "GROUND_STATION_PORT": "9600"}
        self.assertEqual(
            resolve(["--host", "10.0.0.2", "--port", "9700"], env),
            ("10.0.0.2", 9700, "client"),
        )

    def test_client_mode_without_host_uses_default_hotspot(self):
        self.assertEqual(resolve(["--mode", "client"], {}), ("10.42.0.1", 9527, "client"))

    def test_invalid_env_port_and_mode(self):
        with self.assertRaises(ValueError):
            resolve([], {"GROUND_STATION_PORT": "not-a-port"})
        with self.assertRaises(ValueError):
            resolve([], {"GROUND_STATION_MODE": "peer"})
        with self.assertRaises(ValueError):
            resolve(["--port", "70000"], {})


if __name__ == "__main__":
    unittest.main()
