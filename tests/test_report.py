"""设备上报数据检测。

覆盖：
* 能收到上报（QOS2 + 共享订阅）
* 43 个必检字段存在且为字符串
* currentTime / macaddress 正则
* capacity 0~100、connected_num 0~8、wifiStatus 0/1/2、mainSim 1/2/3/4
* connected_info 可解析为 JSON 数组
* 设备标识（SN/IMEI）与配置一致
"""
from __future__ import annotations

import json
import logging

import pytest

from core.validator import REQUIRED_FIELDS, validate_report

log = logging.getLogger("mqtt_auto.test_report")

pytestmark = [pytest.mark.report]


def _pick(errors, *keywords) -> list:
    return [e for e in errors if any(k in e for k in keywords)]


# ---------------------------------------------------------------- 用例
def test_report_received(report_message, device, record_property):
    """订阅共享 Topic 后能收到设备上报。"""
    assert report_message is not None, f"[{device.id}] 未收到上报"
    log.info("[%s] 上报内容：%s", device.id, report_message.text)
    record_property("上报原文", report_message.text)
    assert report_message.topic.endswith(device.identity()), (
        f"上报 topic 与设备标识不匹配：topic={report_message.topic}, {device.identity_type}={device.identity()}"
    )


def test_report_is_json_object(report_payload):
    """上报必须是 JSON 对象。"""
    assert isinstance(report_payload, dict)


def test_report_required_fields(report_payload, device, validation_opts, record_property):
    """必检字段必须存在且为字符串（受 lenient_type / allow_missing 开关影响）。"""
    missing = [f for f in REQUIRED_FIELDS if f not in report_payload]
    not_str = []
    for f in REQUIRED_FIELDS:
        if f not in report_payload:
            continue
        v = report_payload[f]
        if isinstance(v, str):
            continue
        if device.lenient_type and isinstance(v, (int, float)) and not isinstance(v, bool):
            continue
        not_str.append(f"{f}({type(v).__name__})")

    record_property("必检字段数", f"{len(REQUIRED_FIELDS)}")
    if missing:
        record_property("缺失字段", ", ".join(missing))
    if not_str:
        assert False, f"以下字段不是字符串：{not_str}"
    if missing and not device.allow_missing:
        assert False, f"缺少必检字段({len(missing)}/{len(REQUIRED_FIELDS)})：{missing}"
    if missing:
        log.warning("[兼容模式] 缺失字段已降级为告警：%s", missing)


def test_report_format_rules(report_result):
    """currentTime / macaddress / boot_time 格式校验。"""
    errs = _pick(report_result.errors, "currentTime", "macaddress")
    assert not errs, "格式校验失败：\n  - " + "\n  - ".join(errs)
    for warn in _pick(report_result.warnings, "boot_time", "imei"):
        log.warning("[软规则] %s", warn)


def test_report_range_and_enum(report_result):
    """capacity 0~100 / connected_num 0~8 / wifiStatus 0/1/2 / mainSim 1/2/3/4。"""
    errs = _pick(report_result.errors, "capacity", "connected_num", "wifiStatus", "mainSim")
    assert not errs, "取值范围校验失败：\n  - " + "\n  - ".join(errs)


def test_report_connected_info(report_payload, device):
    """connected_info 必须能解析为 JSON 数组（缺失且开启 allow_missing 时跳过）。"""
    raw = report_payload.get("connected_info")
    if raw is None:
        if device.allow_missing:
            pytest.skip("固件未上报 connected_info（allow_missing 已开启，标记不适用）")
        pytest.fail("缺少 connected_info")
    if isinstance(raw, list):
        return
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        pytest.fail(f"connected_info 无法解析为 JSON：{exc}，原文：{str(raw)[:200]}")
    assert isinstance(parsed, list), f"connected_info 应为 JSON 数组，实际：{type(parsed).__name__}"


def test_report_identity_matches(report_payload, device):
    """上报中的 sn / imei 应与配置一致（不一致只告警，避免换卡/换模组误报）。"""
    sn, imei = str(report_payload.get("sn", "")), str(report_payload.get("imei", ""))
    if device.imei and imei and imei != device.imei:
        log.warning("[%s] 上报 imei=%s 与配置 %s 不一致", device.id, imei, device.imei)
    if device.sn and sn and sn != device.sn:
        log.warning("[%s] 上报 sn=%s 与配置 %s 不一致", device.id, sn, device.sn)
    identity = device.identity()
    assert identity in (sn, imei) or not identity, (
        f"上报中的 sn/imei 均未匹配配置值 {device.identity_type}={identity}"
    )


def test_report_full_validation(report_result, record_property):
    """全量校验汇总（硬错误为 0，软告警仅记录）。"""
    record_property("校验结果", report_result.summary)
    if report_result.warnings:
        record_property("软告警", "\n".join(report_result.warnings[:20]))
        for warn in report_result.warnings:
            log.warning("[软规则] %s", warn)
    assert report_result.ok, "上报字段校验失败：\n  - " + "\n  - ".join(report_result.errors)


def test_report_no_empty_required(report_payload):
    """必检字段不应为空串（软性检查：仅统计，不做失败判定）。"""
    empty = [f for f in REQUIRED_FIELDS if f in report_payload and str(report_payload[f]).strip() == ""]
    if empty:
        log.warning("以下必检字段为空串（不同厂商可能有差异）：%s", empty)
