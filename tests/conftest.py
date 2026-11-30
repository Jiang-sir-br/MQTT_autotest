"""pytest 公共 fixture / 命令行参数。

命令行参数
----------
``--env test|stag|prod``     指定环境（默认取 env.yaml 的 default_env 或 MQTT_ENV）
``--device id1,id2``         只跑指定设备
``--vendor 云卡,拓昌``        只跑指定厂商
``--protocol zte,unisoc``    只跑指定协议
``--report-timeout 90``      覆盖等待上报超时(s)
``--ack-timeout 30``         覆盖等待回执超时(s)
``--allow-dangerous``        允许在高危环境（生产）执行重启/恢复出厂/关机/OTA
``--run-slow``               执行耗时用例（如上报间隔观测）
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config_loader import DeviceConfig, EnvConfig, load_devices, load_env  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from core.mqtt_client import MQTTTestClient  # noqa: E402
from core.topic_builder import DeviceTopics, build_topics_for  # noqa: E402
from core.validator import validate_report  # noqa: E402

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("mqtt_auto.conftest")

_APP: Dict[str, object] = {"ready": False}
_REPORT_CACHE: Dict[str, Optional[object]] = {}


def _csv(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    return [x.strip() for x in str(value).split(",") if x.strip()]


def _opt(config, name: str, default=None):
    """读取命令行参数；选项未注册时安全返回默认值。"""
    try:
        return config.getoption(name, default=default)
    except (ValueError, AttributeError):
        return default


def _app(config) -> Dict[str, object]:
    if _APP.get("ready"):
        return _APP

    env: EnvConfig = load_env(_opt(config, "--env"))
    devices: List[DeviceConfig] = load_devices(
        ids=_csv(_opt(config, "--device")),
        vendors=_csv(_opt(config, "--vendor")),
        protocols=_csv(_opt(config, "--protocol")),
    )
    rt, at = _opt(config, "--report-timeout"), _opt(config, "--ack-timeout")
    for dev in devices:
        dev.report_timeout = float(rt) if rt else (dev.report_timeout or env.report_timeout)
        dev.ack_timeout = float(at) if at else (dev.ack_timeout or env.ack_timeout)

    _APP.update(
        ready=True,
        env=env,
        devices=devices,
        allow_dangerous=bool(_opt(config, "--allow-dangerous", False)),
        run_slow=bool(_opt(config, "--run-slow", False)),
    )
    log.info("运行环境：%s，设备数：%d", env, len(devices))
    return _APP


def pytest_configure(config):
    """把环境信息写入 HTML 报告元数据。"""
    try:
        env = load_env(_opt(config, "--env"))
        meta = getattr(config, "_metadata", None)
        if isinstance(meta, dict):
            meta["MQTT 环境"] = f"{env.name} ({env.broker})"
            meta["鉴权"] = env.username or "无鉴权"
    except Exception as exc:  # noqa: BLE001
        log.debug("写入报告元数据失败：%s", exc)


def pytest_generate_tests(metafunc):
    """按设备清单对 ``device`` fixture 做参数化。"""
    if "device" in metafunc.fixturenames:
        devices = _app(metafunc.config)["devices"]  # type: ignore[index]
        metafunc.parametrize(
            "device",
            devices,
            ids=[d.id for d in devices],  # type: ignore[union-attr]
            scope="function",
        )


# ---------------------------------------------------------------- fixture
@pytest.fixture(scope="session")
def app(request) -> Dict[str, object]:
    return _app(request.config)


@pytest.fixture(scope="session")
def env_config(app) -> EnvConfig:
    return app["env"]  # type: ignore[return-value]


@pytest.fixture(scope="session")
def devices(app) -> List[DeviceConfig]:
    return app["devices"]  # type: ignore[return-value]


@pytest.fixture(scope="function")
def topics(device: DeviceConfig) -> DeviceTopics:
    tp = build_topics_for(device)
    log.info("设备 %s Topic：%s", device.id, tp)
    return tp


@pytest.fixture(scope="function")
def mqtt_client(device: DeviceConfig, env_config: EnvConfig, topics: DeviceTopics):
    """每个用例独立连接，并订阅该设备的 上报(QOS2) + 回执(QOS1)。"""
    client = MQTTTestClient(
        host=env_config.host,
        port=env_config.port,
        username=env_config.username,
        password=env_config.password,
        client_id_prefix=env_config.client_id_prefix,
        keepalive=env_config.keepalive,
        transport=env_config.transport,
        share_group_start=env_config.share_group_start,
        normalize_leading_slash=env_config.normalize_leading_slash,
    )
    client.connect(timeout=env_config.connect_timeout)
    try:
        client.subscribe(topics.report, qos=topics.qos_report, shared=True)
        if topics.has_result:
            client.subscribe(topics.result, qos=topics.qos_result, shared=True)
    except Exception:
        client.disconnect()
        raise
    yield client
    client.disconnect()


@pytest.fixture(scope="function")
def report_message(device: DeviceConfig, topics: DeviceTopics, mqtt_client: MQTTTestClient):
    """等待一条上报（同一设备跨用例复用，避免重复等待 60s 上报周期）。"""
    if device.id in _REPORT_CACHE:
        return _REPORT_CACHE[device.id]

    log.info("[%s] 等待设备上报，超时 %.0fs ...", device.id, device.report_timeout)
    msg = mqtt_client.wait_for_message(
        topic=topics.report,
        timeout=float(device.report_timeout or 90),
        predicate=lambda m: isinstance(getattr(m, "json_obj", None), dict),
        description="设备数据上报",
    )
    _REPORT_CACHE[device.id] = msg
    return msg


@pytest.fixture(scope="function")
def report_payload(report_message, device):
    if report_message is None:
        pytest.fail(
            f"[{device.id}] {device.report_timeout}s 内未收到任何上报，"
            f"请确认设备在线、SN/IMEI 配置正确、topic 前缀匹配"
        )
    payload = report_message.json_obj
    assert isinstance(payload, dict), f"上报不是 JSON 对象：{report_message.text[:300]}"
    return payload


@pytest.fixture(scope="function")
def validation_opts(device: DeviceConfig) -> Dict[str, object]:
    """按设备配置产出校验参数（兼容真实固件与规范的差异）。"""
    return {
        "numeric_ok": bool(device.lenient_type),
        "allow_missing": bool(device.allow_missing),
    }


@pytest.fixture(scope="function")
def report_result(report_payload, validation_opts):
    """全量校验结果（带设备兼容开关）。"""
    return validate_report(report_payload, **validation_opts)


# ---------------------------------------------------------------- 辅助
def dangerous_allowed(request) -> bool:
    """高危指令是否允许执行。"""
    app_ = _app(request.config)
    if app_["allow_dangerous"]:
        return True
    return not bool(app_["env"].dangerous)  # type: ignore[union-attr]


def run_slow(request) -> bool:
    return bool(_app(request.config)["run_slow"])


def attach(record_property, key: str, value: object, limit: int = 1500) -> None:
    """把关键信息写入 HTML 报告的 Extra 区（超长自动截断）。"""
    text = str(value)
    if len(text) > limit:
        text = text[:limit] + f"...<+{len(text) - limit}chars>"
    try:
        record_property(key, text)
    except Exception:  # noqa: BLE001
        pass
