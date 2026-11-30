"""MQTT 客户端封装：连接、共享订阅、发布、消息缓冲与等待。

关键设计
--------
* **paho 1.x / 2.x 双兼容**：自动探测 ``CallbackAPIVersion``，回调统一用 ``*extra`` 收尾参数。
* **共享订阅**：``$share/group{N}/{topic}``，组号由客户端内部计数器递增，
  ``share_group_start=None`` 时使用随机起点，避免多机/多进程并发跑时组号冲突。
* **消息缓冲**：所有消息进 ``_all`` 环形缓冲（**仅作历史诊断**）+ 每个订阅过滤器的
  独立队列（**唯一投递来源**）。``wait_for_message`` 只从队列取，队列自带缓冲，
  因此既不会漏掉「等待前已到达」的消息，也不会出现同一条被返回两次的重复计数。
* **不丢过滤报文**：被谓词（如回执 cmd 匹配）过滤掉的报文进入 ``_pending`` 暂存区，
  供后续带其它谓词的等待继续匹配。
* **Topic 匹配**：自实现 ``_topic_matches``（支持 +/#），不依赖 paho 版本差异。

自动重连（应对实测「约 20 分钟被 broker 踢下线」）
------------------------------------------------
实测长连接约每 20 分钟会被断开一次。为此客户端内置两条自愈路径：

* **定时主动重连**：``reconnect_interval``（秒，默认 0=关闭；建议 1200=20 分钟）。
  到达间隔即主动断线重建，把被动掉线变成可控的主动重连。
* **断线自动恢复**：``auto_recover=True`` 时，非人为调用 :meth:`disconnect` 造成的
  掉线（broker 踢、网络抖动）由后台线程自动重连，失败按 5s→10s→…→30s 退避重试。

两条路径共用 :meth:`reconnect`，重连后会 **按原 topic（含 ``$share/groupN`` 组号）
重新订阅**，因此共享订阅组号不会漂移，也不会出现重复投递。
所有网络操作都串在 ``_conn_op_lock`` 下，与 publish/subscribe 互斥，不会重入。
"""
from __future__ import annotations

import json
import queue
import random
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import paho.mqtt.client as mqtt

from .logger import get_logger, short
from .topic_builder import QOS_COMMAND, QOS_REPORT, QOS_RESULT

try:  # paho-mqtt >= 2.0
    _CALLBACK_API_V2 = mqtt.CallbackAPIVersion.VERSION2  # type: ignore[attr-defined]
except AttributeError:  # paho-mqtt 1.x
    _CALLBACK_API_V2 = None

log = get_logger("mqtt")

__all__ = [
    "MqttMessage", "MQTTTestClient", "MqttError", "MqttConnectionError",
    "QOS_REPORT", "QOS_COMMAND", "QOS_RESULT",
]


class MqttError(Exception):
    """MQTT 基础异常。"""


class MqttConnectionError(MqttError):
    """连接失败 / 连接超时。"""


# ---------------------------------------------------------------- 消息对象
@dataclass
class MqttMessage:
    topic: str
    payload: bytes
    qos: int = 0
    retain: bool = False
    dup: bool = False          # MQTT DUP 标志：True 表示 broker 重发（QOS>0 重传）
    ts: float = field(default_factory=time.time)

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8", errors="replace")

    @property
    def json_obj(self) -> Optional[Any]:
        """解析 JSON；失败返回 None（不抛异常，便于做谓词过滤）。"""
        try:
            return json.loads(self.text)
        except Exception:
            return None

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.topic} => {short(self.text, 200)}"


def _topic_matches(sub_filter: str, topic: str) -> bool:
    """MQTT 通配符匹配（支持 ``+`` / ``#``）。"""
    if sub_filter == topic:
        return True
    s_parts = sub_filter.split("/")
    t_parts = topic.split("/")
    for i, part in enumerate(s_parts):
        if part == "#":
            return True
        if i >= len(t_parts):
            return False
        if part == "+":
            continue
        if part != t_parts[i]:
            return False
    return len(s_parts) == len(t_parts)


def _norm_leading_slash(topic: str) -> str:
    """剥掉 topic 的前导 ``/``。

    设备实际发布的 topic 与订阅 filter / 等待参数常差这一个前导斜杠
    （tc / hs 族尤其如此），所有本地匹配都必须先归一化再比较。
    """
    return topic[1:] if topic.startswith("/") else topic


# ---------------------------------------------------------------- 客户端
class MQTTTestClient:
    """测试侧 MQTT 客户端（非设备侧）。"""

    def __init__(
        self,
        host: str,
        port: int = 1883,
        username: Optional[str] = None,
        password: Optional[str] = None,
        client_id: Optional[str] = None,
        client_id_prefix: str = "mqtt_auto",
        keepalive: int = 60,
        transport: str = "tcp",
        share_group_start: Optional[int] = None,
        normalize_leading_slash: bool = False,
        reconnect_interval: float = 0.0,
        auto_recover: bool = True,
        on_status: Optional[Callable[[str], None]] = None,
        after_reconnect: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.client_id = client_id or f"{client_id_prefix}_{uuid.uuid4().hex[:12]}"
        self.keepalive = int(keepalive)
        self.transport = transport
        self.normalize_leading_slash = normalize_leading_slash

        # ---- 自动重连相关状态 ----
        self.reconnect_interval = float(reconnect_interval or 0.0)  # 秒；<=0 关闭定时重连
        self.auto_recover = bool(auto_recover)                      # 掉线自动拉起
        self.on_status = on_status                                  # 给终端看的状态回调
        self.after_reconnect = after_reconnect      # 重连成功后的业务补偿回调(带原因)
        self.reconnect_count = 0                                    # 累计成功重连次数
        self.last_reconnect_ts: float = 0.0                         # 上次重连成功的时刻
        self._client_id_base = self.client_id
        self._reconnect_seq = 0
        self._conn_op_lock = threading.RLock()   # 串行化：建连/断连/重连 vs publish/subscribe
        self._connected_since = 0.0              # 本次连接建立的时刻
        self._connect_timeout = 10.0
        self._stop_event = threading.Event()     # 置位后看门狗停止（含不再自愈）
        self._watchdog: Optional[threading.Thread] = None
        self._next_recover_at = 0.0              # 自愈重试的最早时刻（退避）
        self._recover_fail = 0

        start = share_group_start if share_group_start is not None else random.randint(1, 100000)
        self._group_seq = int(start) - 1
        self._group_lock = threading.Lock()

        self._client: Optional[mqtt.Client] = None
        self._connected = threading.Event()
        self._conn_error: Optional[str] = None
        self._subacks: set = set()
        self.last_granted_qos: list = []   # 最近一次 SUBACK 授予的 QOS 列表（调试用）
        self._all: Deque[MqttMessage] = deque(maxlen=2000)      # 历史记录（只读诊断用）
        self._pending: Deque[MqttMessage] = deque(maxlen=2000)  # 被谓词过滤掉、暂存的报文
        self._queues: Dict[str, queue.Queue] = {}
        self._subs: List[Tuple[str, str, int, Optional[str]]] = []
        self._lock = threading.RLock()

    # ------------------------------------------------------------ 生命周期
    def connect(self, timeout: float = 10.0, retries: int = 2,
                retry_delay: float = 3.0) -> "MQTTTestClient":
        """建立连接；失败自动重试 ``retries`` 次（应对瞬时网络波动）。

        * 共尝试 ``retries + 1`` 次，每次 ``timeout`` 秒超时；
        * 相邻两次尝试之间等待 ``retry_delay`` 秒；
        * 全部失败才抛 :class:`MqttConnectionError`（最后一次的异常）。
        """
        with self._conn_op_lock:
            self._connect_timeout = float(timeout)
            self._connected.clear()
            self._conn_error = None
            self._subacks.clear()
            attempts = max(1, int(retries) + 1)
            for attempt in range(1, attempts + 1):
                self._connected.clear()      # 上一轮残留的 on_connect 事件作废
                try:
                    self._establish_locked(timeout)
                    break
                except MqttConnectionError as exc:
                    if attempt >= attempts:
                        raise
                    log.warning("连接失败（第 %d/%d 次尝试）：%s；%.0fs 后重试",
                                attempt, attempts, exc, retry_delay)
                    print(f"    [重试] 连接失败（第 {attempt}/{attempts} 次尝试）"
                          f"，{retry_delay:.0f}s 后自动重试 ...")
                    time.sleep(retry_delay)
            self._connected_since = time.time()
            self._recover_fail = 0
            self._next_recover_at = 0.0
            self._stop_event.clear()
            self._start_watchdog_locked()
        return self

    def _new_client(self) -> mqtt.Client:
        """新建一个 paho client 并挂好回调（首次连接与每次重连都走这里）。"""
        if _CALLBACK_API_V2 is not None:
            client = mqtt.Client(
                callback_api_version=_CALLBACK_API_V2,  # type: ignore[call-arg]
                client_id=self.client_id,
                transport=self.transport,
            )
        else:
            client = mqtt.Client(client_id=self.client_id, transport=self.transport)

        if self.username:
            client.username_pw_set(self.username, self.password or "")

        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.on_subscribe = self._on_subscribe
        return client

    def _establish_locked(self, timeout: float) -> None:
        """建立 socket 连接并启动后台 loop（调用方须持有 ``_conn_op_lock``）。"""
        client = self._new_client()
        self._client = client
        log.info("连接 MQTT broker %s:%s (client_id=%s)", self.host, self.port, self.client_id)
        try:
            client.connect(self.host, self.port, keepalive=self.keepalive)
        except Exception as exc:
            self._client = None
            raise MqttConnectionError(f"连接 {self.host}:{self.port} 失败：{exc}") from exc

        client.loop_start()
        if not self._connected.wait(timeout):
            try:
                client.loop_stop()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
            raise MqttConnectionError(
                f"连接超时 {timeout}s：{self.host}:{self.port}（{self._conn_error or '无 reason code'}）"
            )
        log.info("MQTT 连接成功：%s:%s", self.host, self.port)

    def disconnect(self, wait: bool = True) -> None:
        """断开连接。

        wait=True  正常路径：等后台网络线程收尾（loop_stop 内部 join）。
        wait=False **中断路径专用**：只发 DISCONNECT 包并把循环标记为停止，
                   不做 join。原因：在 Ctrl+C / CTRL_BREAK 处理期间，如果用户
                   再按一次（或信号在 join 阻塞时重入），进程会被 Windows 直接
                   终止（退出码 0xC000013A），此时 stdout 缓冲区里的汇总结果
                   会整块丢失。中断场景下我们宁可留一个待回收的守护线程，
                   也要保证结果能打印出来。
        """
        # 先停看门狗再断连接：否则刚断开就被 auto_recover 拉起来，disconnect 形同无效。
        self._stop_event.set()
        if wait:
            wd = self._watchdog
            if wd is not None and wd.is_alive() and wd is not threading.current_thread():
                wd.join(timeout=2.0)
            self._watchdog = None

        if self._client is None:
            self._connected.clear()
            return
        try:
            self._client.disconnect()
        except Exception:  # noqa: BLE001 - 中断路径不因断连异常打断结果输出
            pass
        try:
            self._client.loop_stop()  # 置位 _thread 停止标志
            if wait:
                thread = getattr(self._client, "_thread", None)
                if thread is not None and thread.is_alive():
                    thread.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._connected.clear()
            log.info("MQTT 已断开：%s", self.client_id)

    # ------------------------------------------------------------ 自动重连
    def reconnect(self, timeout: Optional[float] = None, reason: str = "") -> bool:
        """主动重连：断开当前连接，重建会话并**恢复全部订阅**。

        * 复用原有 ``sub_topic``（含 ``$share/groupN`` 组号），组号不会漂移、
          也不会重复计数；
        * client_id 追加 ``-r{N}`` 后缀，避免与 broker 上尚未释放的旧会话互踢；
        * 整个动作串行在 ``_conn_op_lock`` 下，期间的 publish/subscribe 会等待而非并发。

        :return: True 重连成功；False 失败（保留旧状态，后续仍可重试）。
        """
        timeout = self._connect_timeout if timeout is None else float(timeout)
        if not self._conn_op_lock.acquire(timeout=max(1.0, timeout)):
            log.warning("重连跳过：连接操作被其它线程占用超过 %.0fs", timeout)
            return False
        try:
            subs = list(self._subs)
            self._teardown_locked()
            self._reconnect_seq += 1
            self.client_id = f"{self._client_id_base}-r{self._reconnect_seq}"
            try:
                self._establish_locked(timeout)
            except Exception as exc:  # noqa: BLE001
                log.warning("重连失败：%s", exc)
                self._connected_since = time.time()   # 重置计时，避免退避前反复重试
                self._notify(f"[MQTT] 重连失败：{exc}（稍后自动重试）")
                return False

            failed: List[str] = []
            for _topic, sub_topic, qos, _grp in subs:
                try:
                    self._subscribe_locked(sub_topic, qos)
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"{sub_topic}: {exc}")

            self._connected_since = time.time()
            self.last_reconnect_ts = self._connected_since
            self.reconnect_count += 1
            self._recover_fail = 0
            self._next_recover_at = 0.0
            tip = reason or "手动重连"
            msg = f"[MQTT] 已重新连接（{tip}），订阅已恢复 {len(subs) - len(failed)}/{len(subs)}"
            if failed:
                msg += f"；失败：{'; '.join(failed)}"
            log.info("MQTT 重连完成 reason=%s count=%d subs=%d", tip, self.reconnect_count, len(subs))
            self._notify(msg)
            if self.after_reconnect is not None:
                # 由业务层做补偿（如：豁免一次间隔判定、保留流量累计值继续累加）。
                try:
                    self.after_reconnect(tip)
                except Exception:  # noqa: BLE001
                    log.debug("after_reconnect 回调异常", exc_info=True)
            return True
        finally:
            self._conn_op_lock.release()

    def _teardown_locked(self) -> None:
        """拆掉当前连接（调用方须持有 ``_conn_op_lock``）。"""
        old = self._client
        if old is None:
            self._connected.clear()
            return
        try:
            old.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            old.loop_stop()  # 置位 _thread 停止标志
            thread = getattr(old, "_thread", None)
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        self._client = None
        self._connected.clear()
        self._subacks.clear()

    def maybe_auto_reconnect(self) -> bool:
        """空闲检查点：到点则重连。

        后台看门狗已经每秒巡检一次；本方法给「不想起线程 / 想在明确空闲点重连」
        的调用方一个同步入口（如 monitor/watch 主循环收不到消息的分支）。
        """
        iv = self.reconnect_interval
        if iv <= 0 or self._stop_event.is_set() or not self._connected.is_set():
            return False
        if self._connected_since and (time.time() - self._connected_since) >= iv:
            return self.reconnect(reason=f"每 {iv / 60:.0f} 分钟定时重连")
        return False

    def _notify(self, text: str) -> None:
        """把状态变化推给上层（如打印到终端）。回调异常不影响连接逻辑。"""
        if self.on_status is None:
            return
        try:
            self.on_status(text)
        except Exception:  # noqa: BLE001
            log.debug("on_status 回调异常", exc_info=True)

    # ---- 后台看门狗：① 定时重连 ② 掉线自愈 ----
    def _start_watchdog_locked(self) -> None:
        if self.reconnect_interval <= 0 and not self.auto_recover:
            return
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(
            target=self._watchdog_loop, name="mqtt-reconnect-wd", daemon=True
        )
        self._watchdog.start()

    def _watchdog_loop(self) -> None:
        # wait() 而非 sleep()：disconnect 后 stop_event 立刻置位，线程无需等满 1s 才退出。
        while not self._stop_event.wait(1.0):
            try:
                self._watchdog_once()
            except Exception:  # noqa: BLE001
                log.debug("重连看门狗异常", exc_info=True)

    def _watchdog_once(self) -> None:
        if self._stop_event.is_set():
            return
        now = time.time()

        # ---- ① 掉线自愈：非主动断开的连接丢失，按退避重连 ----
        if not self._connected.is_set():
            if not self.auto_recover or self._client is None:
                return
            if now < self._next_recover_at:
                return
            if self.reconnect(reason="检测到连接断开，自动重连"):
                return
            self._recover_fail += 1
            backoff = min(30.0, 5.0 * self._recover_fail)
            self._next_recover_at = time.time() + backoff
            log.warning("自动重连失败，%.0fs 后重试（累计 %d 次）", backoff, self._recover_fail)
            return

        # ---- ② 定时主动重连：把被动掉线变成可控的主动重连 ----
        iv = self.reconnect_interval
        if iv > 0 and self._connected_since and (now - self._connected_since) >= iv:
            if not self.reconnect(reason=f"每 {iv / 60:.0f} 分钟定时重连"):
                self._connected_since = time.time()   # 本次失败，推迟一个周期再试

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    def _ensure(self) -> mqtt.Client:
        if self._client is None or not self.is_connected:
            raise MqttError("MQTT 客户端未连接，请先调用 connect()")
        return self._client

    def __enter__(self) -> "MQTTTestClient":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.disconnect()

    # ------------------------------------------------------------ 回调
    def _on_connect(self, client, userdata, flags, *extra) -> None:
        rc = extra[0] if extra else 0
        failed = rc.is_failure if hasattr(rc, "is_failure") else (rc != 0)
        if failed:
            self._conn_error = f"connect rc={rc}"
            log.error("MQTT 连接被拒绝：%s", rc)
            self._connected.clear()
        else:
            self._conn_error = None
            self._connected.set()

    def _on_disconnect(self, client, userdata, *extra) -> None:
        rc = extra[0] if extra else 0
        self._connected.clear()
        if hasattr(rc, "is_failure") and rc.is_failure:
            log.warning("MQTT 异常断开：%s", rc)

    def _on_subscribe(self, client, userdata, mid, *extra) -> None:
        self._subacks.add(mid)
        granted = extra[0] if extra else []
        try:
            self.last_granted_qos = [int(getattr(x, "value", x)) for x in granted]
        except (TypeError, ValueError):
            self.last_granted_qos = list(granted) if isinstance(granted, (list, tuple)) else [granted]

    def _on_message(self, client, userdata, msg) -> None:
        message = MqttMessage(
            topic=msg.topic,
            payload=bytes(msg.payload) if msg.payload is not None else b"",
            qos=getattr(msg, "qos", 0),
            retain=bool(getattr(msg, "retain", False)),
            dup=bool(getattr(msg, "dup", False)),
        )
        # 把收到的 MQTT 消息以 JSON 形式记录到**日志文件**（DEBUG 级，不刷控制台；
        # 控制台的上报展示由上层按 MQTTX 风格打印，避免单行 payload 淹没输出）。
        payload = message.json_obj if message.json_obj is not None else message.text
        log.debug(json.dumps({
            "event": "mqtt_received",
            "topic": message.topic,
            "qos": message.qos,
            "retain": message.retain,
            "dup": message.dup,
            "payload": payload,
        }, ensure_ascii=False, separators=(",", ":"), default=str))
        with self._lock:
            self._all.append(message)
            # 前导斜杠归一化：设备实际发布 topic 可能与订阅 filter 差一个前导 /
            # （如订阅 /tc/device/out/x，设备发布 tc/device/out/x）。broker 侧
            # 已在订阅时剥掉前导斜杠，本地队列匹配必须同样归一化，否则消息
            # 收到了也会被静默丢弃（表现为一直"等待消息超时"）。
            norm_topic = _norm_leading_slash(message.topic)
            for filt, q in self._queues.items():
                norm_filt = _norm_leading_slash(filt)
                if _topic_matches(norm_filt, norm_topic):
                    q.put(message)

    # ------------------------------------------------------------ 订阅
    def _next_group(self) -> str:
        with self._group_lock:
            self._group_seq += 1
            return f"$share/group{self._group_seq}"

    def subscribe(self, topic: str, qos: int = 1, shared: bool = True, timeout: float = 5.0) -> str:
        """订阅并返回**实际提交的** topic（共享订阅带 ``$share/groupN/`` 前缀）。"""
        client = self._ensure()
        group: Optional[str] = None
        sub_topic = topic
        if shared:
            group = self._next_group()
            # $share/groupN/ 前缀自身已带层级分隔符。若 topic 以 / 开头
            # （tc / hs 族如 /tc/device/out/xxx），直接拼接会得到
            # $share/groupN//tc/... 的**双斜杠**（filter 第一级为空），
            # 实测 broker 上永远匹配不到设备上报。这里无条件剥掉前导斜杠。
            base = topic[1:] if topic.startswith("/") else topic
            sub_topic = f"{group}/{base}"

        with self._lock:
            self._queues.setdefault(topic, queue.Queue())

        with self._conn_op_lock:            # 与重连互斥，避免重连期间订阅丢失
            self._subscribe_locked(sub_topic, qos, timeout)

        self._subs.append((topic, sub_topic, qos, group))
        log.info("订阅 %s (qos=%d, shared=%s)", sub_topic, qos, bool(group))
        return sub_topic

    def _subscribe_locked(self, sub_topic: str, qos: int, timeout: float = 5.0) -> int:
        """提交一次 subscribe 并等 SUBACK（调用方须持有 ``_conn_op_lock``）。"""
        client = self._ensure()
        rc, mid = client.subscribe(sub_topic, qos)
        if rc != 0:
            raise MqttError(f"订阅失败 rc={rc} topic={sub_topic}")
        deadline = time.time() + timeout
        while time.time() < deadline and mid not in self._subacks:
            time.sleep(0.05)
        return mid

    def unsubscribe(self, topic: str) -> None:
        client = self._ensure()
        client.unsubscribe(topic)
        with self._lock:
            self._queues.pop(topic, None)

    # ------------------------------------------------------------ 发布
    def publish(self, topic: str, payload: Any, qos: int = 1, retain: bool = False,
                timeout: float = 5.0):
        client = self._ensure()
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if isinstance(payload, str):
            payload = payload.encode("utf-8")

        with self._conn_op_lock:            # 与重连互斥：重连期间不并发 publish
            client = self._ensure()
            info = client.publish(topic, payload, qos=qos, retain=retain)
        if qos > 0:
            try:
                info.wait_for_publish(timeout=timeout)
            except (ValueError, RuntimeError):
                # QOS1/2 在弱网下 PUBACK 可能超时；这里只告警，不阻断
                log.warning("等待 PUBACK 超时 topic=%s", topic)
        log.info("下发 -> %s | qos=%d | %s", topic, qos, short(payload.decode("utf-8", "replace")))
        return info

    # ------------------------------------------------------------ 等待 / 缓冲
    def _match(self, msg: MqttMessage, topic: Optional[str], predicate: Optional[Callable]) -> bool:
        if topic:
            # 第二道匹配门，同样要剥前导斜杠：否则 topic=/tc/... 匹配不上
            # 设备实际发布的 tc/...，消息被塞进 _pending 永远等不到
            #（表现为 broker 有上报、MQTTX 能看到，但 monitor 一直超时）。
            if not _topic_matches(_norm_leading_slash(topic), _norm_leading_slash(msg.topic)):
                return False
        if predicate is not None:
            try:
                if not predicate(msg):
                    return False
            except Exception:  # 谓词内部异常视为不匹配
                return False
        return True

    def _queues_for(self, topic: Optional[str]) -> List[queue.Queue]:
        with self._lock:
            if topic is None:
                return list(self._queues.values())
            norm_topic = _norm_leading_slash(topic)
            return [
                q for filt, q in self._queues.items()
                if filt == topic
                or _topic_matches(_norm_leading_slash(filt), norm_topic)
                or _topic_matches(norm_topic, _norm_leading_slash(filt))
            ]

    def wait_for_message(
        self,
        topic: Optional[str] = None,
        timeout: float = 30.0,
        predicate: Optional[Callable[[MqttMessage], bool]] = None,
        description: str = "",
        consume: bool = True,
    ) -> Optional[MqttMessage]:
        """等待一条满足条件的消息；超时返回 ``None``。

        **消息只有一个来源：订阅队列。** ``_all`` 仅作为历史记录 / 快照用途，不参与投递。

        这样同时满足两个要求：
        * 不漏消息 —— 队列自带缓冲，「等待前已到达」的消息仍在队列里；
        * 不重复 —— 早期实现把消息同时写进 ``_all`` 与队列，而本方法先消费 ``_all``
          再消费队列，导致**同一条消息被返回两次**（表现为上报条数翻倍、
          「平均间隔 0.0s」）。现在彻底消除。

        被 ``predicate`` 过滤掉的消息不会丢弃，而是暂存到 ``_pending``，
        供后续带其它谓词的等待继续匹配（例如先等到非本指令的回执，再等本指令的）。

        :param topic:      topic 过滤（支持通配符），None 表示任意订阅
        :param timeout:    超时秒数
        :param predicate:  ``fn(MqttMessage) -> bool``，用于按内容过滤（如回执 cmd 匹配）
        :param consume:    命中后是否消费。False 表示命中后放回暂存区（调用方需自行防死循环）
        """
        # 轮询等待属常规动作，无描述时降为 DEBUG，避免控制台每隔几秒刷「等待消息」；
        # 带描述（如指令测试等回执）时保留 INFO 便于观察等待目标。
        wait_log = log.info if description else log.debug
        wait_log("等待消息 topic=%s timeout=%.1fs %s", topic or "*", timeout, description or "")
        deadline = time.time() + timeout

        # ---- 1) 先看暂存区：上一轮被谓词过滤掉、但本次可能匹配的消息 ----
        with self._lock:
            for idx, msg in enumerate(self._pending):
                if self._match(msg, topic, predicate):
                    if consume:
                        del self._pending[idx]
                    return msg

        # ---- 2) 非阻塞扫队列 -> 3) 阻塞轮询 ----
        while True:
            queues = self._queues_for(topic)
            got: Optional[MqttMessage] = None
            for q in queues:
                while True:
                    try:
                        msg = q.get_nowait()
                    except queue.Empty:
                        break
                    if self._match(msg, topic, predicate):
                        got = msg
                        break
                    with self._lock:            # 不匹配也不丢，暂存待后续匹配
                        self._pending.append(msg)
                if got is not None:
                    break
            if got is not None:
                if not consume:
                    with self._lock:
                        self._pending.append(got)
                return got

            remaining = deadline - time.time()
            if remaining <= 0:
                # 无描述的轮询超时由上层（mqtt_debug）负责提示「未收到上报」，
                # 这里降为 DEBUG 防止控制台反复刷超时告警。
                timeout_log = log.warning if description else log.debug
                timeout_log("等待消息超时(%.1fs) topic=%s %s", timeout, topic or "*", description or "")
                return None

            # 分片阻塞，≤0.5s 一片。
            #
            # 为什么要分片，而不是一次 get(timeout=remaining)：
            #   Windows 下 `queue.get` 是 C 层阻塞在 lock.acquire 上。CTRL_BREAK /
            #   IDE「终止程序」按钮发出的信号，只有在**回到 Python 字节码层**时
            #   才能被解释器转换成 KeyboardInterrupt。若一次阻塞 15s，信号要等
            #   整段结束才生效；更糟的是某些情况下进程会被直接终止
            #   （退出码 0xC000013A），汇总结果整块丢失。
            #   切到 0.5s 后，信号最多 0.5s 内就能被 Python 接手并正常走汇总路径。
            #
            # 注意：这 0.5s 只是**信号响应粒度**，不是业务轮询间隔。整体等待时长
            # 仍由 `timeout`（默认 POLL_TIMEOUT=15s）决定，空转开销可忽略
            # （每 0.5s 一次 get，CPU 占用 <0.5%），不会出现高频刷屏。
            slice_ = min(0.5, remaining)
            for q in queues or []:
                try:
                    msg = q.get(timeout=slice_)
                except queue.Empty:
                    continue
                if self._match(msg, topic, predicate):
                    got = msg
                    break
                with self._lock:
                    self._pending.append(msg)
            if got is not None:
                if not consume:
                    with self._lock:
                        self._pending.append(got)
                return got

    def wait_for_receipt(self, topic: str, cmd: Optional[str] = None, timeout: float = 30.0):
        """等待一条指令回执（含 cmd/result/timeStamp，可选匹配 cmd）。"""
        from .command_builder import receipt_predicate  # 局部导入避免循环依赖

        return self.wait_for_message(
            topic=topic, timeout=timeout, predicate=receipt_predicate(cmd),
            description=f"回执 cmd={cmd or '*'}",
        )

    def clear_buffer(self, topic: Optional[str] = None) -> None:
        """清空历史消息，避免上一条指令的回执污染本次断言。"""
        with self._lock:
            if topic is None:
                self._all.clear()
                self._pending.clear()
                for q in self._queues.values():
                    self._drain(q)
            else:
                self._all = deque(
                    (m for m in self._all if not _topic_matches(topic, m.topic)), maxlen=2000
                )
                self._pending = deque(
                    (m for m in self._pending if not _topic_matches(topic, m.topic)), maxlen=2000
                )
                for filt, q in self._queues.items():
                    if filt == topic or _topic_matches(filt, topic) or _topic_matches(topic, filt):
                        self._drain(q)

    @staticmethod
    def _drain(q: queue.Queue) -> None:
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                return

    def snapshot(self, topic: Optional[str] = None) -> List[MqttMessage]:
        with self._lock:
            items = list(self._all)
        if topic is None:
            return items
        return [m for m in items if _topic_matches(topic, m.topic)]

    def unmatched(self, topic: Optional[str] = None) -> List[MqttMessage]:
        """返回被谓词过滤掉、暂存在 ``_pending`` 的报文（诊断用）。

        典型场景：等待 ``cmd=speed_uplink`` 的回执超时，但设备其实回了
        一条 ``cmd=xxx`` 的回执——用本方法能把它捞出来，直接看出正确的 cmd 名。
        """
        with self._lock:
            items = list(self._pending)
        if topic is None:
            return items
        return [m for m in items if _topic_matches(topic, m.topic)]

    @property
    def subscriptions(self) -> List[Tuple[str, str, int, Optional[str]]]:
        return list(self._subs)
