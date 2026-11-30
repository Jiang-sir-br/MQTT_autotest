# -*- coding: utf-8 -*-
"""流量异常检测规则单测（纯离线，不连 MQTT）。

把 ``mqtt_debug.FlowMonitor`` 当作被测单元，用合成上报数据**强制触发**
每一条检测规则，确保规则真的会报、且不会误报。

覆盖规则：
  * absolute（累计上报，如启瑞）：递增不减少（减少=异常，跨日/跨月清零除外）、
    日/月累计上限 MAX_DAILY / MAX_MONTHLY（默认 3000GB）
  * WINDOW_SPIKE   统计窗口内增量超过 --window-max
  * RESET_DAILY    日流量在非清零时点异常回退
  * RESET_MONTHLY  月流量在非清零时点异常回退
  * INVALID        字段缺失 / 非数字
  * 正常清零       跨日 / 00:00~00:05 的日清零不应报警
  * 厂商别名字段   dayFlow / monthFlow / flow 也要被监测
  * delta 模式     每分钟增量累加、SPIKE 按 KB、负增量
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mqtt_debug import FLOW_FIELDS, FlowMonitor  # noqa: E402

pytestmark = pytest.mark.offline


def _p(**over):
    """构造一条最小上报 payload（时间可覆盖）。"""
    base = {
        "sn": "910260703002024",
        "imei": "864894074108037",
        "currentTime": "20260910120000",
    }
    base.update(over)
    return base


def _kinds(m: FlowMonitor):
    return [a["kind"] for a in m.anomalies]


# --------------------------------------------------------------- 字段清单
def test_flow_fields_cover_vendor_alias():
    """实测固件用 dayFlow/monthFlow/flow，必须纳入监测字段。"""
    for alias in ("dayFlow", "monthFlow", "flow"):
        assert alias in FLOW_FIELDS, f"缺少厂商别名字段 {alias}"
    # 协议规范字段也必须在
    for spec in ("card1_daily_flow", "card4_monthly_flow"):
        assert spec in FLOW_FIELDS


# ----------------------------------------------- absolute 模式：累计递增 / 上限
def test_absolute_no_spike_on_big_growth():
    """absolute（累计上报）模式：单条增量大是正常累计，不再按 SPIKE 报警。"""
    m = FlowMonitor(window=9999, max_delta=1000, window_max=0)
    m.add(_p(card1_daily_flow=100))
    m.add(_p(card1_daily_flow=5000))          # +4900：累计递增，正常
    assert m.anomalies == []


def test_absolute_daily_decrease_is_anomaly():
    """absolute 模式：当天累计流量减少（非跨日清零）= RESET_DAILY。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260918100000", card1_daily_flow=152743))
    m.add(_p(currentTime="20260918100100", card1_daily_flow=150000))  # 当天下降
    assert "RESET_DAILY" in _kinds(m)


def test_absolute_cross_day_reset_is_normal():
    """absolute 模式：跨日后日累计清零（值变小）是规范行为，不应报警。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260918235900", card1_daily_flow=152743))
    m.add(_p(currentTime="20260919000030", card1_daily_flow=3))       # 次日清零
    assert m.anomalies == []


def test_absolute_daily_cap_exceeded():
    """absolute 模式：日累计流量超过上限（默认 3000GB）= MAX_DAILY。"""
    cap_kb = 3000 * 1024 * 1024
    m = FlowMonitor(window=9999, max_delta=0, window_max=0,
                    daily_max_kb=cap_kb, monthly_max_kb=cap_kb)
    over = cap_kb + 1024
    m.add(_p(currentTime="20260918100000", card1_daily_flow=over))
    assert "MAX_DAILY" in _kinds(m)


def test_absolute_monthly_cap_exceeded():
    """absolute 模式：月累计流量超过上限 = MAX_MONTHLY。"""
    cap_kb = 3000 * 1024 * 1024
    m = FlowMonitor(window=9999, max_delta=0, window_max=0,
                    daily_max_kb=cap_kb, monthly_max_kb=cap_kb)
    m.add(_p(currentTime="20260918100000", card1_monthly_flow=cap_kb + 4096))
    kinds = _kinds(m)
    assert "MAX_MONTHLY" in kinds and "MAX_DAILY" not in kinds


def test_absolute_no_cap_when_disabled():
    """上限传 None 时不做上限判定。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0,
                    daily_max_kb=None, monthly_max_kb=None)
    m.add(_p(currentTime="20260918100000", card1_daily_flow=10 ** 12))
    assert m.anomalies == []


# ----------------------------------------------- WINDOW_SPIKE（仅 delta 模式）
def test_window_spike_triggers_only_in_delta():
    m = FlowMonitor(window=0, max_delta=0, window_max=2000, flow_mode="delta")
    m.add(_p(card1_daily_flow=10))            # 建立窗口基线
    m.add(_p(card1_daily_flow=9000))          # 窗口内 +8990 > 2000
    assert "WINDOW_SPIKE" in _kinds(m)


def test_window_spike_never_in_absolute():
    """累计(absolute)模式不做任何窗口/增量阈值判定——即使窗口内暴涨也不报。"""
    # absolute 模式：默认 window_max 是字节值，但无论如何都不应触发 WINDOW_SPIKE
    m = FlowMonitor(window=0, max_delta=0, window_max=0, flow_mode="absolute")
    m.add(_p(currentTime="20260918100000", card1_daily_flow=10))
    m.add(_p(currentTime="20260918100100", card1_daily_flow=9_000_000))  # 暴涨但累计正常
    assert "WINDOW_SPIKE" not in _kinds(m)
    assert m.anomalies == []                 # 仅「递增」判定，暴涨不误报


# --------------------------------------------------------------- RESET
def test_daily_reset_at_midnight_is_normal():
    """跨过 24:00（日期真正推进）后的日流量清零属于规范行为，不应报警。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260918235950", card1_daily_flow=8000))
    m.add(_p(currentTime="20260919000030", card1_daily_flow=0))   # 次日 00:00 清零
    assert m.anomalies == []


def test_daily_drop_in_early_morning_same_day_is_anomaly():
    """同日 00:02 这类「落在 0 点附近」的下降不是合法清零——日期没跨日，应判 RESET_DAILY。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260919000100", card1_daily_flow=500000))
    m.add(_p(currentTime="20260919000200", card1_daily_flow=400000))  # 同日 00:02 下降
    assert "RESET_DAILY" in _kinds(m)


def test_daily_reset_at_wrong_time_is_anomaly():
    """非清零时点日流量回退 = 异常。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260910150000", card1_daily_flow=8000))
    m.add(_p(currentTime="20260910150100", card1_daily_flow=10))  # 15:01 回退
    assert "RESET_DAILY" in _kinds(m)


def test_monthly_reset_rule_uses_month_field():
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260915120000", card1_monthly_flow=50000))
    m.add(_p(currentTime="20260915120100", card1_monthly_flow=0))
    kinds = _kinds(m)
    assert "RESET_MONTHLY" in kinds and "RESET_DAILY" not in kinds


def test_vendor_alias_dayflow_reset_detected():
    """别名 dayFlow 的异常回退也要按「日」规则判定。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260910150000", dayFlow=9000))
    m.add(_p(currentTime="20260910150100", dayFlow=3))
    kinds = _kinds(m)
    assert "RESET_DAILY" in kinds, f"dayFlow 未被按日清零规则识别：{kinds}"


# --------------------------------------------------------------- INVALID
def test_invalid_when_field_missing_after_seen():
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(card1_daily_flow=100))
    m.add(_p())                                # 字段消失
    assert "INVALID" in _kinds(m)


def test_invalid_when_field_not_numeric():
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(card1_daily_flow=100))
    m.add(_p(card1_daily_flow="not-a-number"))
    assert "INVALID" in _kinds(m)


# --------------------------------------------------------------- 汇总
def test_summary_reports_anomaly_verdict():
    m = FlowMonitor(window=9999, max_delta=0, window_max=0)
    m.add(_p(currentTime="20260918100000", card1_daily_flow=1))
    m.add(_p(currentTime="20260918100100", card1_daily_flow=999999))
    m.add(_p(currentTime="20260918100200", card1_daily_flow=888888))   # 下降 -> RESET_DAILY
    text = "\n".join(m.summary())
    assert "存在流量异常" in text
    assert "RESET_DAILY" in text
    assert "card1_daily_flow" in text          # 峰值表里有该字段


def test_summary_clean_when_no_anomaly():
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 9)
    m.add(_p(card1_daily_flow=1))
    m.add(_p(card1_daily_flow=2))
    text = "\n".join(m.summary())
    assert "未发现流量异常" in text


# --------------------------------------------------------------- delta 模式（达诺云卡：上报=每分钟增量KB，工具累加）
def test_delta_accumulates_per_minute_increments():
    """达诺云卡：上报值是每分钟增量(KB)，工具侧累加成日/月计数器。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 9, flow_mode="delta")
    m.add(_p(currentTime="20260911010000", card1_daily_flow=1024, card1_monthly_flow=1024))
    m.add(_p(currentTime="20260911010100", card1_daily_flow=1000, card1_monthly_flow=1000))
    # 第二次后有效值应为 1024 + 1000 = 2024（KB）
    assert m.last_effective["card1_daily_flow"] == 2024
    assert m.last_minute_incr == 1000
    # 月计数器同步累加（各自独立字段，均按每分钟增量累加）
    assert m.last_effective["card1_monthly_flow"] == 2024


def test_delta_daily_reset_at_midnight():
    """跨日 0:00 日计数器清零，月计数器不清。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 9, flow_mode="delta")
    m.add(_p(currentTime="20260911235900", card1_daily_flow=5000, card1_monthly_flow=5000))
    m.add(_p(currentTime="20260912000030", card1_daily_flow=10, card1_monthly_flow=10))  # 跨日
    # 日计数器已清零，本分钟从 10 重新开始
    assert m.last_effective["card1_daily_flow"] == 10
    # 月计数器仍累计（跨日不清零）
    assert m.last_effective["card1_monthly_flow"] == 5010
    # 跨日清零是预期行为，不应报 RESET_DAILY
    assert "RESET_DAILY" not in _kinds(m)


def test_delta_negative_increment_is_anomaly():
    """本分钟增量为负，计数器不应下降，报 NEG_DELTA。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 9, flow_mode="delta")
    m.add(_p(currentTime="20260911010000", card1_daily_flow=100))
    m.add(_p(currentTime="20260911010100", card1_daily_flow=-50))
    assert "NEG_DELTA" in _kinds(m)
    # 计数器保持上次有效值，不回退
    assert m.last_effective["card1_daily_flow"] == 100


def test_delta_spike_threshold_in_kb():
    """delta 模式阈值按 KB 解释；单分钟 > max_delta/1024 报 SPIKE。"""
    # max_delta=10MB=10240KB，所以单分钟 20000KB 触发，200KB 不触发
    m = FlowMonitor(window=9999, max_delta=10 * 1024 * 1024, window_max=10 ** 12,
                    flow_mode="delta")
    m.add(_p(currentTime="20260911010000", card1_daily_flow=200))
    m.add(_p(currentTime="20260911010100", card1_daily_flow=20000))
    assert "SPIKE" in _kinds(m)


def test_delta_no_false_reset_when_value_jitters_up():
    """delta 模式每一条都是增量，有效值单调增，不应误报 RESET。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 9, flow_mode="delta")
    for i, v in enumerate([10, 20, 5, 30, 8]):
        m.add(_p(currentTime=f"20260911010{i:02d}00", card1_daily_flow=v))
    assert m.anomalies == []
    # 计数器 = 累计和
    assert m.last_effective["card1_daily_flow"] == 10 + 20 + 5 + 30 + 8


# ------------------------------- 自动重连时的累计流量续接（delta 模式关键规则）
def _delta_mon(**over):
    kw = dict(window=9999, max_delta=10 ** 9, window_max=10 ** 12, flow_mode="delta")
    kw.update(over)
    return FlowMonitor(**kw)


def test_delta_carryover_after_reconnect():
    """工具自动重连 ≠ 重新会话：累计值必须保留，新上报在原值上继续累加。

    例：重连前累计 1000KB，重连后收到 +20KB -> 结果 1020KB，而不是 20KB。
    """
    m = _delta_mon()
    m.add(_p(currentTime="20260911010000", card1_daily_flow=1000, card1_monthly_flow=1000))
    assert m.last_effective["card1_daily_flow"] == 1000

    m.note_reconnect("每 20 分钟定时重连")
    m.add(_p(currentTime="20260911010100", card1_daily_flow=20, card1_monthly_flow=20))

    assert m.last_effective["card1_daily_flow"] == 1020
    assert m.last_effective["card1_monthly_flow"] == 1020
    assert m.anomalies == []
    assert m.reconnect_count == 1


def test_reset_on_reconnect_starts_from_zero():
    """显式 --reset-on-reconnect 时，每次重连从 0 重新累计（需对账到单次连接时用）。"""
    m = _delta_mon(reset_on_reconnect=True)
    m.add(_p(currentTime="20260911010000", card1_daily_flow=1000, card1_monthly_flow=1000))
    m.note_reconnect("掉线自愈")
    m.add(_p(currentTime="20260911010100", card1_daily_flow=20, card1_monthly_flow=20))
    assert m.last_effective["card1_daily_flow"] == 20
    assert m.anomalies == []


def test_carry_break_is_detected_if_counter_was_cleared():
    """自动重连后累计值反而变小（被清零）= 未续接，必须判 CARRY_BREAK。"""
    m = _delta_mon()
    m.add(_p(currentTime="20260911010000", card1_daily_flow=1000, card1_monthly_flow=1000))
    m.note_reconnect("每 20 分钟定时重连")
    m.daily_acc["card1_daily_flow"] = 300          # 模拟某处错误地把计数器清零/回退
    m.add(_p(currentTime="20260911010100", card1_daily_flow=20, card1_monthly_flow=20))
    assert "CARRY_BREAK" in _kinds(m)
    # 只校验一次（不会每条上报都重复报警）
    m.add(_p(currentTime="20260911010200", card1_daily_flow=1, card1_monthly_flow=1))
    assert _kinds(m).count("CARRY_BREAK") == 1


def test_no_carry_break_when_reconnect_crosses_midnight():
    """重连恰好跨过 24:00：日计数器正常清零，不应报 CARRY_BREAK。"""
    m = _delta_mon()
    m.add(_p(currentTime="20260911235900", card1_daily_flow=5000, card1_monthly_flow=5000))
    m.note_reconnect("每 20 分钟定时重连")
    m.add(_p(currentTime="20260912000030", card1_daily_flow=10, card1_monthly_flow=10))
    assert "CARRY_BREAK" not in _kinds(m)
    assert m.last_effective["card1_daily_flow"] == 10        # 跨日清零，重新开始
    assert m.last_effective["card1_monthly_flow"] == 5010    # 月不清零，续接累加


def test_absolute_mode_reconnect_does_not_disturb_values():
    """absolute 模式：累计值由设备上报，重连只做记录，不改动任何有效值。"""
    m = FlowMonitor(window=9999, max_delta=0, window_max=0, flow_mode="absolute")
    m.add(_p(currentTime="20260918100000", card1_daily_flow=100))
    m.note_reconnect("每 20 分钟定时重连")
    m.add(_p(currentTime="20260918100100", card1_daily_flow=300))
    assert m.last_effective["card1_daily_flow"] == 300
    assert m.anomalies == []
    assert m.reconnect_count == 1


def test_summary_reports_reconnect_carryover():
    m = _delta_mon()
    m.add(_p(currentTime="20260911010000", card1_daily_flow=1000))
    m.note_reconnect("每 20 分钟定时重连")
    m.add(_p(currentTime="20260911010100", card1_daily_flow=20))
    text = "\n".join(m.summary())
    assert "工具自动重连" in text and "1 次" in text
    assert "续接" in text          # 明确写出「累计值续接，只有手动停止才清零」


# ----------------------------------------------------- 流量方式判定（对所有厂家通用）
class _Args:
    def __init__(self, flow_mode="auto", sn=""):
        self.flow_mode = flow_mode
        self.sn = sn
        self.vendor = ""


def test_detect_flow_mode_explicit_cli_wins():
    """命令行 --flow-mode 显式指定优先。"""
    from mqtt_debug import _detect_flow_mode
    assert _detect_flow_mode(_Args(flow_mode="absolute")) == "absolute"
    assert _detect_flow_mode(_Args(flow_mode="delta")) == "delta"


def test_detect_flow_mode_follows_device_config():
    """auto 时按 devices.yaml 中该设备的 flow_mode 判定（与厂商名无关）。"""
    from mqtt_debug import _detect_flow_mode
    # 启瑞配置为 absolute：即便不传厂商名也应累计上报
    assert _detect_flow_mode(_Args(sn="QR20240001")) == "absolute"
    # 达诺配置为 delta
    assert _detect_flow_mode(_Args(sn="910260703003768")) == "delta"


def test_detect_flow_mode_auto_when_unknown():
    """未知设备且未指定 -> 返回 auto，由监测循环观察上报值序列自动判定。"""
    from mqtt_debug import _detect_flow_mode
    assert _detect_flow_mode(_Args(sn="NO_SUCH_DEVICE_123")) == "auto"
    assert _detect_flow_mode(_Args(sn="")) == "auto"


def test_watch_flow_monitor_tolerates_missing_window_attrs():
    """交互菜单构造的简易容器（无 window/max_delta/window_max）也能初始化 FlowMonitor。

    回归：cmd_watch 曾直接用 args.window 点访问，交互菜单的 A() 容器缺少该属性
    导致 AttributeError: 'A' object has no attribute 'window'。
    """
    from mqtt_debug import FlowMonitor

    class A:  # 模拟交互菜单里构造的极简参数容器（不含 window/max_delta/window_max）
        pass

    a = A()
    a.env = "test"
    a.group = "dl_sn"
    a.sn = "910260705802104"
    a.flow_mode = "delta"
    a.duration = 0
    a.with_result = True
    a.raw = True
    a.dup_window = 5.0

    # 与 cmd_watch 相同的初始化方式：缺失属性走 getattr 兜底默认值
    fm = FlowMonitor(getattr(a, "window", 60),
                     getattr(a, "max_delta", 800 * 1024 * 1024),
                     getattr(a, "window_max", 50 * 1024 * 1024),
                     flow_mode="delta", fields=None,
                     daily_max_kb=getattr(a, "daily_max_gb", 3000) * 1024 * 1024,
                     monthly_max_kb=getattr(a, "monthly_max_gb", 3000) * 1024 * 1024,
                     reset_on_reconnect=getattr(a, "reset_on_reconnect", False))
    assert fm.flow_mode == "delta"


# ----------------------- FlowModeDetector：观察值序列自动判定上报模式 -----------------------
def test_flow_mode_detector_delta_on_drop():
    """任一字段出现下降 -> 差值上报（累计上报当天内不能减少）。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    assert d.feed({"card1_daily_flow": 1024}) is None
    assert d.feed({"card1_daily_flow": 2048}) is None
    assert d.feed({"card1_daily_flow": 1500}) == "delta"     # 下降
    assert "下降" in d.reason


def test_flow_mode_detector_delta_on_zero():
    """出现过非零值后归零 -> 差值上报（累计日流量当天不会归零）。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    d.feed({"card1_daily_flow": 1024})
    assert d.feed({"card1_daily_flow": 0}) == "delta"
    assert "归零" in d.reason


def test_flow_mode_detector_absolute_on_monotonic():
    """连续 4 条全部字段单调不减且 >0 -> 累计上报。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    assert d.feed({"card1_daily_flow": 1000}) is None
    assert d.feed({"card1_daily_flow": 1200}) is None
    assert d.feed({"card1_daily_flow": 1200}) is None       # 相等也算单调不减
    assert d.feed({"card1_daily_flow": 1500}) == "absolute"
    assert "单调不减" in d.reason


def test_flow_mode_detector_absolute_ignores_leading_zero():
    """首条为 0 后递增（如刚过 0 点）不触发归零误判 -> 累计上报。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    d.feed({"card1_daily_flow": 0})
    d.feed({"card1_daily_flow": 500})
    d.feed({"card1_daily_flow": 900})
    assert d.feed({"card1_daily_flow": 1500}) == "absolute"


def test_flow_mode_detector_all_zero_defaults_delta():
    """观察满 4 条流量全 0 -> 默认差值（两种模式判定行为等价，不误报）。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    for _ in range(3):
        assert d.feed({"card1_daily_flow": 0}) is None
    assert d.feed({"card1_daily_flow": 0}) == "delta"
    assert "全为 0" in d.reason


def test_flow_mode_detector_multi_field_any_drop_wins():
    """多字段设备（如拓昌 network_*）：任一字段命中差值特征即判定。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    d.feed({"network_upload_dataflow": 3, "network_download_dataflow": 100})
    d.feed({"network_upload_dataflow": 5, "network_download_dataflow": 120})
    # upload 下降 -> delta
    assert d.feed({"network_upload_dataflow": 2,
                   "network_download_dataflow": 150}) == "delta"


def test_flow_mode_detector_string_flow_values():
    """拓昌类带单位字符串（"3KB"/"1.5MB"）也能参与判定。"""
    from mqtt_debug import FlowModeDetector
    d = FlowModeDetector()
    d.feed({"network_download_dataflow": "3KB"})
    assert d.feed({"network_download_dataflow": "0KB"}) == "delta"


# ------------------------------------------- 拓昌（tc）network_* 流量字段
def test_tuochang_fields_registered():
    """拓昌 network_* 字段必须全部纳入监测候选。"""
    fields = [
        "network_upload_dataflow", "network_download_dataflow",
        "network_daily_upload_dataflow", "network_daily_download_dataflow",
        "network_daily_updown_dataflow",
        "network_monthly_upload_dataflow", "network_monthly_download_dataflow",
        "network_monthly_updown_dataflow",
        "network_total_dataflow_current_card", "network_total_dataflow",
    ]
    for f in fields:
        assert f in FLOW_FIELDS, f"缺少拓昌字段 {f}"


def test_tuochang_kb_string_parsed_and_accumulated():
    """值是 \"3KB\" 这类带单位字符串：按 KB 解析并累加进日计数器。"""
    from mqtt_debug import _num_flow
    assert _num_flow("3KB") == 3.0
    assert _num_flow("1.5MB") == 1536.0
    assert _num_flow("2GB") == 2 * 1024 * 1024
    assert _num_flow(1234) == 1234.0
    assert _num_flow("abc") is None

    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 12,
                    flow_mode="delta")
    m.add(_p(currentTime="20260911010000", network_download_dataflow="3KB"))
    m.add(_p(currentTime="20260911010100", network_download_dataflow="1.5MB"))
    # 累计 = 3 + 1536 = 1539 KB
    assert m.last_effective["network_download_dataflow"] == 1539.0


def test_tuochang_download_single_max_600mb():
    """日下载单次上报超过 600MB 报 SINGLE_MAX（拓昌约定）。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 12, window_max=10 ** 12,
                    flow_mode="delta")
    m.add(_p(currentTime="20260911010000", network_download_dataflow="599MB"))
    assert "SINGLE_MAX" not in _kinds(m)
    m.add(_p(currentTime="20260911010100", network_download_dataflow="601MB"))
    assert "SINGLE_MAX" in _kinds(m)


def test_tuochang_monthly_and_total_categories():
    """network_monthly_* 归月计数器；network_total_* 也是增量上报、累加不清零。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 12,
                    flow_mode="delta")
    m.add(_p(currentTime="20260911010000",
             network_monthly_download_dataflow="10KB",
             network_total_dataflow="100KB"))
    m.add(_p(currentTime="20260911010100",
             network_monthly_download_dataflow="10KB",
             network_total_dataflow="110KB"))
    # 月字段：累加（10 + 10 = 20）
    assert m.last_effective["network_monthly_download_dataflow"] == 20.0
    # 总流量字段：也是增量上报，累加（100 + 110 = 210），跨日/跨月不清零
    assert m.last_effective["network_total_dataflow"] == 210.0



# --------------------------------------- 拓昌嵌套 payload 拍平（Excel 空列修复）
def test_flatten_tc_nested_report():
    """拓昌 payload 字段嵌套在 network_info/device_info/sim_info 子对象里，
    拍平后必须能在顶层发现流量/身份/时间字段，并派生通用别名。"""
    from mqtt_debug import _flatten_report

    data = {
        "api_version": "1.0",
        "cur_sim_id": 1,
        "sim_info": [
            {"sim_id": 0, "sim_exist": 0, "esim_first": 1},
            {"sim_id": 1, "sim_exist": 1, "sim_iccid": "89860860152590126275"},
        ],
        "network_info": {
            "network_upload_dataflow": "3KB",
            "network_download_dataflow": "0KB",
            "network_total_dataflow": "0KB",
        },
        "device_info": {"dev_imei1": "860763077352898",
                        "dev_imei2": "860763077352899",
                        "dev_sn": "601141000633"},
        "system_info": {"sys_current_time": "2026-09-28 23:14:53"},
    }
    flat = _flatten_report(data)
    # 流量字段到顶层
    assert flat["network_upload_dataflow"] == "3KB"
    assert flat["network_download_dataflow"] == "0KB"
    # 身份别名
    assert flat["sn"] == "601141000633"
    assert flat["imei"] == "860763077352898"
    # 当前卡（cur_sim_id=1）的 ICCID
    assert flat["iccid"] == "89860860152590126275"
    assert flat["iccid2"] == "89860860152590126275"
    # 时间转 14 位整数，FieldWatcher 时间判定可直接复用
    assert flat["currentTime"] == 20260928231453


def test_tc_nested_delta_accumulation_and_spike():
    """嵌套 payload 拍平后：delta 每分钟增量正常累加；单次 700MB 触发 SINGLE_MAX。"""
    from mqtt_debug import _flatten_report

    m = FlowMonitor(window=9999, max_delta=0, window_max=0, flow_mode="delta")

    def rep(up, down):
        return _flatten_report({"network_info": {
            "network_upload_dataflow": up,
            "network_download_dataflow": down}})

    assert m.add(rep("3KB", "0KB")) == []          # 首条基线
    assert m.add(rep("2KB", "1.5MB")) == []
    # 每分钟增量累加：上传 3+2=5KB；下载 0+1536=1536KB
    assert m.last_effective["network_upload_dataflow"] == 5.0
    assert m.last_effective["network_download_dataflow"] == 1536.0
    # 突增 700MB（>600MB 单次上限）→ SINGLE_MAX
    kinds = _kinds_after(m, rep("0KB", "700MB"))
    assert "SINGLE_MAX" in kinds


def _kinds_after(m, payload):
    m.add(payload)
    return [a.get("kind", "") for a in m.anomalies[-10:]]


def test_export_xlsx_primary_fields_first(tmp_path):
    """Excel 导出：network_download/upload_dataflow 排最前，其余字段跟在后面。"""
    from mqtt_debug import _export_flow_xlsx

    def row(up, down, total):
        raw = {"network_upload_dataflow": up, "network_download_dataflow": down,
               "network_total_dataflow": total}
        return {"dev_time": "2026-09-28 23:14:53", "local_time": "2026-09-28 23:14:53",
                "sn": "601141000633", "imei": "860763077352898",
                "iccid": "89860860152590126275",
                "flows": dict(raw), "raw": dict(raw),
                "minute_incr": float(up) + float(down), "anomalies": []}

    rows = [row(3, 0, 0), row(2, 1536, 0)]
    xlsx = _export_flow_xlsx(rows, [], is_delta=True, fields=None)
    assert xlsx is not None
    from openpyxl import load_workbook
    ws = load_workbook(xlsx).active
    headers = [c.value for c in ws[1]]
    # 主字段在前，其余字段在后
    i_dl = headers.index("network_download_dataflow_原始(KB)")
    i_ul = headers.index("network_upload_dataflow_原始(KB)")
    i_tot = headers.index("network_total_dataflow_原始(KB)")
    assert i_dl < i_ul < i_tot
    # 「原始(KB)」后紧跟同字段「累计(KB)」（交替，而不是所有原始列排完再所有累计列）
    i_dl_acc = headers.index("network_download_dataflow_累计(KB)")
    i_ul_acc = headers.index("network_upload_dataflow_累计(KB)")
    assert i_dl_acc == i_dl + 1
    assert i_ul_acc == i_ul + 1
    # 数据行有值：下载原始 0，上传原始 2（对应 row(3,0,0) / row(2,1536,0)）
    assert ws.cell(row=2, column=i_dl + 1).value == 0
    assert ws.cell(row=3, column=i_ul + 1).value == 2


def test_export_xlsx_absolute_includes_all_report_fields(tmp_path):
    """累计上报(absolute)也要导出 Excel，且包含上报的所有字段（非流量字段也要体现）。

    需求：累计上报与差值上报均需输出 Excel，记录 imei、iccid、上报时间、
    card1_daily_flow、card1_monthly_flow，以及上报的所有字段（如 rsrp、version）。
    """
    from mqtt_debug import _export_flow_xlsx

    flat = {"imei": "860763077352898", "iccid": "89860860152590126275",
            "sn": "601141000633", "currentTime": 20260928231453,
            "card1_daily_flow": 1000, "card1_monthly_flow": 3000,
            "rsrp": -80, "version": "1.0.0"}
    rows = [{
        "dev_time": "2026-09-28 23:14:53", "local_time": "2026-09-28 23:14:53",
        "sn": flat["sn"], "imei": flat["imei"], "iccid": flat["iccid"],
        "flows": {"card1_daily_flow": 1000, "card1_monthly_flow": 3000},
        "raw": {"card1_daily_flow": 1000, "card1_monthly_flow": 3000},
        "flat": dict(flat), "minute_incr": None, "anomalies": [],
    }]
    xlsx = _export_flow_xlsx(rows, [], is_delta=False, fields=None)
    assert xlsx is not None
    from openpyxl import load_workbook
    ws = load_workbook(xlsx).active
    headers = [c.value for c in ws[1]]
    # 固定身份列 + 流量字段 + 其他上报字段（rsrp / version）都要有
    for expect in ("序号", "上报设备时间", "IMEI", "ICCID",
                   "card1_daily_flow", "card1_monthly_flow", "rsrp", "version"):
        assert expect in headers, f"缺列 {expect}：{headers}"
    # 数据行：非流量字段也取值
    row2 = [c.value for c in ws[2]]
    assert -80 in row2          # rsrp
    assert "1.0.0" in row2      # version


def test_export_xlsx_serializes_list_and_dict_fields():
    """上报含数组/子对象字段（sim_info / hotspot_* / rtdis_info）时，
    必须安全写入 Excel，不能抛 ValueError: Cannot convert [] to Excel。"""
    from mqtt_debug import _export_flow_xlsx, _excel_cell

    # _excel_cell 单元：list/dict/tuple → JSON 字符串；标量原样
    assert _excel_cell([]) == "[]"
    assert _excel_cell([{"sim_id": 0, "iccid": "x"}]) == '[{"sim_id": 0, "iccid": "x"}]'
    assert _excel_cell({"rtdis_whether_enable": 1}) == '{"rtdis_whether_enable": 1}'
    assert _excel_cell((1, 2)) == "[1, 2]"
    assert _excel_cell(-77) == -77
    assert _excel_cell("1.0") == "1.0"
    assert _excel_cell(None) is None

    flat = {
        "imei": "864742055920460", "iccid": "89860126802090210828",
        "sn": "DT0002524808000092", "currentTime": 20261010173151,
        "hotspot_connected_clients": [], "hotspot_black_clients": [],
        "rtdis_info": {"rtdis_whether_enable": 1},
        "sim_info_extra": [1, 2, 3],
    }
    rows = [{
        "dev_time": "2026-10-10 17:31:51", "local_time": "2026-10-10 17:31:51",
        "sn": flat["sn"], "imei": flat["imei"], "iccid": flat["iccid"],
        "flows": {}, "raw": {}, "flat": dict(flat), "minute_incr": None, "anomalies": [],
    }]
    xlsx = _export_flow_xlsx(rows, [], is_delta=False, fields=None)
    assert xlsx is not None
    from openpyxl import load_workbook
    ws = load_workbook(xlsx).active
    headers = [c.value for c in ws[1]]
    row2 = [c.value for c in ws[2]]
    # 数组/对象字段被序列化为 JSON 字符串写入，而不是原样 list/dict
    i = headers.index("hotspot_connected_clients")
    assert row2[i] == "[]"
    i = headers.index("rtdis_info")
    assert row2[i] == '{"rtdis_whether_enable": 1}'


def test_flatten_dt_big_tower_field_aliases():
    """大塔(dt)设备字段名兼容：sim_info[].iccid、device_info.imei1、
    system_info.current_time 都要被正确派生为 iccid/imei/currentTime。"""
    from mqtt_debug import _flatten_report

    data = {
        "cur_sim_id": 0,
        "sim_info": [
            {"sim_id": 0, "iccid": "89860126802090210828",
             "imei": "864742055920460", "imsi": "460046051020910"},
        ],
        "system_info": {"running_time": "3h", "current_time": "2026-10-10 17:31:51"},
        "device_info": {"imei1": "864742055920460", "sn": "DT0002524808000092"},
    }
    flat = _flatten_report(data)
    assert flat["iccid"] == "89860126802090210828"
    assert flat["imei"] == "864742055920460"
    assert flat["sn"] == "DT0002524808000092"
    assert flat["currentTime"] == 20261010173151


def test_network_total_fields_are_delta_accumulated():
    """network_total_dataflow_current_card / network_total_dataflow 也是增量上报，
    必须按 delta 累加（跨日/跨月不清零），不能当作绝对值直接取上报值。"""
    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 12,
                    flow_mode="delta")
    m.add(_p(currentTime="20261111100000",
             network_total_dataflow_current_card="3KB",
             network_total_dataflow="3KB"))
    m.add(_p(currentTime="20261111100100",
             network_total_dataflow_current_card="8KB",
             network_total_dataflow="8KB"))
    # total 字段累加：3 + 8 = 11（而非取绝对值 8）
    assert m.last_effective["network_total_dataflow_current_card"] == 11.0
    assert m.last_effective["network_total_dataflow"] == 11.0
    # 归类为 total（跨日/跨月不清零），而非 absolute
    from mqtt_debug import _flow_category
    assert _flow_category("network_total_dataflow") == "total"
    assert _flow_category("network_total_dataflow_current_card") == "total"


def test_export_xlsx_delta_has_total_sum_column():
    """差值上报的 Excel 要有一列「流量总和累计(KB)」，
    等于所有活跃流量字段累计值之和。"""
    from mqtt_debug import _export_flow_xlsx

    rows = [{
        "dev_time": "2026-11-11 10:00:00", "local_time": "2026-11-11 10:00:00",
        "sn": "JM001", "imei": "860763077352898", "iccid": "89860860152590126275",
        "flows": {"network_upload_dataflow": 2.0, "network_download_dataflow": 0.0,
                  "network_total_dataflow": 3.0},
        "raw": {"network_upload_dataflow": "2KB", "network_download_dataflow": "0KB",
                "network_total_dataflow": "3KB"},
        "flat": {}, "minute_incr": 2.0, "anomalies": [],
    }]
    xlsx = _export_flow_xlsx(rows, [], is_delta=True, fields=None)
    assert xlsx is not None
    from openpyxl import load_workbook
    ws = load_workbook(xlsx).active
    headers = [c.value for c in ws[1]]
    assert "流量总和累计(KB)" in headers
    i = headers.index("流量总和累计(KB)")
    # 总和 = 2 + 0 + 3 = 5
    assert ws.cell(row=2, column=i + 1).value == 5


def test_flatten_report_keeps_sim_info_fields():
    """sim_info 数组里每张卡的所有字段都要拍平进 flat（含 sim_dbm 等关键信息）。"""
    from mqtt_debug import _flatten_report

    payload = {
        "api_version": "1.0", "config_version": "1.0", "upload_data_type": "normal",
        "cur_sim_id": 1, "cur_sim_cato": "1", "esim_first": "1",
        "sim_info": [{
            "sim_id": 1, "sim_exist": 1, "sim_network_status": 1, "sim_romaining": 0,
            "sim_signal_level": 5, "sim_dbm": "-82 dBm", "sim_snr": "13",
            "sim_tac": "36418", "sim_lac": "36418", "sim_cell_id": "148955669",
            "sim_band": "5", "sim_operator": "CUCC",
            "sim_iccid": "89860626720006555377", "sim_imsi": "460064202740537",
            "sim_mcc": "460", "sim_mnc": "01", "sim_earfcn": "2452",
        }],
        "system_info": {"sys_bat_level": 98, "sys_current_time": "2026-11-12 19:02:32",
                        "sys_board_temperature": 36},
        "hotspot_info": {"hotspot_name": "Boorgeel_002096",
                         "hotspot_connected_clients": [{"mac": "98:bd:80:c5:5f:30"}]},
        "network_info": {"network_ip_addr": "10.64.139.166",
                         "network_upload_dataflow": "47KB"},
        "device_info": {"dev_imei1": "860763079253730", "dev_sn": "910260703002096"},
        "rndis_info": {"rndis_whether_enable": "1"},
    }

    flat = _flatten_report(payload)

    # 顶层标量保留
    assert flat["api_version"] == "1.0"
    assert flat["config_version"] == "1.0"
    assert flat["upload_data_type"] == "normal"
    assert flat["cur_sim_id"] == 1
    # sim_info 卡字段（单卡：保留原字段名）
    assert flat["sim_dbm"] == "-82 dBm"
    assert flat["sim_signal_level"] == 5
    assert flat["sim_operator"] == "CUCC"
    assert flat["sim_band"] == "5"
    assert flat["sim_imsi"] == "460064202740537"
    assert flat["sim_tac"] == "36418"
    assert flat["sim_lac"] == "36418"
    assert flat["sim_cell_id"] == "148955669"
    assert flat["sim_earfcn"] == "2452"
    assert flat["sim_snr"] == "13"
    assert flat["sim_mcc"] == "460"
    assert flat["sim_mnc"] == "01"
    assert flat["sim_network_status"] == 1
    # iccid 派生 + 一层子对象拍平
    assert flat["iccid"] == "89860626720006555377"
    assert flat["sn"] == "910260703002096"
    assert flat["imei"] == "860763079253730"
    assert flat["sys_bat_level"] == 98
    assert flat["hotspot_name"] == "Boorgeel_002096"
    assert flat["network_ip_addr"] == "10.64.139.166"
    assert flat["rndis_whether_enable"] == "1"


def test_flatten_report_multi_sim_prefixes_fields():
    """多卡 sim_info 时，字段加 sim{id}_ 前缀避免冲突。"""
    from mqtt_debug import _flatten_report

    payload = {
        "cur_sim_id": 1,
        "sim_info": [
            {"sim_id": 0, "sim_iccid": "ICC0", "sim_dbm": "-80 dBm", "sim_operator": "CMCC"},
            {"sim_id": 1, "sim_iccid": "ICC1", "sim_dbm": "-90 dBm", "sim_operator": "CUCC"},
        ],
    }
    flat = _flatten_report(payload)
    # 多卡时用 sim{id}_ 前缀区分同名字段
    assert flat["sim0_dbm"] == "-80 dBm"
    assert flat["sim1_dbm"] == "-90 dBm"
    assert flat["sim0_operator"] == "CMCC"
    assert flat["sim1_operator"] == "CUCC"
    # iccid 派生仍生效（sim_id=0 -> iccid1, sim_id=1 -> iccid2，当前卡 -> iccid）
    assert flat["iccid1"] == "ICC0"
    assert flat["iccid2"] == "ICC1"
    assert flat["iccid"] == "ICC1"


def test_dt_upload_download_dataflow_are_daily_delta():
    """大塔(dt)设备的 upload_dataflow(上行)/download_dataflow(下行) 无 network_ 前缀，
    但仍是增量上报，必须识别为 daily 流量字段并累加。"""
    from mqtt_debug import _flow_category

    assert _flow_category("upload_dataflow") == "daily"
    assert _flow_category("download_dataflow") == "daily"

    m = FlowMonitor(window=9999, max_delta=10 ** 9, window_max=10 ** 12,
                    flow_mode="delta")
    m.add(_p(currentTime="20261111100000",
             upload_dataflow=100, download_dataflow=300))
    m.add(_p(currentTime="20261111100100",
             upload_dataflow=50, download_dataflow=200))
    # 增量累加：上行 100+50=150，下行 300+200=500
    assert m.last_effective["upload_dataflow"] == 150.0
    assert m.last_effective["download_dataflow"] == 500.0
    # 两个字段都在活跃字段里（会被动态发现）
    assert "upload_dataflow" in m._active_fields
    assert "download_dataflow" in m._active_fields


def test_export_xlsx_dt_total_sum_includes_upload_download():
    """大塔设备的「流量总和累计(KB)」必须包含上行+下行累加值。"""
    from mqtt_debug import _export_flow_xlsx
    from openpyxl import load_workbook

    rows = [{
        "dev_time": "2026-11-11 10:01:00", "local_time": "2026-11-11 10:01:00",
        "sn": "DT001", "imei": "864742055920460", "iccid": "89860126802090210828",
        "flows": {"upload_dataflow": 150.0, "download_dataflow": 500.0},
        "raw": {"upload_dataflow": 50, "download_dataflow": 200},
        "flat": {}, "minute_incr": 250.0, "anomalies": [],
    }]
    xlsx = _export_flow_xlsx(rows, [], is_delta=True, fields=None)
    assert xlsx is not None
    ws = load_workbook(xlsx).active
    headers = [c.value for c in ws[1]]
    # 大塔字段以 原始/累计 两列出现
    assert "upload_dataflow_原始(KB)" in headers
    assert "download_dataflow_累计(KB)" in headers
    i_sum = headers.index("流量总和累计(KB)")
    # 总和 = 上行 150 + 下行 500 = 650
    assert ws.cell(row=2, column=i_sum + 1).value == 650
    import os
    os.remove(xlsx)


def test_export_xlsx_filename_prefix_naming():
    """文件名按「厂家型号(族名)+SN/IMEI+时间」命名；无前缀时退回默认名。"""
    from mqtt_debug import _export_flow_xlsx
    import os

    rows = [{
        "dev_time": "2026-11-16 10:22:00", "local_time": "2026-11-16 10:22:00",
        "sn": "910206703002011", "imei": "", "iccid": "",
        "flows": {"upload_dataflow": 100.0, "download_dataflow": 200.0},
        "raw": {"upload_dataflow": 100, "download_dataflow": 200},
        "flat": {}, "minute_incr": 300.0, "anomalies": [],
    }]
    # 带前缀：dl_yc910206703002011_<时间>.xlsx
    p1 = _export_flow_xlsx(rows, [], is_delta=True, fields=None,
                           filename_prefix="dl_yc910206703002011")
    assert p1 is not None
    assert p1.name.startswith("dl_yc910206703002011_")
    assert p1.name.endswith(".xlsx")
    os.remove(p1)

    # 无前缀：flow_monitor_<时间>.xlsx
    p2 = _export_flow_xlsx(rows, [], is_delta=True, fields=None)
    assert p2 is not None
    assert p2.name.startswith("flow_monitor_")
    os.remove(p2)


def test_export_xlsx_filename_prefix_sanitized():
    """文件名前缀里的非法字符（空格/斜杠/冒号等）会被清洗掉，避免写盘失败。"""
    from mqtt_debug import _export_flow_xlsx
    import os

    rows = [{
        "dev_time": "2026-11-16 10:22:00", "local_time": "2026-11-16 10:22:00",
        "sn": "S/N:001", "imei": "", "iccid": "",
        "flows": {}, "raw": {}, "flat": {}, "minute_incr": 0.0, "anomalies": [],
    }]
    p = _export_flow_xlsx(rows, [], is_delta=True, fields=None,
                          filename_prefix="dl_yc S/N:001")
    assert p is not None
    # 非法字符被清除后应不含空格、斜杠、冒号
    assert " " not in p.name
    assert "/" not in p.name
    assert ":" not in p.name
    os.remove(p)
