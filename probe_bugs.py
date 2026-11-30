# -*- coding: utf-8 -*-
"""离线探测脚本：验证 code review 中怀疑的 bug。不连 broker。"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import queue
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import mqtt_debug as M
from core.mqtt_client import MqttMessage, MQTTTestClient, MqttConnectionError

RESULT = []


def case(name, fn):
    print("\n" + "=" * 78)
    print(f"CASE: {name}")
    print("=" * 78)
    try:
        ok, detail = fn()
    except Exception as exc:  # noqa: BLE001
        ok, detail = None, f"探测脚本自身异常: {type(exc).__name__}: {exc}"
        traceback.print_exc()
    RESULT.append((name, ok, detail))
    print(f"--> 结论: {detail}")


# ---------------------------------------------------------------- 假客户端
class FakeMsg:
    def __init__(self, topic, data):
        self.topic = topic
        self.payload = json.dumps(data).encode()
        self.qos = 1
        self.retain = False
        self.dup = False
        self.json_obj = data

    @property
    def text(self):
        return self.payload.decode()

    def __str__(self):
        return f"{self.topic} => {self.text}"


class FakeClient:
    """只实现 mqtt_debug 用到的那几个方法。"""

    def __init__(self, report_seq=None):
        self.report_seq = report_seq or []
        self.client_id = "fake_client_id"
        self.subscriptions = []
        self.last_granted_qos = [1]
        self.published = []
        self.receipt = None

    def connect(self, timeout=10):
        return self

    def subscribe(self, topic, qos=1, shared=True, timeout=5.0):
        self.subscriptions.append((topic, f"$share/groupN/{topic}", qos, None))
        return f"$share/groupN/{topic}"

    def clear_buffer(self, topic=None):
        pass

    def publish(self, topic, payload, qos=1, retain=False, timeout=5.0):
        self.published.append((topic, payload, qos))
        return SimpleNamespace(rc=0)

    def wait_for_message(self, topic=None, timeout=30.0, predicate=None, description="", consume=True):
        if self.report_seq:
            return self.report_seq.pop(0)
        return None

    def wait_for_receipt(self, topic, cmd=None, timeout=30.0):
        return self.receipt

    def unmatched(self, topic=None):
        return []

    def disconnect(self, wait=True):
        pass


# ---------------------------------------------------------------- CASE 1
def case_argparse_env():
    p = M.build_parser()
    a1 = p.parse_args(["--env", "prod", "watch", "--sn", "910260703002024"])
    a2 = p.parse_args(["watch", "--env", "prod", "--sn", "910260703002024"])
    detail = (f"--env 写在子命令【前】 -> env={a1.env!r}（期望 'prod'）；"
              f"写在子命令【后】 -> env={a2.env!r}")
    return a1.env != "prod", detail


# ---------------------------------------------------------------- CASE 2
def case_interactive_watch():
    """交互菜单选 3（观察上报）：A 容器没有 window/max_delta/window_max。"""
    A = SimpleNamespace(env="test", group="dl_sn", sn="910260703002024",
                        duration=0.0, with_result=False, raw=False, dup_window=5.0)
    try:
        M.cmd_watch(A)
    except AttributeError as exc:
        return True, f"复现成功 -> AttributeError: {exc}"
    except Exception as exc:  # noqa: BLE001
        return None, f"抛出其它异常: {type(exc).__name__}: {exc}"
    return False, "未复现（cmd_watch 正常返回）"


# ---------------------------------------------------------------- CASE 3
class _FakeConn:
    """可当上下文管理器用的假 TCP 连接。"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def case_interactive_watch_e2e():
    """端到端复现：直接跑真实 interactive()，模拟「不带参数运行 + 选 3」。"""
    import builtins
    answers = iter(["3", "dl_sn", "910260703002024", "", "n", "n", ""])
    real_input = builtins.input
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        try:
            return next(answers)
        except StopIteration:
            return "q"

    buf = io.StringIO()
    builtins.input = fake_input
    try:
        with contextlib.redirect_stdout(buf):
            M.interactive()
    except AttributeError as exc:
        return True, (f"复现成功：走到「观察设备上报」后 -> AttributeError: {exc}；"
                      f"已交互过的提示={prompts}")
    except Exception as exc:  # noqa: BLE001
        return None, f"抛出其它异常: {type(exc).__name__}: {exc}"
    finally:
        builtins.input = real_input
    return False, "未复现（interactive() 正常返回）"


def case_interactive_env():
    """交互菜单选 1：A 容器没有 check_command 属性。"""
    real_socket, real_make = M.socket, M.make_client
    fake_ip_client = FakeClient()
    M.socket = SimpleNamespace(
        gethostbyname=lambda h: "127.0.0.1",
        create_connection=lambda *a, **k: _FakeConn(),
    )
    M.make_client = lambda *a, **k: fake_ip_client
    try:
        A = SimpleNamespace(env="test", group="dl_sn", sn="910260703002024")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = M.cmd_env(A)
        out = buf.getvalue()
        hit = "AttributeError" in out and "check_command" in out
        return hit, (f"cmd_env 返回码={rc}；属性异常被第 495 行的宽 except 吞掉，"
                     f"只打印成「[失败]」——输出片段："
                     f"{[l for l in out.splitlines() if '失败' in l or 'AttributeError' in l]}")
    finally:
        M.socket, M.make_client = real_socket, real_make


# ---------------------------------------------------------------- CASE 4
def case_send_without_args():
    """send 不带 --args：build_command 会用默认参数，但生效验证的期望值取 args[0]。"""
    real_make = M.make_client
    base = {"sn": "910260703002024", "speed_limit_up": 0, "currentTime": "20260910120000"}
    after = {"sn": "910260703002024", "speed_limit_up": 1024, "currentTime": "20260910120100"}
    fake = FakeClient([FakeMsg("dl/sn/device/out/SN", base),
                       FakeMsg("dl/sn/device/out/SN", after)])
    M.make_client = lambda *a, **k: fake
    try:
        a = SimpleNamespace(env="test", group="dl_sn", sn="910260703002024",
                            cmd="uplink_speed", args=[], dry_run=False, yes=False,
                            verify=True, verify_field=None, expect=None,
                            ack_timeout=1, report_timeout=1)
        try:
            M.cmd_send(a)
        except IndexError as exc:
            return True, (f"复现成功 -> IndexError: {exc} "
                          f"（payload 已用默认参数下发: {fake.published}）")
        except Exception as exc:  # noqa: BLE001
            return None, f"抛出其它异常: {type(exc).__name__}: {exc}"
        return False, "未复现（cmd_send 正常返回）"
    finally:
        M.make_client = real_make


# ---------------------------------------------------------------- CASE 5
def case_watchdog_no_retry():
    """断线自愈：第一次重连失败后，_client 变 None，看门狗再也不重试。"""
    c = MQTTTestClient("127.0.0.1", auto_recover=True, reconnect_interval=0)
    attempts = []

    def boom(timeout):
        attempts.append(timeout)
        c._client = None
        c._connected.clear()
        raise MqttConnectionError("模拟连接失败")

    c._establish_locked = boom
    c._client = object()          # 假装原本有一条连接（被 broker 踢掉）
    c._connected.clear()
    for _ in range(6):            # 模拟看门狗跑了 6 个周期（>30s）
        c._next_recover_at = 0.0  # 强制退避时间已过
        c._watchdog_once()
    return len(attempts) < 2, (f"6 个看门狗周期内实际重连尝试次数={len(attempts)}"
                               f"（期望 >=2，退避 5s/10s/... 生效）"
                               f"；_recover_fail={c._recover_fail}")


# ---------------------------------------------------------------- CASE 6
def case_cpu_spin_no_queue():
    """wait_for_message 在没有任何匹配队列时空转烧 CPU（无 sleep）。"""
    c = MQTTTestClient("127.0.0.1")
    c._queues["a/b"] = queue.Queue()

    t0 = time.process_time()
    c.wait_for_message(topic="x/y", timeout=1.0)     # 无匹配队列
    cpu_empty = time.process_time() - t0

    t0 = time.process_time()
    c.wait_for_message(topic="a/b", timeout=1.0)     # 有队列（内部 get 阻塞）
    cpu_ok = time.process_time() - t0

    return cpu_empty > 0.5, (f"无匹配队列时 1s 等待消耗 CPU={cpu_empty:.3f}s；"
                             f"有队列时 CPU={cpu_ok:.3f}s")


# ---------------------------------------------------------------- CASE 7
def case_clear_buffer_leading_slash():
    """clear_buffer / snapshot 没做前导斜杠归一化，tc/hs 族清不干净历史。"""
    c = MQTTTestClient("127.0.0.1")
    filt = "/tc/device/result/601141000633"
    actual = "tc/device/result/601141000633"
    q = queue.Queue()
    c._queues[filt] = q
    c._on_message(None, None, SimpleNamespace(
        topic=actual,
        payload=b'{"cmd":"ssid_pwd","result":1,"timeStamp":"20250109115545"}',
        qos=1, retain=False, dup=False))
    c.clear_buffer(filt)          # 期望把这条旧回执彻底清掉
    left_q = q.qsize()
    left_all = len(c._all)
    snap = len(c.snapshot(filt))
    return (left_all != 0 or snap != 0), (
        f"clear_buffer({filt!r}) 后：订阅队列残留={left_q} 条，"
        f"_all 历史残留={left_all} 条（期望 0）；"
        f"snapshot({filt!r}) 能查回 {snap} 条（期望 1，因为历史没清掉）")


# ---------------------------------------------------------------- CASE 8
def case_dup_delivery_overlapping_subs():
    """重叠订阅（如 a/b 与 a/+）时同一条报文被投递两次。"""
    c = MQTTTestClient("127.0.0.1")
    c._queues["a/b"] = queue.Queue()
    c._queues["a/+"] = queue.Queue()
    c._on_message(None, None, SimpleNamespace(topic="a/b", payload=b'{"x":1}',
                                             qos=1, retain=False, dup=False))
    m1 = c.wait_for_message(topic=None, timeout=0.2)
    m2 = c.wait_for_message(topic=None, timeout=0.2)
    return m2 is not None, (f"第一次拿到={m1 is not None} 第二次拿到={m2 is not None}"
                            f"（同一条报文被返回两次={m1 is not None and m2 is not None}）")


# ---------------------------------------------------------------- CASE 9
def case_flow_units_mismatch():
    """delta 模式下 flow（absolute 类字段）的 SPIKE 阈值用了「字节」阈值去比 KB 增量。"""
    MB = 1024 * 1024
    fm = M.FlowMonitor(window=60, max_delta=800 * MB, window_max=50 * MB,
                       flow_mode="delta", fields=["flow", "card1_daily_flow"])
    incr_kb = 5_000_000          # 单分钟 +5,000,000KB ≈ 4.77GB，远超 800MB
    fm.add({"flow": 1_000_000, "card1_daily_flow": 1_000_000,
            "currentTime": "20260910120000"})
    out = fm.add({"flow": 1_000_000 + incr_kb, "card1_daily_flow": 1_000_000 + incr_kb,
                  "currentTime": "20260910120100"})
    flow_spike = any("flow" == a["field"] and a["kind"] == "SPIKE" for a in fm.anomalies)
    card_spike = any("card1_daily_flow" == a["field"] and a["kind"] == "SPIKE"
                     for a in fm.anomalies)
    return (card_spike and not flow_spike), (
        f"同样 +{incr_kb:,}KB 增量："
        f"card1_daily_flow 报 SPIKE={card_spike}，flow 报 SPIKE={flow_spike}"
        f"（期望两者都报）；返回={out}；"
        f"用的阈值 self.max_delta={fm.max_delta:,.0f}（字节）而 self.max_delta_kb="
        f"{fm.max_delta_kb:,.0f}（KB）")


# ---------------------------------------------------------------- CASE 10
def case_verdict_masks_anomaly():
    """有确凿异常，但流量 0 超过 100s 时，最终判定被「没有非 0 流量」覆盖。"""
    fm = M.FlowMonitor(window=60, max_delta=800 * 1024 * 1024,
                       window_max=50 * 1024 * 1024,
                       flow_mode="absolute", fields=["card1_daily_flow"])
    fm.add({"card1_daily_flow": 1000, "currentTime": "20260910120000"})
    fm.add({"card1_daily_flow": 500, "currentTime": "20260910120100"})   # 下降 -> 异常
    fm.last_nonzero_ts = time.time() - 200
    verdict = fm._verdict(time.time())
    return (len(fm.anomalies) > 0 and "存在流量异常" not in verdict), (
        f"异常条数={len(fm.anomalies)}（{fm.anomalies[0]['kind']}），"
        f"但最终判定={verdict!r}")


# ---------------------------------------------------------------- CASE 11
def case_num_flow_units():
    got = {s: M._num_flow(s) for s in ("3KB", "1.5MB", "2 GB", "3mb", "1gb", "1Kb", "abc")}
    bad = [k for k, v in got.items() if k in ("3mb", "1gb", "1Kb") and v is None]
    return bool(bad), f"_num_flow 解析结果（负向对照，大小写/空格都正常）：{got}"


# ---------------------------------------------------------------- CASE 12
def case_resolve_reconnect_interval():
    got_none = M.resolve_reconnect_interval(SimpleNamespace(reconnect_interval=None),
                                            SimpleNamespace(reconnect_interval=None))
    got_ok = M.resolve_reconnect_interval(SimpleNamespace(reconnect_interval=None),
                                          SimpleNamespace(reconnect_interval=1200))
    return (got_none == 0.0 and got_ok == 1200.0), (
        f"env.reconnect_interval=None 时返回 {got_none}（期望内置默认 "
        f"{M.DEFAULT_RECONNECT_INTERVAL}）；env=1200 时返回 {got_ok}")


CASES = [
    ("1. 顶层 --env 写在子命令前被吞掉", case_argparse_env),
    ("2. 交互菜单选 3（watch）AttributeError", case_interactive_watch),
    ("2b. 真实 interactive() 选 3 端到端崩溃", case_interactive_watch_e2e),
    ("3. 交互菜单选 1（env）AttributeError", case_interactive_env),
    ("4. send 不带 --args 时 IndexError", case_send_without_args),
    ("5. 断线自愈首次失败后永不重试", case_watchdog_no_retry),
    ("6. wait_for_message 无匹配队列时 CPU 空转", case_cpu_spin_no_queue),
    ("7. clear_buffer 未归一化前导斜杠", case_clear_buffer_leading_slash),
    ("8. 重叠订阅导致同一报文投递两次", case_dup_delivery_overlapping_subs),
    ("9. FlowMonitor flow 字段阈值单位不一致", case_flow_units_mismatch),
    ("10. 最终判定掩盖已确认的流量异常", case_verdict_masks_anomaly),
    ("11. _num_flow 单位大小写（负向对照，期望未复现）", case_num_flow_units),
    ("12. reconnect_interval=None 静默关闭定时重连", case_resolve_reconnect_interval),
]

if __name__ == "__main__":
    only = sys.argv[1:]
    for name, fn in CASES:
        if only and not any(o in name for o in only):
            continue
        case(name, fn)

    print("\n" + "=" * 78)
    print("汇总（True=bug 已复现）")
    print("=" * 78)
    for name, ok, detail in RESULT:
        flag = {True: "BUG 复现", False: "未复现 ", None: "探测异常"}[ok]
        print(f"  [{flag}] {name}")
