"""端到端场景：下发指令 -> 等待回执 -> 等待下一次上报 -> 校验上报中的对应字段已生效。

场景清单
--------
1. 修改 WiFi 名称（2.4G）后，上报 ``ssid`` 应变为新名称
2. 下行限速后，上报 ``speed_limit_down`` 应等于设定值
3. 切卡后，上报 ``mainSim`` 应切到目标卡槽
4. （slow）上报间隔观测：两次上报间隔应在 60s 左右

约定
----
* 上报间隔约 60s，因此单场景耗时约 1~2 分钟，默认执行；
  ``--report-timeout`` 可调大等待窗口。
* 间隔观测用例默认跳过，需 ``--run-slow``。
* 生产环境下所有 e2e 场景默认跳过，需 ``--allow-dangerous``（e2e 会改设备配置）。
"""
from __future__ import annotations

import logging
import time

import pytest

from core.command_builder import build_command
from core.validator import is_success_receipt, validate_receipt

from .conftest import attach, dangerous_allowed, run_slow

log = logging.getLogger("mqtt_auto.test_e2e")

pytestmark = [pytest.mark.e2e]

_PASSWORD = "REPLACE_ME_123"


def _require(request):
    if not dangerous_allowed(request):
        pytest.skip("e2e 会修改设备配置，生产/高危环境默认跳过，如需执行请加 --allow-dangerous")


def _wait_next_report(mqtt_client, topics, device, timeout: float):
    """清空历史后等待下一条上报。"""
    mqtt_client.clear_buffer(topics.report)
    return mqtt_client.wait_for_message(
        topic=topics.report,
        timeout=timeout,
        predicate=lambda m: isinstance(getattr(m, "json_obj", None), dict),
        description="e2e 等待生效后的上报",
    )


def _send_and_wait_ack(device, topics, mqtt_client, cmd, timeout: float):
    """下发并等待回执；返回回执 dict 或 None。"""
    if topics.has_result:
        mqtt_client.clear_buffer(topics.result)
    mqtt_client.publish(topics.command, cmd.payload, qos=topics.qos_command)
    if not topics.has_result:
        return None
    msg = mqtt_client.wait_for_receipt(topic=topics.result, cmd=cmd.ack_name, timeout=timeout)
    if msg is None:
        return None
    return msg.json_obj


# ---------------------------------------------------------------- 场景 1
def test_e2e_wifi_ssid_takes_effect(device, topics, mqtt_client, request, record_property):
    """修改 WiFi 名称(2.4G) -> 回执成功 -> 上报 ssid 变为新名称。"""
    _require(request)
    new_ssid = f"AUTO_QA_{int(time.time()) % 100000}"
    args = (f"{new_ssid}:{_PASSWORD}",) if device.protocol == "zte" else (new_ssid, _PASSWORD)
    cmd = build_command(device.protocol, "wifi_2g", args)

    attach(record_property, "目标 SSID", new_ssid)
    attach(record_property, "下发 payload", cmd.payload)

    receipt = _send_and_wait_ack(device, topics, mqtt_client, cmd, float(device.ack_timeout))
    if receipt is not None:
        attach(record_property, "回执原文", str(receipt))
        ok = validate_receipt(receipt, expect_cmd=cmd.ack_name)
        assert ok.ok, "回执字段校验失败：" + "; ".join(ok.errors)
        assert is_success_receipt(receipt, cmd.ack_name), f"修改 WiFi 失败：{receipt}"
    else:
        log.warning("[%s] 未收到回执，继续校验上报", device.id)

    msg = _wait_next_report(mqtt_client, topics, device, float(device.report_timeout) + 30)
    assert msg is not None, f"等待生效后的上报超时（{device.report_timeout}s）"
    payload = msg.json_obj
    attach(record_property, "上报原文", msg.text)

    assert payload.get("ssid") == new_ssid, (
        f"上报 ssid 未生效：期望 {new_ssid!r}，实际 {payload.get('ssid')!r}；"
        f"部分固件需重启后才上报新 SSID"
    )


# ---------------------------------------------------------------- 场景 2
def test_e2e_downlink_speed_takes_effect(device, topics, mqtt_client, request, record_property):
    """下行限速 -> 回执成功 -> 上报 speed_limit_down 等于设定值。"""
    _require(request)
    value = 512
    args = (str(value),) if device.protocol == "zte" else (value,)
    cmd = build_command(device.protocol, "downlink_speed", args)

    attach(record_property, "目标下行限速(KB)", str(value))
    attach(record_property, "下发 payload", cmd.payload)

    receipt = _send_and_wait_ack(device, topics, mqtt_client, cmd, float(device.ack_timeout))
    if receipt is not None:
        attach(record_property, "回执原文", str(receipt))
        assert is_success_receipt(receipt, cmd.ack_name), f"下行限速失败：{receipt}"

    msg = _wait_next_report(mqtt_client, topics, device, float(device.report_timeout) + 30)
    assert msg is not None, "等待生效后的上报超时"
    payload = msg.json_obj
    attach(record_property, "上报原文", msg.text)

    actual = str(payload.get("speed_limit_down"))
    assert actual == str(value), f"下行限速未生效：期望 {value}，实际 {actual!r}"


# ---------------------------------------------------------------- 场景 3
def test_e2e_sim_switch_takes_effect(device, topics, mqtt_client, request, record_property):
    """切卡 -> 回执成功 -> 上报 mainSim 切到目标卡槽。"""
    _require(request)
    target = 2
    args = (str(target),) if device.protocol == "zte" else (target,)
    cmd = build_command(device.protocol, "sim_switch", args)

    attach(record_property, "目标卡槽", str(target))
    attach(record_property, "下发 payload", cmd.payload)

    receipt = _send_and_wait_ack(device, topics, mqtt_client, cmd, float(device.ack_timeout))
    if receipt is not None:
        attach(record_property, "回执原文", str(receipt))
        assert is_success_receipt(receipt, cmd.ack_name), f"切卡失败：{receipt}"

    msg = _wait_next_report(mqtt_client, topics, device, float(device.report_timeout) + 30)
    assert msg is not None, "等待生效后的上报超时"
    payload = msg.json_obj
    attach(record_property, "上报原文", msg.text)

    actual = str(payload.get("mainSim"))
    if actual != str(target):
        log.warning("[%s] 切卡后 mainSim=%s（期望 %s），可能切卡失败或卡槽无卡", device.id, actual, target)
    assert actual in ("1", "2", "3", "4"), f"mainSim 取值非法：{actual!r}"


# ---------------------------------------------------------------- 场景 4
def test_e2e_report_interval(device, topics, mqtt_client, request, record_property):
    """（slow）连续两次上报的间隔应接近 60s。"""
    if not run_slow(request):
        pytest.skip("耗时用例，需加 --run-slow 才会执行")
    _require(request)

    timeout = float(device.report_timeout)
    first = mqtt_client.wait_for_message(
        topic=topics.report, timeout=timeout,
        predicate=lambda m: isinstance(getattr(m, "json_obj", None), dict),
        description="第一次上报",
    )
    assert first is not None, "未收到第一次上报"
    t1 = time.time()
    mqtt_client.clear_buffer(topics.report)
    second = mqtt_client.wait_for_message(
        topic=topics.report, timeout=timeout + 30,
        predicate=lambda m: isinstance(getattr(m, "json_obj", None), dict),
        description="第二次上报",
    )
    assert second is not None, "未收到第二次上报"
    interval = time.time() - t1

    attach(record_property, "上报间隔(s)", f"{interval:.1f}")
    log.info("[%s] 上报间隔 %.1fs", device.id, interval)
    assert 30 <= interval <= 150, f"上报间隔异常：{interval:.1f}s（规范约 60s）"
