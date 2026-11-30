# -*- coding: utf-8 -*-
"""MQTT 客户端缓冲 / 投递语义单测（纯离线，不连 broker）。

重点回归两个曾经踩过的坑：

1. **重复投递** —— 早期实现把一条消息同时写进 ``_all`` 与订阅队列，
   而 ``wait_for_message`` 先消费 ``_all`` 再消费队列，导致同一条消息被
   返回两次（实测表现为「30 分钟上报 2 条」变成「4 条」、平均间隔 0.0s）。
2. **过滤报文丢失** —— 被谓词（如回执 cmd 匹配）过滤掉的报文不能丢，
   必须能在后续带其它谓词的等待中匹配到。
"""
from __future__ import annotations

import queue
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.mqtt_client import MQTTTestClient  # noqa: E402

pytestmark = pytest.mark.offline


def _client() -> MQTTTestClient:
    """构造一个不连接的客户端，并注册一个订阅过滤器。"""
    c = MQTTTestClient(host="127.0.0.1", port=1883, client_id="unit_test")
    c._queues["dev/out/#"] = queue.Queue()
    return c


def _deliver(c: MQTTTestClient, topic: str, payload: bytes, **flags) -> None:
    """模拟 paho 回调投递一条报文。"""
    fake = types.SimpleNamespace(
        topic=topic, payload=payload,
        qos=flags.get("qos", 0),
        retain=flags.get("retain", False),
        dup=flags.get("dup", False),
    )
    c._on_message(None, None, fake)


def test_single_delivery_no_duplicate():
    """一条报文只能被 wait_for_message 取到一次。"""
    c = _client()
    _deliver(c, "dev/out/SN1", b"hello")
    first = c.wait_for_message(topic="dev/out/#", timeout=0.3)
    assert first is not None and first.text == "hello"
    # 关键断言：第二次必须为空（修复前这里会再返回同一条）
    assert c.wait_for_message(topic="dev/out/#", timeout=0.3) is None


def test_two_messages_yield_exactly_two():
    """两条不同报文 -> 恰好取到两条，不多不少。"""
    c = _client()
    _deliver(c, "dev/out/SN1", b"a")
    _deliver(c, "dev/out/SN1", b"b")
    got = []
    while (m := c.wait_for_message(topic="dev/out/#", timeout=0.2)) is not None:
        got.append(m.text)
        if len(got) > 5:                       # 死循环保护
            break
    assert got == ["a", "b"]


def test_message_arriving_before_wait_is_not_lost():
    """等待前已到达的消息仍在队列里，不会丢。"""
    c = _client()
    _deliver(c, "dev/out/SN1", b"early")
    m = c.wait_for_message(topic="dev/out/#", timeout=1.0)
    assert m is not None and m.text == "early"


def test_dup_and_retain_flags_are_exposed():
    """DUP / RETAIN 标志要透出，便于排查重复与保留消息。"""
    c = _client()
    _deliver(c, "dev/out/SN1", b"x", dup=True, retain=True, qos=2)
    m = c.wait_for_message(topic="dev/out/#", timeout=0.3)
    assert m is not None and m.dup is True and m.retain is True and m.qos == 2


def test_filtered_message_is_kept_in_pending():
    """被谓词过滤掉的报文进入暂存区，后续带其它谓词仍能匹配。"""
    c = _client()
    _deliver(c, "dev/out/SN1", b'{"cmd":"simSwitch","result":"1"}')
    _deliver(c, "dev/out/SN1", b'{"cmd":"ssid_pwd","result":"1"}')

    # 先找 simSwitch —— 不匹配的 ssid_pwd 会被暂存
    first = c.wait_for_message(
        topic="dev/out/#", timeout=0.3,
        predicate=lambda m: (m.json_obj or {}).get("cmd") == "simSwitch")
    assert first is not None

    # 再找 ssid_pwd —— 必须能命中（修复前该报文会被丢弃）
    second = c.wait_for_message(
        topic="dev/out/#", timeout=0.3,
        predicate=lambda m: (m.json_obj or {}).get("cmd") == "ssid_pwd")
    assert second is not None, "被过滤的报文不应丢失"
    assert (second.json_obj or {}).get("cmd") == "ssid_pwd"


def test_clear_buffer_removes_pending_and_queued():
    """clear_buffer 必须同时清空队列、历史与暂存区。"""
    c = _client()
    _deliver(c, "dev/out/SN1", b"a")
    _deliver(c, "dev/out/SN1", b"b")
    # 先制造一条暂存报文
    c.wait_for_message(topic="dev/out/#", timeout=0.2,
                       predicate=lambda m: m.text == "not-exist")
    c.clear_buffer("dev/out/#")
    assert c.wait_for_message(topic="dev/out/#", timeout=0.2) is None
    assert c.snapshot() == []


def test_topic_wildcard_matching():
    from core.mqtt_client import _topic_matches

    assert _topic_matches("dev/out/#", "dev/out/SN1")
    assert _topic_matches("dev/+/SN1", "dev/out/SN1")
    assert not _topic_matches("dev/out/#", "dev/in/SN1")
    assert _topic_matches("dev/out/SN1", "dev/out/SN1")


def test_shared_subscription_group_is_unique():
    """同一客户端内多次订阅必须拿到不同的共享组号（避免互相抢消息）。"""
    c = _client()
    g1 = c._next_group()
    g2 = c._next_group()
    g3 = c._next_group()
    assert len({g1, g2, g3}) == 3
    assert all(g.startswith("$share/group") for g in (g1, g2, g3))


def test_wait_slice_is_signal_responsive():
    """阻塞分片必须 ≤0.5s，否则 Windows 下「点击终止程序」无法在合理时间内
    被 Python 转换成 KeyboardInterrupt，汇总结果会丢失（退出码 0xC000013A）。

    这里不测真实信号，只锁住分片常量——它是中断路径可用的前提。
    """
    import re
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "core" / "mqtt_client.py"
    text = src.read_text(encoding="utf-8")
    m = re.search(r"slice_\s*=\s*min\(\s*([0-9.]+)\s*,\s*remaining\s*\)", text)
    assert m, "未找到分片阻塞写法 slice_ = min(<n>, remaining)"
    assert float(m.group(1)) <= 0.5, f"分片 {m.group(1)}s 过长，信号响应会退化"


def test_wait_timeout_comes_from_caller():
    """整体等待时长由调用方 timeout 决定，不受分片大小影响。

    验证：分片 0.5s、要求 1.2s 超时，实测耗时应接近 1.2s（允许 ±0.35s）。
    """
    import time as _time

    c = _client()
    t0 = _time.time()
    assert c.wait_for_message(topic="dev/out/#", timeout=1.2) is None
    elapsed = _time.time() - t0
    assert 0.9 <= elapsed <= 1.7, f"实际等待 {elapsed:.2f}s，与 timeout=1.2s 不符"
