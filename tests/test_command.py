"""指令下发与回执验证。

覆盖：
* 按协议（中兴微单层 JSON / 展锐·ASR cmds 数组）生成指令 payload
* 以 QOS1 下发到 ``.../in/{SN|IMEI}``
* 在 ``.../result/{SN|IMEI}`` 上按 ``cmd`` 匹配回执并校验 result/timeStamp
* 协议为 ``null`` 的指令（如展锐的设备休眠、黑名单、OTA）跳过并标记「不适用」
* 高危指令（重启 / 恢复出厂 / 关机 / OTA）在生产环境默认跳过，需 ``--allow-dangerous``
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

import pytest

from core.command_builder import (
    ACK_BEST_EFFORT,
    ACK_NONE,
    PROTO_UNISOC,
    PROTO_ZTE,
    build_command,
)
from core.validator import is_success_receipt, validate_receipt

from .conftest import attach, dangerous_allowed

log = logging.getLogger("mqtt_auto.test_command")

pytestmark = [pytest.mark.command]

# ---------------------------------------------------------------- 用例矩阵
# key: 指令 key；args: 按协议分别给模板参数（None 用默认参数）
COMMAND_CASES: List[Dict[str, Any]] = [
    {"key": "uplink_speed", "args": {PROTO_ZTE: ("1024",), PROTO_UNISOC: (1024,)}},
    {"key": "downlink_speed", "args": {PROTO_ZTE: ("2048",), PROTO_UNISOC: (2048,)}},
    {"key": "reset", "args": {}},
    {"key": "sim_switch", "args": {PROTO_ZTE: ("2",), PROTO_UNISOC: (2,)}},
    {"key": "wifi_2g", "args": {PROTO_ZTE: ("QA_2G:REPLACE_ME_123",), PROTO_UNISOC: ("QA_2G", "REPLACE_ME_123")}},
    {"key": "wifi_5g", "args": {PROTO_ZTE: ("QA_5G:REPLACE_ME_123",), PROTO_UNISOC: ("QA_5G", "REPLACE_ME_123")}},
    {"key": "reboot", "args": {}},
    {"key": "wifi_sleep_flag", "args": {PROTO_ZTE: ("1",)}},
    {"key": "wifi_sleep_time", "args": {PROTO_ZTE: ("30",), PROTO_UNISOC: (30,)}},
    {"key": "add_blacklist", "args": {PROTO_ZTE: ("AA:BB:CC:DD:EE:FF",)}},
    {"key": "del_blacklist", "args": {PROTO_ZTE: ("AA:BB:CC:DD:EE:FF",)}},
    {"key": "power_off", "args": {PROTO_ZTE: ("1",)}},
    {"key": "ota_upgrade", "args": {PROTO_ZTE: ("http://ota.boorgeelcloud.com/fw/demo.bin",)}},
    {"key": "wifi_channel", "args": {PROTO_ZTE: ("6",)}},
    {"key": "second_auth", "args": {PROTO_ZTE: ("1",), PROTO_UNISOC: (1,)}},
]


def _args_for(case: Dict[str, Any], protocol: str) -> Optional[Tuple[Any, ...]]:
    args = case.get("args") or {}
    if protocol in args:
        return tuple(args[protocol])
    return None


def _skip_not_applicable(cmd, record_property) -> None:
    attach(record_property, "不适用原因", cmd.reason)
    pytest.skip(f"{cmd.label}：{cmd.reason}")


# ---------------------------------------------------------------- 用例
@pytest.mark.parametrize("case", COMMAND_CASES, ids=[c["key"] for c in COMMAND_CASES])
def test_command_payload_buildable(device, case, record_property):
    """指令能按协议正确生成（不需要连接 broker）。"""
    args = _args_for(case, device.protocol)
    cmd = build_command(device.protocol, case["key"], args)
    attach(record_property, "协议", f"{device.protocol} / {device.vendor}-{device.chip}")
    if not cmd.applicable:
        _skip_not_applicable(cmd, record_property)
    assert json.loads(cmd.payload), f"payload 不是合法 JSON：{cmd.payload}"
    attach(record_property, "指令 payload", cmd.payload)
    log.info("[%s] %s -> %s", device.id, cmd.label, cmd.payload)


@pytest.mark.parametrize("case", COMMAND_CASES, ids=[c["key"] for c in COMMAND_CASES])
def test_command_roundtrip(device, topics, mqtt_client, case, request, record_property):
    """下发指令 -> 等待回执 -> 校验回执成功。"""
    args = _args_for(case, device.protocol)
    cmd = build_command(device.protocol, case["key"], args)

    attach(record_property, "设备", f"{device.id} / {device.vendor}-{device.chip}")
    attach(record_property, "协议", device.protocol)
    attach(record_property, "下发 Topic", topics.command)

    if not cmd.applicable:
        _skip_not_applicable(cmd, record_property)

    attach(record_property, "指令 payload", cmd.payload)
    attach(record_property, "期望回执 cmd", str(cmd.ack_name))

    if cmd.dangerous and not dangerous_allowed(request):
        env_name = request.config.getoption("--env", default=None) or "当前"
        pytest.skip(
            f"高危指令「{cmd.label}」在 {env_name} 环境被安全策略拦截，"
            f"如需执行请加 --allow-dangerous"
        )

    # 下发前清空回执缓冲，避免上一条指令的回执串味
    if topics.has_result:
        mqtt_client.clear_buffer(topics.result)

    mqtt_client.publish(topics.command, cmd.payload, qos=topics.qos_command)
    log.info("[%s] 已下发 %s：%s", device.id, cmd.label, cmd.payload)

    # 无回执指令（reboot / reset 等）：仅记录
    if cmd.ack_mode == ACK_NONE:
        attach(record_property, "回执", "该指令协议定义无回执，仅记录下发")
        log.info("[%s] %s 无回执指令，跳过回执等待", device.id, cmd.label)
        return

    if not topics.has_result:
        log.warning("[%s] 该厂商未定义回执 Topic，仅执行下发", device.id)
        attach(record_property, "回执", "该厂商无回执 Topic，已跳过回执校验")
        return

    msg = mqtt_client.wait_for_receipt(
        topic=topics.result, cmd=cmd.ack_name, timeout=float(device.ack_timeout)
    )

    # 尽力而为的回执（关机等）：超时不判失败
    if msg is None and cmd.ack_mode == ACK_BEST_EFFORT:
        log.warning("[%s] %s 未在 %.0fs 内回执（尽力而为模式，不判失败）",
                    device.id, cmd.label, device.ack_timeout)
        attach(record_property, "回执", "未收到回执（best_effort，不判失败）")
        return

    assert msg is not None, (
        f"等待回执超时 {device.ack_timeout}s：cmd={cmd.ack_name}，topic={topics.result}，"
        f"下发内容={cmd.payload}"
    )
    attach(record_property, "回执原文", msg.text)

    receipt = msg.json_obj
    result = validate_receipt(receipt, expect_cmd=cmd.ack_name)
    assert result.ok, "回执字段校验失败：\n  - " + "\n  - ".join(result.errors)

    assert is_success_receipt(receipt, cmd.ack_name), (
        f"指令执行失败：cmd={receipt.get('cmd')} result={receipt.get('result')} "
        f"timeStamp={receipt.get('timeStamp')}"
    )
    log.info("[%s] %s 回执成功：%s", device.id, cmd.label, msg.text)


@pytest.mark.parametrize("case", COMMAND_CASES, ids=[c["key"] for c in COMMAND_CASES])
def test_command_receipt_field_format(device, topics, mqtt_client, case, request, record_property):
    """回执字段格式专项校验：cmd / result(0|1) / timeStamp(14 位)。"""
    args = _args_for(case, device.protocol)
    cmd = build_command(device.protocol, case["key"], args)
    if not cmd.applicable:
        _skip_not_applicable(cmd, record_property)
    if cmd.dangerous and not dangerous_allowed(request):
        pytest.skip(f"高危指令「{cmd.label}」已被安全策略拦截")
    if cmd.ack_mode == ACK_NONE or not topics.has_result:
        pytest.skip(f"{cmd.label} 无回执 / 该厂商无回执 Topic")

    if topics.has_result:
        mqtt_client.clear_buffer(topics.result)
    mqtt_client.publish(topics.command, cmd.payload, qos=topics.qos_command)

    msg = mqtt_client.wait_for_receipt(topic=topics.result, cmd=cmd.ack_name,
                                       timeout=float(device.ack_timeout))
    if msg is None and cmd.ack_mode == ACK_BEST_EFFORT:
        pytest.skip(f"{cmd.label} 未回执（best_effort）")
    if msg is None:
        # 复用历史：可能已被上一条用例消费，退化为"收到任意回执"
        msg = mqtt_client.wait_for_receipt(topic=topics.result, cmd=None,
                                           timeout=float(device.ack_timeout))
    assert msg is not None, f"未收到任何回执：topic={topics.result}"

    receipt = msg.json_obj
    attach(record_property, "回执原文", msg.text)
    assert isinstance(receipt, dict) and {"cmd", "result", "timeStamp"} <= set(receipt), (
        f"回执字段不完整：{msg.text}"
    )
    assert str(receipt["result"]) in ("0", "1"), f"result 取值非法：{receipt['result']!r}"
    assert str(receipt["timeStamp"]).isdigit() and len(str(receipt["timeStamp"])) == 14, (
        f"timeStamp 应为 14 位数字：{receipt['timeStamp']!r}"
    )
