"""MQTT 客户端自动重连 离线单元测试（不连真实 broker）。

背景：实测长连接约每 20 分钟会被 broker 踢下线一次。为此客户端内置两条路径：
* 定时主动重连（reconnect_interval，默认 1200s）
* 掉线自愈（auto_recover，退避重试）

本文件用一个**假的 paho client 替换真实 socket**，验证：
* 到点会自动重连，且重连后**按原 sub_topic（含 $share/groupN 组号）恢复订阅**
* 掉线后能被自动拉起
* 主动 disconnect 后不会被自愈线程拉起来
* 重连失败有提示、状态可控
* 回调（on_status / after_reconnect）被正确调用
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import mqtt_client as mqtt_mod  # noqa: E402
from core.mqtt_client import MQTTTestClient  # noqa: E402

pytestmark = pytest.mark.offline


# ---------------------------------------------------------------- 假 paho client
class _Info:
    """paho 的 MQTTMessageInfo 替身。"""

    @property
    def is_published(self) -> bool:
        return True

    def wait_for_publish(self, timeout: float | None = None) -> None:
        return None


class _FakeClient:
    """假客户端：connect/subscribe 立即成功，不产生任何网络流量。

    构造签名兼容 paho 1.x / 2.x（忽略全部参数），这样可以直接替换
    ``paho.mqtt.client.Client``，让被测的 ``_new_client()`` 走真实代码路径
    （回调挂载、参数传递都保持原样）。
    """

    def __init__(self, *args, **kwargs) -> None:
        self.connects = 0
        self.subscribes: list = []
        self.publishes: list = []
        self.disconnects = 0
        self._mid = 0

    # paho 回调由 MQTTTestClient 以属性方式挂载，这里只需调用即可
    def username_pw_set(self, username, password) -> None:
        pass

    def connect(self, host, port, keepalive) -> None:
        self.connects += 1
        self.on_connect(self, None, {}, 0)          # rc=0 -> 视为连接成功

    def loop_start(self) -> None:
        pass

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        self.disconnects += 1
        self.on_disconnect(self, None, 0)

    def subscribe(self, topic, qos):
        self._mid += 1
        mid = self._mid
        self.subscribes.append((topic, qos))
        self.on_subscribe(self, None, mid, [qos])   # 立即 SUBACK
        return 0, mid

    def publish(self, topic, payload, qos=0, retain=False):
        self.publishes.append((topic, payload, qos, retain))
        return _Info()


@pytest.fixture
def make(monkeypatch):
    """构造一个「假连接」的 MQTTTestClient；测试结束释放看门狗线程。"""
    clients: list = []
    fakes: list = []

    def _make(**kw) -> MQTTTestClient:
        def factory(*_a, **_k):
            fake = _FakeClient()
            fakes.append(fake)
            return fake

        monkeypatch.setattr(mqtt_mod.mqtt, "Client", factory)
        c = MQTTTestClient(host="127.0.0.1", port=1883, **kw)
        clients.append(c)
        return c

    yield _make, fakes

    for c in clients:
        try:
            c.disconnect(wait=False)
        except Exception:  # noqa: BLE001
            pass


def _wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


# ---------------------------------------------------------------- 恢复订阅
def test_reconnect_restores_same_share_group(make):
    """重连必须复用原 sub_topic（含组号），否则组号漂移会造成重复/漏投递。"""
    mk, fakes = make
    c = mk(reconnect_interval=0, auto_recover=False)
    c.connect(timeout=2)
    sub = c.subscribe("dev/abc/report", qos=1, shared=True)
    assert sub.startswith("$share/group"), sub
    before = list(fakes[0].subscribes)

    assert c.reconnect(timeout=2, reason="单测") is True

    assert fakes[1].subscribes == before          # 同一个共享订阅 topic
    assert c.reconnect_count == 1
    assert c.client_id.endswith("-r1")            # 新 client_id 避免新旧会话互踢
    assert fakes[0].disconnects == 1              # 旧连接确实被拆掉


def test_reconnect_restores_multiple_subscriptions(make):
    mk, fakes = make
    c = mk(reconnect_interval=0, auto_recover=False)
    c.connect(timeout=2)
    c.subscribe("dev/abc/report", qos=1, shared=True)
    c.subscribe("dev/abc/result", qos=1, shared=True)
    c.reconnect(timeout=2)
    assert [t for t, _ in fakes[1].subscribes] == [t for t, _ in fakes[0].subscribes]


def test_shared_subscribe_strips_leading_slash(make):
    """前导斜杠的 topic（tc/hs 族）共享订阅不得出现双斜杠。

    实测：$share/groupN//tc/device/out/xxx 的空第一级在 broker 上匹配不到
    设备上报，因此拼 $share 前缀时必须剥掉 topic 的前导 /。
    """
    mk, fakes = make
    c = mk(reconnect_interval=0, auto_recover=False)
    c.connect(timeout=2)
    sub = c.subscribe("/tc/device/out/601141000633", qos=2, shared=True)
    assert sub.startswith("$share/group"), sub
    assert sub.endswith("/tc/device/out/601141000633"), sub
    assert "//" not in sub
    # 重连后恢复的订阅同样不含双斜杠
    c.reconnect(timeout=2, reason="单测")
    assert [t for t, _ in fakes[1].subscribes] == [sub]
    assert all("//" not in t for t, _ in fakes[1].subscribes)


def test_leading_slash_queue_matching():
    """内部分发匹配：订阅 /tc/... 时，设备发布 tc/...（无前导斜杠）必须能投递。

    真实事故：broker 侧已按剥斜杠的 filter 收到消息（mqtt_received 有日志），
    但本地队列仍用带斜杠的 filter 匹配，消息被静默丢弃（一直等待超时）。
    """
    import queue as _queue

    class _RawMsg:
        topic = "tc/device/out/601141000633"
        payload = b'{"api_version": "1.0"}'
        qos = 0
        retain = False
        dup = False

    c = MQTTTestClient(host="127.0.0.1", port=1883)
    c._queues["/tc/device/out/601141000633"] = _queue.Queue()
    c._on_message(None, None, _RawMsg())
    msg = c._queues["/tc/device/out/601141000633"].get_nowait()
    assert msg.topic == "tc/device/out/601141000633"
    assert msg.json_obj == {"api_version": "1.0"}
    # 反向：订阅不带斜杠、设备带斜杠发布，同样能匹配
    c2 = MQTTTestClient(host="127.0.0.1", port=1883)
    c2._queues["tc/device/out/x"] = _queue.Queue()
    raw = _RawMsg()
    raw.topic = "/tc/device/out/x"
    c2._on_message(None, None, raw)
    assert c2._queues["tc/device/out/x"].qsize() == 1


def test_wait_for_message_leading_slash_topic():
    """wait_for_message(topic=/tc/...) 必须能等到设备实际发布的 tc/...。

    真实事故（第二道匹配门）：broker 侧订阅与队列投递都修好后，
    wait_for_message 内部的 _match 仍拿带斜杠的 topic 参数匹配无斜杠的
    msg.topic，匹配失败的消息被塞进 _pending 永远等不到 —— 表现为
    「MQTTX 有上报、日志有 mqtt_received，monitor 界面一直超时」。
    """
    import queue as _queue

    class _RawMsg:
        topic = "tc/device/out/601141000633"
        payload = b'{"api_version": "1.0"}'
        qos = 0
        retain = False
        dup = False

    c = MQTTTestClient(host="127.0.0.1", port=1883)
    c._queues["/tc/device/out/601141000633"] = _queue.Queue()
    c._on_message(None, None, _RawMsg())
    msg = c.wait_for_message(topic="/tc/device/out/601141000633", timeout=0.5)
    assert msg is not None, "带斜杠的等待参数匹配不到无斜杠的实际上报"
    assert msg.json_obj == {"api_version": "1.0"}

    # 反向：等待参数不带斜杠、实际 topic 带斜杠，同样要能等到
    c2 = MQTTTestClient(host="127.0.0.1", port=1883)
    c2._queues["tc/device/out/x"] = _queue.Queue()
    raw = _RawMsg()
    raw.topic = "/tc/device/out/x"
    c2._on_message(None, None, raw)
    msg2 = c2.wait_for_message(topic="tc/device/out/x", timeout=0.5)
    assert msg2 is not None


# ---------------------------------------------------------------- 定时重连
def test_watchdog_reconnects_when_due(make):
    mk, _ = make
    c = mk(reconnect_interval=0.3, auto_recover=False)   # 0.3s 便于快速验证
    c.connect(timeout=2)
    c.subscribe("t/#", qos=1, shared=False)
    assert _wait_until(lambda: c.reconnect_count >= 1, timeout=5), "看门狗未在到点后重连"
    # 重连后仍可用（新连接能继续 publish）
    c.publish("t/cmd", {"ping": 1}, qos=1)


def test_maybe_auto_reconnect_respects_interval(make):
    mk, _ = make
    c = mk(reconnect_interval=3600, auto_recover=False)
    c.connect(timeout=2)
    assert c.maybe_auto_reconnect() is False       # 未到期 -> 不动
    assert c.reconnect_count == 0
    c._connected_since = time.time() - 3601        # 伪造「已连满一个周期」
    assert c.maybe_auto_reconnect() is True
    assert c.reconnect_count == 1


# ---------------------------------------------------------------- 掉线自愈
def test_auto_recover_after_unexpected_drop(make):
    mk, fakes = make
    c = mk(reconnect_interval=0, auto_recover=True)
    c.connect(timeout=2)
    c._on_disconnect(fakes[0], None, 0)            # 模拟 broker 踢掉连接
    assert not c.is_connected
    assert _wait_until(lambda: c.is_connected, timeout=5), "掉线后未自动重连"
    assert c.reconnect_count == 1


def test_disconnect_stops_auto_recover(make):
    """主动 disconnect 是「不用了」，不应被自愈线程重新拉起。"""
    mk, _ = make
    c = mk(reconnect_interval=0, auto_recover=True)
    c.connect(timeout=2)
    c.disconnect(wait=True)
    c._on_disconnect(None, None, 0)
    time.sleep(1.5)
    assert c.reconnect_count == 0
    assert not c.is_connected


# ---------------------------------------------------------------- 失败与回调
def test_reconnect_failure_is_reported(make):
    mk, _ = make
    msgs: list = []
    c = mk(reconnect_interval=0, auto_recover=False, on_status=msgs.append)
    c.connect(timeout=2)

    def _boom():
        raise RuntimeError("broker 不可达")

    c._new_client = _boom                           # type: ignore[assignment]
    assert c.reconnect(timeout=1) is False
    assert any("重连失败" in m for m in msgs)


def test_callbacks_are_invoked(make):
    mk, _ = make
    notices: list = []
    after: list = []
    c = mk(reconnect_interval=0, auto_recover=False,
           on_status=notices.append, after_reconnect=after.append)
    c.connect(timeout=2)
    c.reconnect(reason="单测")
    # after_reconnect 回调带「重连原因」，供业务层区分定时重连 / 掉线自愈
    assert after == ["单测"]
    assert any("重新连接" in m for m in notices)


def test_publish_after_reconnect_uses_new_connection(make):
    mk, fakes = make
    c = mk(reconnect_interval=0, auto_recover=False)
    c.connect(timeout=2)
    c.reconnect(timeout=2)
    c.publish("dev/abc/cmd", {"k": "v"}, qos=1)
    assert len(fakes[-1].publishes) == 1
    topic, payload, qos, _retain = fakes[-1].publishes[0]
    assert topic == "dev/abc/cmd" and qos == 1
    assert b"k" in payload


# ---------------------------------------------------------------- 首连自动重试
def test_connect_retries_then_succeeds(make, monkeypatch):
    """首连瞬时失败（网络抖动）应自动重试：前 2 次抛连接错误、第 3 次成功。"""
    from core.mqtt_client import MqttConnectionError

    mk, _fakes = make
    c = mk(reconnect_interval=0, auto_recover=False)
    calls = {"n": 0}

    def flaky(timeout):
        calls["n"] += 1
        if calls["n"] < 3:
            raise MqttConnectionError("连接 127.0.0.1:1883 失败：timed out")

    monkeypatch.setattr(c, "_establish_locked", flaky)
    c.connect(timeout=1, retries=2, retry_delay=0)     # 不等待，直接跑完重试
    assert calls["n"] == 3


def test_connect_raises_after_all_retries(make, monkeypatch):
    """重试耗尽仍失败：抛最后一次的 MqttConnectionError，尝试次数 = retries+1。"""
    from core.mqtt_client import MqttConnectionError

    mk, _fakes = make
    c = mk(reconnect_interval=0, auto_recover=False)
    calls = {"n": 0}

    def always_fail(timeout):
        calls["n"] += 1
        raise MqttConnectionError(f"连接失败 #{calls['n']}")

    monkeypatch.setattr(c, "_establish_locked", always_fail)
    with pytest.raises(MqttConnectionError):
        c.connect(timeout=1, retries=2, retry_delay=0)
    assert calls["n"] == 3


def test_main_catches_connection_error(monkeypatch, capsys):
    """CLI 子命令连接失败：main 捕获后打印排查建议并返回 1，不裸抛 traceback。"""
    import mqtt_debug
    from core.mqtt_client import MqttConnectionError

    def boom(_args):
        raise MqttConnectionError("连接 47.92.101.33:1883 失败：timed out")

    monkeypatch.setattr(mqtt_debug, "cmd_watch", boom)
    rc = mqtt_debug.main(["watch", "--group", "dl_yc", "--sn", "test"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "连接 MQTT 服务器失败" in out
    assert "排查建议" in out


def test_suppress_interrupt_blocks_sigint_and_restores():
    """落盘阶段屏蔽 Ctrl+C：进入时 SIGINT 被设为 SIG_IGN，退出后恢复原处理器。

    回归：用户在保存 Excel 时再次按 Ctrl+C，信号处理器 raise KeyboardInterrupt，
    打断 zip 写入导致 xlsx 损坏并裸抛 traceback。
    """
    import signal as _signal
    import mqtt_debug

    # 先注册一个自定义处理器（模拟 _install_interrupt_guard 的 _handler）
    def _dummy(signum, frame):
        raise KeyboardInterrupt

    if hasattr(_signal, "SIGINT"):
        _signal.signal(_signal.SIGINT, _dummy)
        orig = _signal.getsignal(_signal.SIGINT)
        assert orig is _dummy

        with mqtt_debug._suppress_interrupt():
            assert _signal.getsignal(_signal.SIGINT) is _signal.SIG_IGN

        # 退出后恢复
        assert _signal.getsignal(_signal.SIGINT) is _dummy
