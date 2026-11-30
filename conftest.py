"""根目录 conftest：注册命令行参数（放在根目录保证任何 pytest 版本都能作为 initial conftest 加载）。

命令行参数
----------
``--env test|stag|prod``     指定环境（默认取 env.yaml 的 default_env 或环境变量 MQTT_ENV）
``--device id1,id2``         只跑指定设备
``--vendor 云卡,拓昌``        只跑指定厂商
``--protocol zte,unisoc``    只跑指定协议
``--report-timeout 90``      覆盖等待上报超时(s)
``--ack-timeout 30``         覆盖等待回执超时(s)
``--allow-dangerous``        允许在高危环境（生产）执行重启/恢复出厂/关机/OTA
``--run-slow``               执行耗时用例（如上报间隔观测）
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_addoption(parser):
    group = parser.getgroup("mqtt", "MQTT 自动化测试")
    group.addoption("--env", action="store", default=None, help="环境名：test / stag / prod")
    group.addoption("--device", action="store", default=None, help="只跑指定设备 id（逗号分隔）")
    group.addoption("--vendor", action="store", default=None, help="只跑指定厂商（逗号分隔）")
    group.addoption("--protocol", action="store", default=None, help="只跑指定协议 zte / unisoc")
    group.addoption("--report-timeout", action="store", type=float, default=None, help="等待上报超时(s)")
    group.addoption("--ack-timeout", action="store", type=float, default=None, help="等待回执超时(s)")
    group.addoption("--allow-dangerous", action="store_true", default=False, help="允许执行高危指令")
    group.addoption("--run-slow", action="store_true", default=False, help="执行耗时用例")
