"""MQTT 自动化测试核心包（随身 WiFi 设备）。"""
from .config_loader import EnvConfig, DeviceConfig, load_env, load_devices
from .topic_builder import TopicProfile, DeviceTopics, TOPIC_PROFILES, build_topics, build_topics_for
from .command_builder import (
    CommandSpec,
    BuiltCommand,
    CommandNotApplicable,
    CATALOG,
    build_command,
    list_commands,
)
from .validator import (
    REQUIRED_FIELDS,
    ValidationResult,
    validate_report,
    validate_receipt,
    is_success_receipt,
)
from .mqtt_client import (
    MQTTTestClient,
    MqttMessage,
    MqttError,
    MqttConnectionError,
    QOS_REPORT,
    QOS_COMMAND,
    QOS_RESULT,
)

__all__ = [
    "EnvConfig", "DeviceConfig", "load_env", "load_devices",
    "TopicProfile", "DeviceTopics", "TOPIC_PROFILES", "build_topics", "build_topics_for",
    "CommandSpec", "BuiltCommand", "CommandNotApplicable", "CATALOG", "build_command", "list_commands",
    "REQUIRED_FIELDS", "ValidationResult", "validate_report", "validate_receipt", "is_success_receipt",
    "MQTTTestClient", "MqttMessage", "MqttError", "MqttConnectionError",
    "QOS_REPORT", "QOS_COMMAND", "QOS_RESULT",
]
