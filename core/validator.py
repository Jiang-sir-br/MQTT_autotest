"""校验模块：上报字段校验 + 指令回执校验。

上报校验
--------
* 43 个必检字段必须存在且为字符串
* currentTime  ``^\\d{14}$``
* macaddress   ``^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$``
* capacity     0~100
* connected_num 0~8
* wifiStatus   0/1/2
* mainSim      1/2/3/4
* connected_info 可解析为 JSON 数组

除「硬规则」外另有一批「软规则」（warning），如流量字段为数字、boot_time 14 位等，
只提示不判失败，避免不同厂商实现差异导致误报。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------- 字段定义
REQUIRED_FIELDS: Tuple[str, ...] = (
    "imei", "iccid", "us", "ds", "speed_limit_up", "speed_limit_down", "rsrp",
    "mainSim", "dualSim", "wifiStatus", "currentTime", "tem", "mnc", "lac",
    "cell_id", "ssid", "password", "connected_num", "softwareversion",
    "devicemodel", "macaddress",
    "card1_daily_flow", "card1_monthly_flow",
    "card2_daily_flow", "card2_monthly_flow",
    "card3_daily_flow", "card3_monthly_flow",
    "card4_daily_flow", "card4_monthly_flow",
    "network_status", "sn", "boot_time", "capacity", "connected_list",
    "connected_info", "login_name", "login_pwd", "max_connection",
    "wifi_encryption", "wifi_sleep_flag", "wifi_sleep_time", "network_mode",
    "wifi_channel",
)

# (字段, 正则, 是否硬规则)
_REGEX_RULES: Tuple[Tuple[str, str, bool], ...] = (
    ("currentTime", r"^\d{14}$", True),
    ("macaddress", r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", True),
    ("boot_time", r"^\d{14}$", False),
    ("imei", r"^\d{15}$", False),
    ("sn", r"^\S+$", False),
)

# (字段, 最小值, 最大值, 是否硬规则)
_RANGE_RULES: Tuple[Tuple[str, int, int, bool], ...] = (
    ("capacity", 0, 100, True),
    ("connected_num", 0, 8, True),
)

# (字段, 允许值集合, 是否硬规则)
_ENUM_RULES: Tuple[Tuple[str, Tuple[str, ...], bool], ...] = (
    ("wifiStatus", ("0", "1", "2"), True),
    ("mainSim", ("1", "2", "3", "4"), True),
    ("wifi_sleep_flag", ("0", "1"), False),
    ("network_status", ("0", "1", "2", "3", "4"), False),
)

# (字段, 是否硬规则) —— 必须能 json.loads 成数组
_JSON_ARRAY_RULES: Tuple[Tuple[str, bool], ...] = (
    ("connected_info", True),
    ("connected_list", False),
)
# 允许固件直接发数组（而非 JSON 字符串）的字段
_ARRAY_FIELDS = {name for name, _ in _JSON_ARRAY_RULES}

# 软规则：应为数字字符串
_NUMERIC_FIELDS_SOFT: Tuple[str, ...] = (
    "us", "ds", "speed_limit_up", "speed_limit_down", "rsrp", "tem", "mnc", "lac",
    "cell_id", "connected_num", "capacity", "max_connection", "wifi_sleep_time",
    "wifi_channel", "card1_daily_flow", "card1_monthly_flow",
    "card2_daily_flow", "card2_monthly_flow",
    "card3_daily_flow", "card3_monthly_flow",
    "card4_daily_flow", "card4_monthly_flow",
)


@dataclass
class ValidationResult:
    ok: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    data: Dict[str, Any] = field(default_factory=dict)

    def fail(self, msg: str) -> None:
        self.ok = False
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    @property
    def summary(self) -> str:
        return f"ok={self.ok} errors={len(self.errors)} warnings={len(self.warnings)}"

    def raise_for_errors(self) -> "ValidationResult":
        if not self.ok:
            raise AssertionError("上报校验失败：\n  - " + "\n  - ".join(self.errors))
        return self


def _is_num(text: str) -> bool:
    try:
        float(text)
        return True
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- 上报校验
def validate_report(
    payload: Any,
    strict: bool = True,
    numeric_ok: bool = False,
    allow_missing: bool = False,
) -> ValidationResult:
    """校验一条设备上报。``payload`` 为已解析的 dict。

    :param strict:        False 时所有硬错误降级为 warning（不判失败）
    :param numeric_ok:    True 时 int/float 视同合法字符串（实测固件大量字段发 int）
    :param allow_missing: True 时"字段缺失"只告警不判失败（兼容不同固件覆盖度）
    """
    result = ValidationResult(ok=True, data=payload if isinstance(payload, dict) else {})

    if not isinstance(payload, dict):
        result.fail(f"上报数据不是 JSON 对象，实际类型：{type(payload).__name__}")
        return result

    def _as_text(value: Any) -> str:
        """数值按 numeric_ok 归一成字符串后再参与正则/范围校验。"""
        if isinstance(value, str):
            return value
        if numeric_ok and isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return value if isinstance(value, str) else value

    # 1) 必检字段存在性 + 字符串类型
    for name in REQUIRED_FIELDS:
        if name not in payload:
            msg = f"缺少必检字段：{name}"
            (result.warn if allow_missing else result.fail)(msg)
            continue
        value = payload[name]
        if isinstance(value, str):
            continue
        if numeric_ok and isinstance(value, (int, float)) and not isinstance(value, bool):
            result.warn(f"字段 {name} 协议要求字符串，实际为 {type(value).__name__}={value!r}（已按数值兼容）")
            continue
        if isinstance(value, list) and name in _ARRAY_FIELDS:
            result.warn(f"字段 {name} 协议要求字符串，实际为 list（已按 JSON 数组兼容）")
            continue
        result.fail(f"字段 {name} 应为字符串，实际：{type(value).__name__}={value!r}")

    # 2) 正则
    for name, pattern, hard in _REGEX_RULES:
        value = payload.get(name)
        if value is None:
            continue
        if not re.match(pattern, str(value)):
            msg = f"字段 {name} 不满足格式 {pattern}，实际：{value!r}"
            (result.fail if hard else result.warn)(msg)

    # 3) 数值范围
    for name, low, high, hard in _RANGE_RULES:
        value = payload.get(name)
        if value is None:
            continue
        if not _is_num(str(value)):
            msg = f"字段 {name} 应为数字字符串，实际：{value!r}"
            (result.fail if hard else result.warn)(msg)
            continue
        num = float(value)
        if not (low <= num <= high):
            msg = f"字段 {name} 应介于 {low}~{high}，实际：{value!r}"
            (result.fail if hard else result.warn)(msg)

    # 4) 枚举
    for name, allowed, hard in _ENUM_RULES:
        value = payload.get(name)
        if value is None:
            continue
        if str(value) not in allowed:
            msg = f"字段 {name} 应属于 {allowed}，实际：{value!r}"
            (result.fail if hard else result.warn)(msg)

    # 5) JSON 数组
    for name, hard in _JSON_ARRAY_RULES:
        value = payload.get(name)
        if value is None:
            continue
        if isinstance(value, list):      # 固件直接发数组也算合规
            continue
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError) as exc:
            msg = f"字段 {name} 无法解析为 JSON：{exc}，实际：{str(value)[:120]!r}"
            (result.fail if hard else result.warn)(msg)
            continue
        if not isinstance(parsed, list):
            msg = f"字段 {name} 应为 JSON 数组，实际类型：{type(parsed).__name__}"
            (result.fail if hard else result.warn)(msg)

    # 6) 软规则：数字字段
    for name in _NUMERIC_FIELDS_SOFT:
        value = payload.get(name)
        if value is None or value == "":
            continue
        if not _is_num(str(value)):
            result.warn(f"字段 {name} 建议为数字字符串，实际：{value!r}")

    # 7) 业务一致性软校验
    try:
        if "connected_num" in payload and "connected_list" in payload:
            listed = json.loads(str(payload.get("connected_list") or "[]"))
            if isinstance(listed, list) and int(float(payload["connected_num"])) != len(listed):
                result.warn(
                    f"connected_num={payload['connected_num']} 与 connected_list 长度 {len(listed)} 不一致"
                )
    except (TypeError, ValueError):
        pass

    if not strict:  # 非严格模式：软/硬错误都降级为 warning
        result.warnings.extend(result.errors)
        result.errors = []
        result.ok = True

    return result


# ---------------------------------------------------------------- 回执校验
RECEIPT_REQUIRED = ("cmd", "result", "timeStamp")


def validate_receipt(payload: Any, expect_cmd: Optional[str] = None) -> ValidationResult:
    """校验指令回执 ``{"cmd":..,"result":"1","timeStamp":"20250109115545"}``。"""
    result = ValidationResult(ok=True, data=payload if isinstance(payload, dict) else {})

    if not isinstance(payload, dict):
        result.fail(f"回执不是 JSON 对象，实际：{type(payload).__name__}={str(payload)[:200]!r}")
        return result

    for name in RECEIPT_REQUIRED:
        if name not in payload:
            result.fail(f"回执缺少字段：{name}")

    if expect_cmd and str(payload.get("cmd")) != str(expect_cmd):
        result.fail(f"回执 cmd 不匹配：期望 {expect_cmd!r}，实际 {payload.get('cmd')!r}")

    code = str(payload.get("result", ""))
    if code not in ("0", "1"):
        result.fail(f"回执 result 取值非法（应为 0/1），实际：{code!r}")

    ts = str(payload.get("timeStamp", ""))
    if ts and not re.match(r"^\d{14}$", ts):
        result.fail(f"回执 timeStamp 应为 14 位数字，实际：{ts!r}")

    return result


def is_success_receipt(payload: Any, expect_cmd: Optional[str] = None) -> bool:
    """回执是否为成功（result == "1"）。"""
    if not isinstance(payload, dict):
        return False
    if str(payload.get("result")) != "1":
        return False
    if expect_cmd and str(payload.get("cmd")) != str(expect_cmd):
        return False
    return True
