"""Topic 构建：根据厂商 / 芯片 / 设备类型生成 上报、回执、下发 Topic，并支持共享订阅。

Topic 映射规范
--------------
云卡设备（# 代表 SN）::

    云卡 / 达诺(中兴微) / 启瑞   dl/yc/device/out/#    dl/yc/device/result/#    dl/yc/device/in/#
    拓昌云卡                     tc/yc/device/out/#    tc/yc/device/in/#        (回执可选)

非云卡设备::

    黑石(几米) ASR   # = IMEI   /hs/device/out/#     /hs/device/result/#     /hs/device/in/#
    几米云卡          # = SN     /hs/yc/device/out/#  /hs/yc/device/result/#  /hs/yc/device/in/#
    大塔 ASR         # = IMEI   dt/device/out/#      dt/device/result/#      dt/device/in/#
    达诺 ASR         # = IMEI   dt/device/out/#      dt/device/result/#      dt/device/in/#
    拓昌 展锐        # = SN     /tc/device/out/#     /tc/device/result/#     /tc/device/in/#
    中兴微           # = IMEI   zxw/out/#             zxw/result/#          zxw/in/#
    中兴微(直连)     # = IMEI   zxw/device/out/#     zxw/device/result/#  zxw/device/in/#

QOS：上报 2，回执 1，下发 1。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Dict, List, Optional

# ---------------------------------------------------------------- QOS 常量
QOS_REPORT = 2   # 数据上报
QOS_COMMAND = 1  # 指令下发
QOS_RESULT = 1   # 指令回执


@dataclass(frozen=True)
class TopicProfile:
    """一组 Topic 模板。``{id}`` 会在构建时被替换成 SN 或 IMEI。"""

    key: str
    report: str
    result: str
    command: str
    identity_type: str            # SN / IMEI
    has_result: bool = True       # 该厂商是否有明确的回执 Topic
    qos_report: int = QOS_REPORT
    qos_command: int = QOS_COMMAND
    qos_result: int = QOS_RESULT
    desc: str = ""


# ---------------------------------------------------------------- Topic 族表
TOPIC_PROFILES: Dict[str, TopicProfile] = {
    "dl_yc": TopicProfile(
        key="dl_yc",
        report="dl/yc/device/out/{id}",
        result="dl/yc/device/result/{id}",
        command="dl/yc/device/in/{id}",
        identity_type="SN",
        has_result=True,
        desc="云卡 / 达诺(中兴微) / 启瑞",
    ),
    "dl_sn": TopicProfile(
        key="dl_sn",
        report="dl/sn/device/out/{id}",
        result="dl/sn/device/result/{id}",
        command="dl/sn/device/in/{id}",
        identity_type="SN",
        has_result=True,
        desc="SN 通道（测试环境 / 部分固件使用 dl/sn 前缀）",
    ),
    "tc_yc": TopicProfile(
        key="tc_yc",
        report="tc/yc/device/out/{id}",
        result="tc/yc/device/result/{id}",
        command="tc/yc/device/in/{id}",
        identity_type="SN",
        has_result=False,   # 原文未定义回执；若厂商确认有，改 true 即可
        desc="拓昌云卡",
    ),
    "hs": TopicProfile(
        key="hs",
        report="/hs/device/out/{id}",
        result="/hs/device/result/{id}",
        command="/hs/device/in/{id}",
        identity_type="IMEI",
        has_result=True,
        desc="黑石（几米）ASR",
    ),
    "hs_yc": TopicProfile(
        key="hs_yc",
        report="/hs/yc/device/out/{id}",
        result="/hs/yc/device/result/{id}",
        command="/hs/yc/device/in/{id}",
        identity_type="SN",
        has_result=True,
        desc="几米云卡（展锐/ASR 指令）",
    ),
    "dt": TopicProfile(
        key="dt",
        report="dt/device/out/{id}",
        result="dt/device/result/{id}",
        command="dt/device/in/{id}",
        identity_type="IMEI",
        has_result=True,
        desc="大塔 / 达诺 ASR",
    ),
    "tc": TopicProfile(
        key="tc",
        report="/tc/device/out/{id}",
        result="/tc/device/result/{id}",
        command="/tc/device/in/{id}",
        identity_type="SN",
        has_result=True,
        desc="拓昌 展锐",
    ),
    "zxw": TopicProfile(
        key="zxw",
        report="zxw/out/{id}",
        result="zxw/result/{id}",
        command="zxw/in/{id}",
        identity_type="IMEI",
        has_result=True,
        desc="中兴微（非云卡直连）",
    ),
    "zxw1": TopicProfile(
        key="zxw1",
        report="zxw/device/out/{id}",
        result="zxw/device/result/{id}",
        command="zxw/device/in/{id}",
        identity_type="IMEI",
        has_result=True,
        desc="中兴微（直连，带 device 段）",
    ),
}

# ------------------------------------------------- (vendor, chip) -> topic_group
_VENDOR_CHIP_TABLE: Dict[tuple, str] = {
    ("云卡", "中兴微"): "dl_yc",
    ("达诺", "中兴微"): "dl_yc",
    ("启瑞", "中兴微"): "dl_yc",
    # 测试环境 / 部分固件走 dl/sn 通道，显式配置 topic_group: dl_sn 覆盖即可
    ("云卡", "SN通道"): "dl_sn",
    ("达诺", "SN通道"): "dl_sn",
    ("启瑞", "SN通道"): "dl_sn",
    ("拓昌", "云卡"): "tc_yc",
    ("黑石", "ASR"): "hs",
    ("几米", "ASR"): "hs",
    ("几米", "云卡"): "hs_yc",
    ("大塔", "ASR"): "dt",
    ("达诺", "ASR"): "dt",
    ("拓昌", "展锐"): "tc",
}

# 厂商别名归一
_VENDOR_ALIASES = {
    "云卡": "云卡", "yunka": "云卡",
    "达诺": "达诺", "danuo": "达诺",
    "启瑞": "启瑞", "qirui": "启瑞",
    "拓昌": "拓昌", "tuochang": "拓昌",
    "黑石": "黑石", "heishi": "黑石",
    "几米": "几米", "jimi": "几米",
    "大塔": "大塔", "data": "大塔", "dataa": "大塔",
}
_CHIP_ALIASES = {
    "中兴微": "中兴微", "zte": "中兴微", "zxw": "中兴微",
    "asr": "ASR", "ASR": "ASR", "asr芯片": "ASR",
    "展锐": "展锐", "unisoc": "展锐", "spreadtrum": "展锐",
    "云卡": "云卡", "yunka": "云卡",  # 拓昌 + chip=云卡 表示"拓昌云卡"
    "sn通道": "SN通道", "SN通道": "SN通道", "sn": "SN通道",  # dl/sn 通道
}


def normalize_vendor(vendor: str) -> str:
    return _VENDOR_ALIASES.get(str(vendor).strip(), str(vendor).strip())


def normalize_chip(chip: str) -> str:
    return _CHIP_ALIASES.get(str(chip).strip(), str(chip).strip())


def infer_topic_group(vendor: str, chip: str) -> str:
    """按 (厂商, 芯片) 推断 Topic 族；推断不出抛 ValueError。"""
    v, c = normalize_vendor(vendor), normalize_chip(chip)
    try:
        return _VENDOR_CHIP_TABLE[(v, c)]
    except KeyError as exc:
        raise ValueError(
            f"无法根据 厂商={vendor!r} 芯片={chip!r} 推断 topic_group，"
            f"请在 devices.yaml 中显式配置 topic_group（可选：{sorted(TOPIC_PROFILES)}）"
        ) from exc


def vendors_by_group() -> Dict[str, List[str]]:
    """反转 (厂商, 芯片) 表：topic 族 -> [\"厂商·芯片\", ...]。

    供交互菜单展示「每个 Topic 族对应哪些厂家」，例如::

        {"dl_yc": ["云卡·中兴微", "达诺·中兴微", "启瑞·中兴微"], ...}
    """
    out: Dict[str, List[str]] = {}
    for (vendor, chip), grp in _VENDOR_CHIP_TABLE.items():
        out.setdefault(grp, []).append(f"{vendor}·{chip}")
    return out


@dataclass(frozen=True)
class DeviceTopics:
    """一台设备的三个 Topic + 元信息。"""

    group: str            # topic 族 key
    identity: str         # SN 或 IMEI
    identity_type: str
    report: str
    result: str
    command: str
    has_result: bool
    qos_report: int
    qos_command: int
    qos_result: int

    def as_dict(self) -> Dict[str, str]:
        return asdict(self)

    def __str__(self) -> str:  # pragma: no cover - 仅日志用
        return f"[{self.group}] report={self.report} result={self.result} command={self.command}"


def build_topics(topic_group: str, identity: str, identity_type: Optional[str] = None,
                 has_result: Optional[bool] = None) -> DeviceTopics:
    """根据 topic 族 + 设备标识生成完整 Topic。"""
    key = str(topic_group).strip()
    profile = TOPIC_PROFILES.get(key)
    if profile is None:
        raise ValueError(f"未知 topic_group={topic_group!r}，可选：{sorted(TOPIC_PROFILES)}")
    if not identity:
        raise ValueError(f"设备标识为空，{key} 需要 {profile.identity_type}")

    return DeviceTopics(
        group=key,
        identity=str(identity),
        identity_type=identity_type or profile.identity_type,
        report=profile.report.format(id=identity),
        result=profile.result.format(id=identity),
        command=profile.command.format(id=identity),
        has_result=profile.has_result if has_result is None else bool(has_result),
        qos_report=profile.qos_report,
        qos_command=profile.qos_command,
        qos_result=profile.qos_result,
    )


def build_topics_for(device, has_result: Optional[bool] = None) -> DeviceTopics:
    """便捷入口：直接传 ``DeviceConfig``（或任何有 topic_group / identity() 的对象）。"""
    group = getattr(device, "topic_group", None) or infer_topic_group(device.vendor, device.chip)
    identity = device.identity() if callable(getattr(device, "identity", None)) else str(device.identity)
    return build_topics(
        group,
        identity,
        identity_type=getattr(device, "identity_type", "") or None,
        has_result=getattr(device, "ack_enabled", None) if has_result is None else has_result,
    )
