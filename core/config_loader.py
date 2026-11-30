"""配置加载：env.yaml（环境）+ devices.yaml（设备清单）。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import yaml

from .logger import get_logger
from .topic_builder import (
    TOPIC_PROFILES,
    infer_topic_group,
    normalize_chip,
    normalize_vendor,
)

log = get_logger("config")

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
ENV_FILE = CONFIG_DIR / "env.yaml"
DEVICES_FILE = CONFIG_DIR / "devices.yaml"

# 芯片 -> 指令协议
_CHIP_PROTOCOL = {
    "中兴微": "zte",
    "ASR": "unisoc",
    "展锐": "unisoc",
    "云卡": "zte",     # 拓昌云卡沿用中兴微单层 JSON
    "SN通道": "zte",   # dl/sn 通道（测试环境）
}


class ConfigError(Exception):
    """配置错误。"""


@dataclass
class EnvConfig:
    name: str = "test"
    host: str = "127.0.0.1"
    port: int = 1883
    username: Optional[str] = None
    password: Optional[str] = None
    client_id_prefix: str = "mqtt_auto"
    keepalive: int = 60
    transport: str = "tcp"
    connect_timeout: int = 10
    share_group_start: Optional[int] = None
    normalize_leading_slash: bool = False
    dangerous: bool = False
    # 自动重连间隔（秒）。实测 broker 约每 20 分钟踢掉一次空闲长连接，
    # 因此默认 1200s 主动重连一次，把被动掉线变成可控动作；
    # 0 / 负数 = 关闭定时重连（掉线自愈仍保留，见 MQTTTestClient.auto_recover）。
    reconnect_interval: float = 1200.0
    # 全局默认超时
    report_timeout: float = 90
    ack_timeout: float = 30
    cmd_settle: float = 3

    @property
    def broker(self) -> str:
        return f"{self.host}:{self.port}"

    def __str__(self) -> str:  # pragma: no cover
        auth = "无鉴权" if not self.username else f"{self.username}/***"
        return f"env[{self.name}] {self.broker} ({auth})"


@dataclass
class DeviceConfig:
    id: str
    vendor: str = ""
    chip: str = ""
    protocol: str = ""        # zte / unisoc
    topic_group: str = ""     # dl_yc / tc_yc / hs / dt / tc
    identity_type: str = ""   # SN / IMEI
    sn: str = ""
    imei: str = ""
    # 恢复出厂验证用：默认 WiFi 名 Boorgeel-XXXXXX 的 XXXXXX 来源。
    #   sn        = 取 SN 后 6 位（多数设备）
    #   macaddress= 取设备上报字段 macaddress 后 6 位（部分设备以 wifimac 后 6 位命名，
    #              该 mac 即上报里的 macaddress 字段）
    wifi_id_source: str = "sn"
    enabled: bool = True
    ack_enabled: bool = True
    # 兼容开关：真实固件与协议规范不一致时打开（实测中兴微固件大量字段发 int、部分字段不上报）
    lenient_type: bool = False    # int/float 视同合法字符串
    allow_missing: bool = False   # 字段缺失只告警，不判失败
    # 流量统计模式（对所有厂家通用，按设备配置，不按厂商名硬编码）：
    #   absolute = 累计上报：上报值即「当日/当月累计流量」，直接比对相邻上报
    #              （当天/当月应递增不减少，日/月≤3000GB，过24点日清零、次月月清零）
    #   delta    = 差值上报：上报值是「本分钟增量(KB)」，工具侧维护累加计数器，
    #              跨日 0:00 清零日计数器、跨月 1 号 0:00 清零月计数器。
    #              （达诺云卡方案 card*_daily_flow / card*_monthly_flow 属此类）
    #   默认空串：未显式配置时由 _detect_flow_mode 回退为 delta（多数厂家为差值上报）。
    flow_mode: str = ""
    report_timeout: Optional[float] = None
    ack_timeout: Optional[float] = None
    tags: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.vendor = normalize_vendor(self.vendor)
        self.chip = normalize_chip(self.chip)
        if not self.protocol:
            self.protocol = _CHIP_PROTOCOL.get(self.chip, "zte")
        if not self.topic_group:
            self.topic_group = infer_topic_group(self.vendor, self.chip)
        if not self.identity_type:
            self.identity_type = TOPIC_PROFILES[self.topic_group].identity_type

    # -------------------------------------------------- 便捷属性
    def identity(self) -> str:
        """Topic 中 ``#`` 位置应填的值。"""
        value = self.sn if self.identity_type.upper() == "SN" else self.imei
        if not value:
            raise ConfigError(
                f"设备 {self.id} 需要 {self.identity_type}，但配置为空（sn={self.sn!r}, imei={self.imei!r}）"
            )
        return str(value)

    @property
    def summary(self) -> str:
        return (
            f"{self.id} | {self.vendor}/{self.chip} | proto={self.protocol} "
            f"| topic={self.topic_group} | {self.identity_type}={self.identity()}"
        )


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置根节点应为映射：{path}")
    return data


def list_envs(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """列出 env.yaml 中定义的所有环境（供交互菜单展示/选择）。

    返回按名字排序的列表，每项：name / host / port / dangerous / default。
    """
    data = _read_yaml(Path(path) if path else ENV_FILE)
    environments: Dict[str, Any] = data.get("environments") or {}
    default_env = data.get("default_env") or "test"
    out: List[Dict[str, Any]] = []
    for name in sorted(environments):
        raw = environments[name] or {}
        out.append({
            "name": name,
            "host": raw.get("host", "?"),
            "port": raw.get("port", 1883),
            "dangerous": bool(raw.get("dangerous", False)),
            "default": name == default_env,
        })
    return out


def load_env(env: Optional[str] = None, path: Optional[Path] = None) -> EnvConfig:
    """加载环境配置。优先级：入参 > 环境变量 MQTT_ENV > default_env。"""
    data = _read_yaml(Path(path) if path else ENV_FILE)
    defaults: Dict[str, Any] = data.get("defaults") or {}
    environments: Dict[str, Any] = data.get("environments") or {}

    name = env or os.environ.get("MQTT_ENV") or data.get("default_env") or "test"
    if name not in environments:
        raise ConfigError(f"未定义的环境 name={name!r}，可选：{sorted(environments)}")

    raw: Dict[str, Any] = dict(defaults)
    raw.update(environments[name] or {})
    raw["name"] = name

    valid = {f for f in EnvConfig.__dataclass_fields__}  # type: ignore[attr-defined]
    unknown = set(raw) - valid
    if unknown:
        log.warning("env.yaml 存在未知字段，已忽略：%s", sorted(unknown))

    cfg = EnvConfig(**{k: v for k, v in raw.items() if k in valid})
    log.info("加载环境配置：%s", cfg)
    return cfg


def _csv(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    return [x.strip() for x in str(value).split(",") if x.strip()]


def load_devices(
    path: Optional[Path] = None,
    ids: Optional[Sequence[str]] = None,
    vendors: Optional[Sequence[str]] = None,
    protocols: Optional[Sequence[str]] = None,
    only_enabled: bool = True,
) -> List[DeviceConfig]:
    """加载设备清单并按条件过滤。"""
    data = _read_yaml(Path(path) if path else DEVICES_FILE)
    raw_devices = data.get("devices") or []
    if not raw_devices:
        raise ConfigError(f"devices.yaml 中未配置任何设备：{path or DEVICES_FILE}")

    want_ids = set(ids or [])
    want_vendors = {normalize_vendor(v) for v in (vendors or [])}
    want_protocols = {p.lower() for p in (protocols or [])}

    devices: List[DeviceConfig] = []
    for item in raw_devices:
        try:
            dev = DeviceConfig(**{k: v for k, v in item.items() if k in DeviceConfig.__dataclass_fields__})
        except Exception as exc:  # noqa: BLE001
            raise ConfigError(f"设备配置解析失败：{item} -> {exc}") from exc

        if only_enabled and not dev.enabled:
            continue
        if want_ids and dev.id not in want_ids:
            continue
        if want_vendors and dev.vendor not in want_vendors:
            continue
        if want_protocols and dev.protocol not in want_protocols:
            continue
        if not dev.topic_group:
            continue
        devices.append(dev)

    for dev in devices:
        log.info("加载设备：%s", dev.summary)
    if not devices:
        log.warning("过滤后没有可用设备，请检查 devices.yaml 的 enabled / --device / --vendor 参数")
    return devices
