"""字段级不变性看护（FieldWatcher）单元测试。

覆盖产线约定：
* 单 IMEI 设备：IMEI 不应变化
* 拓昌类：上报两个 IMEI，预期最多 2 个；第 3 个或丢失才异常
* ICCID：仅切卡时应变化，其余时间不变
* currentTime：必须单调递增（回退/停滞都异常）
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mqtt_debug import FieldWatcher  # noqa: E402

pytestmark = pytest.mark.offline


def _ts(offset_seconds: int = 0) -> int:
    """生成「当前时间 + 偏移」的 14 位 currentTime，避免触发时间偏差判定。

    硬编码历史时间（如 2026-09-08）会被新增的「时间偏差异常」判定误伤，
    因此需要断言「无异常」的用例统一用当前时间构造上报时间戳。
    """
    return int((datetime.now() + timedelta(seconds=offset_seconds)).strftime("%Y%m%d%H%M%S"))


def test_single_imei_no_change_is_clean():
    fw = FieldWatcher(vendor="达诺")
    assert fw.add({"imei": "A", "currentTime": _ts(0)}) == []
    assert fw.add({"imei": "A", "currentTime": _ts(60)}) == []


def test_single_imei_change_is_anomaly():
    fw = FieldWatcher(vendor="达诺")
    fw.add({"imei": "A", "currentTime": _ts(0)})
    msgs = fw.add({"imei": "B", "currentTime": _ts(60)})
    assert any("IMEI" in m for m in msgs)
    assert fw.anomalies


def test_tuochang_two_imei_normal():
    fw = FieldWatcher(vendor="拓昌", multi_imei=True)
    # 两条都带两个 IMEI：正常，无异常
    assert fw.add({"imei": "A", "imei2": "B", "currentTime": _ts(0)}) == []
    assert fw.add({"imei": "A", "imei2": "B", "currentTime": _ts(60)}) == []


def test_tuochang_third_imei_is_anomaly():
    fw = FieldWatcher(vendor="拓昌", multi_imei=True)
    fw.add({"imei": "A", "imei2": "B", "currentTime": _ts(0)})
    msgs = fw.add({"imei": "A", "imei2": "B", "imei3": "C",
                   "currentTime": _ts(60)})
    assert any("数量异常" in m for m in msgs)


def test_tuochang_single_card_offline_not_anomaly():
    # 双卡设备某条只上报一个 IMEI（副卡离线）：不应报异常
    fw = FieldWatcher(vendor="拓昌", multi_imei=True)
    fw.add({"imei": "A", "imei2": "B", "currentTime": _ts(0)})
    assert fw.add({"imei": "A", "currentTime": _ts(60)}) == []


def test_iccid_change_is_anomaly():
    fw = FieldWatcher(vendor="达诺")
    fw.add({"imei": "A", "iccid": "X1", "currentTime": _ts(0)})
    msgs = fw.add({"imei": "A", "iccid": "X2", "currentTime": _ts(60)})
    assert any("ICCID" in m for m in msgs)


def test_iccid_two_slots_independent():
    fw = FieldWatcher(vendor="达诺")
    fw.add({"iccid": "X1", "iccid2": "Y1", "currentTime": _ts(0)})
    # 只切卡1，卡2 不变：仅卡1告警
    msgs = fw.add({"iccid": "X2", "iccid2": "Y1", "currentTime": _ts(60)})
    assert len(msgs) == 1 and "iccid" in msgs[0] and "iccid2" not in msgs[0]


def test_time_backward_is_anomaly():
    fw = FieldWatcher(vendor="达诺")
    fw.add({"imei": "A", "currentTime": _ts(60)})
    msgs = fw.add({"imei": "A", "currentTime": _ts(0)})
    assert any("时间回退" in m for m in msgs)


def test_time_stall_is_anomaly():
    fw = FieldWatcher(vendor="达诺")
    fw.add({"imei": "A", "currentTime": _ts(0)})
    msgs = fw.add({"imei": "A", "currentTime": _ts(0)})
    assert any("时间未递增" in m for m in msgs)


def test_time_forward_normal():
    fw = FieldWatcher(vendor="达诺")
    assert fw.add({"imei": "A", "currentTime": _ts(0)}) == []
    assert fw.add({"imei": "A", "currentTime": _ts(60)}) == []
    assert fw.add({"imei": "A", "currentTime": _ts(120)}) == []


def test_summary_reports_verdict():
    fw = FieldWatcher(vendor="达诺")
    fw.add({"imei": "A", "currentTime": _ts(0)})
    fw.add({"imei": "B", "currentTime": _ts(60)})
    lines = fw.summary()
    assert any("字段不变性监测结论" in ln for ln in lines)
    assert any("❌" in ln for ln in lines)


# ---------------------------------------------------------- currentTime 间隔 / 合理性
def test_time_gap_over_threshold_is_anomaly():
    """currentTime 间隔超过阈值（默认 90s）应报「上报间隔异常」。"""
    fw = FieldWatcher()
    assert fw.add({"currentTime": _ts(0)}) == []
    msgs = fw.add({"currentTime": _ts(300)})     # 间隔 300s
    assert any("上报间隔异常" in m for m in msgs)


def test_time_gap_within_tolerance_is_clean():
    """正常 60s 一报（含少量抖动 70s）不应报警（默认阈值 90s）。"""
    fw = FieldWatcher()  # 默认 time_gap_seconds=90
    assert fw.add({"currentTime": _ts(0)}) == []
    assert fw.add({"currentTime": _ts(60)}) == []   # 60s
    assert fw.add({"currentTime": _ts(130)}) == []   # 70s 抖动，仍正常


def test_time_gap_threshold_configurable():
    """time_gap_seconds 可配置：阈值 30s 时，60s 间隔也应报警。"""
    fw = FieldWatcher(time_gap_seconds=30)
    fw.add({"currentTime": _ts(0)})
    msgs = fw.add({"currentTime": _ts(60)})
    assert any("上报间隔异常" in m for m in msgs)


def test_absurd_time_year_2000_is_anomaly():
    """上报时间过于离谱（如 2000 年）应判定异常。"""
    fw = FieldWatcher()
    msgs = fw.add({"currentTime": 20000101000000})
    assert any("时间值离谱" in m for m in msgs)


def test_absurd_time_far_future_is_anomaly():
    """时间超前本机 2 天以上也应判定异常。"""
    fw = FieldWatcher()
    msgs = fw.add({"currentTime": 20991231235959})
    assert any("时间值离谱" in m for m in msgs)


def test_absurd_time_does_not_break_monotonic_check():
    """离谱时间 + 回退同时出现时，两类异常都要报。"""
    fw = FieldWatcher()
    fw.add({"currentTime": _ts(0)})
    msgs = fw.add({"currentTime": 20000101000000})
    assert any("时间值离谱" in m for m in msgs)
    assert any("时间回退" in m for m in msgs)


# ------------------------------------------- MQTT 客户端重连造成的空档豁免
def test_reconnect_gap_is_exempted_once():
    """重连期间漏收 1~2 条上报：间隔判定豁免一次，之后恢复正常判定。"""
    fw = FieldWatcher()
    fw.add({"currentTime": _ts(0)})
    fw.note_connection_gap("MQTT 客户端重连")
    # 中间空 5 分钟（模拟重连窗口），不应算设备异常
    assert fw.add({"currentTime": _ts(300)}) == []
    # 豁免只生效一次：再出现大间隔必须照常报警
    msgs = fw.add({"currentTime": _ts(600)})
    assert any("上报间隔异常" in m for m in msgs)


def test_reconnect_exemption_keeps_rollback_check():
    """豁免只针对「间隔」，时间回退 / 离谱判定不受影响。"""
    fw = FieldWatcher()
    fw.add({"currentTime": _ts(0)})
    fw.note_connection_gap()
    msgs = fw.add({"currentTime": _ts(-60)})     # 时间回退 60s
    assert any("时间回退" in m for m in msgs)


def test_reconnect_exemption_keeps_absurd_time_check():
    fw = FieldWatcher()
    fw.add({"currentTime": _ts(0)})
    fw.note_connection_gap()
    msgs = fw.add({"currentTime": 20000101000000})
    assert any("时间值离谱" in m for m in msgs)
    assert any("时间回退" in m for m in msgs)


def test_report_gap_over_threshold_flagged():
    """相邻两条上报间隔超过阈值标记「上报间隔异常」。"""
    from mqtt_debug import FieldWatcher
    fw = FieldWatcher(time_gap_seconds=90)
    assert fw.add({"currentTime": _ts(0)}) == []          # 首条基线
    assert fw.add({"currentTime": _ts(60)}) == []          # 60s，正常
    msgs = fw.add({"currentTime": _ts(240)})                # 间隔 180s，异常
    assert any("上报间隔异常" in m for m in msgs)


# ---------------------------------------------------------- 时间偏差（设备 vs 本地）
def test_time_offset_over_threshold_is_anomaly():
    """设备上报时间与本地接收时间偏差超过 5 分钟应标记「时间偏差异常」。"""
    fw = FieldWatcher()
    # 滞后 10 分钟
    msgs = fw.add({"currentTime": _ts(-600)})
    assert any("时间偏差异常" in m for m in msgs)
    # 超前 10 分钟
    fw2 = FieldWatcher()
    msgs2 = fw2.add({"currentTime": _ts(600)})
    assert any("时间偏差异常" in m for m in msgs2)


def test_time_offset_within_tolerance_is_clean():
    """设备时间与本地时间误差在 5 分钟以内（如 ±1 分钟）不应报警。"""
    # 滞后 1 分钟：无异常（且单条无间隔可判）
    fw = FieldWatcher()
    assert fw.add({"currentTime": _ts(-60)}) == []
    # 超前 1 分钟：单条上报同样无异常
    fw2 = FieldWatcher()
    assert fw2.add({"currentTime": _ts(60)}) == []


def test_time_offset_threshold_configurable():
    """time_offset_seconds 可配置：阈值 60s 时，偏差 2 分钟也应报警。"""
    fw = FieldWatcher(time_offset_seconds=60)
    msgs = fw.add({"currentTime": _ts(-120)})
    assert any("时间偏差异常" in m for m in msgs)
