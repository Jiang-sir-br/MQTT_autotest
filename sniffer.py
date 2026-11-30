#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""MQTT 报文嗅探器：订阅通配符 Topic，观察真实流量，用于排查「收不到上报」。

典型用途
--------
1. 设备是否在线、到底往哪个 topic 推数据
2. SN / IMEI 是否与配置一致
3. 云卡 / 非云卡 前缀是否选对

用法::

    # 观察云卡上报全量流量 90 秒
    python sniffer.py --env prod --topic "dl/yc/device/out/#" --duration 90

    # 只关心某个 SN，抓到即打印
    python sniffer.py --env prod --topic "dl/yc/device/out/#" --duration 120 --match 910260703003768

    # 不确定前缀，先全量扫 30 秒看有哪些 topic（流量大，慎用）
    python sniffer.py --env prod --topic "#" --duration 30 --limit 20

说明
----
* 默认使用**共享订阅**（``$share/groupN/...``），与其他消费者互不影响，不会抢走平台侧消息。
* 只读工具，不发任何指令。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config_loader import load_env  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from core.mqtt_client import MQTTTestClient  # noqa: E402

setup_logging("INFO")


def _summary(payload: bytes) -> str:
    try:
        obj = json.loads(payload.decode("utf-8", "replace"))
    except Exception:
        return payload.decode("utf-8", "replace")[:120]
    if not isinstance(obj, dict):
        return str(obj)[:120]
    keys = ("sn", "imei", "iccid", "currentTime", "ssid", "wifiStatus", "mainSim", "capacity")
    picked = {k: obj.get(k) for k in keys if k in obj}
    return json.dumps(picked, ensure_ascii=False)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="MQTT 报文嗅探器")
    parser.add_argument("--env", default=None, help="环境名：test / stag / prod")
    parser.add_argument("--topic", default="dl/yc/device/out/#",
                        help="订阅的通配符 Topic，支持逗号分隔多个（一次扫多个族）")
    parser.add_argument("--top", type=int, default=20, help="结束时展示多少个活跃 topic")
    parser.add_argument("--duration", type=float, default=60.0, help="嗅探时长(s)")
    parser.add_argument("--match", default=None, help="只打印包含该子串的消息（如 SN）")
    parser.add_argument("--limit", type=int, default=10, help="最多打印多少条明细")
    parser.add_argument("--qos", type=int, default=1, help="订阅 QOS")
    parser.add_argument("--no-shared", action="store_true", help="不使用共享订阅（慎用，可能抢消息）")
    parser.add_argument("--quiet", action="store_true", help="关闭逐条日志（大流量时必开）")
    parser.add_argument("--save", default=None,
                        help="把抓到的 topic + sn/imei 清单写入文件（便于核对设备 SN）")
    parser.add_argument("--max-total", type=int, default=200000, help="达到该条数即提前结束，保护内存")
    args = parser.parse_args(argv)

    if args.quiet:
        import logging
        logging.getLogger("mqtt_auto").setLevel(logging.WARNING)

    env = load_env(args.env)
    client = MQTTTestClient(
        host=env.host, port=env.port, username=env.username, password=env.password,
        client_id_prefix=env.client_id_prefix, keepalive=env.keepalive,
        transport=env.transport, share_group_start=env.share_group_start,
        normalize_leading_slash=env.normalize_leading_slash,
    )
    client.connect(timeout=env.connect_timeout)

    sub_topics = [t.strip() for t in args.topic.split(",") if t.strip()]
    for t in sub_topics:
        client.subscribe(t, qos=args.qos, shared=not args.no_shared)

    print(f"\n环境     : {env}")
    print(f"订阅     : {[s[1] for s in client.subscriptions]}")
    print(f"时长     : {args.duration:.0f}s   过滤: {args.match or '(无)'}")
    print("-" * 100)

    matched, printed, total = 0, 0, 0
    info: dict = {}                      # topic -> 最近一条摘要（用于 --save）
    topic_counter: Counter = Counter()
    deadline = time.time() + args.duration
    last_tick = 0.0

    try:
        while time.time() < deadline:
            # topic=None：从所有订阅里取
            msg = client.wait_for_message(topic=None, timeout=0.5)
            if msg is None:
                if time.time() - last_tick >= 15:  # 每 15s 报一次心跳
                    last_tick = time.time()
                    print(f"... 已监听 {args.duration - (deadline - time.time()):.0f}s，"
                          f"累计 {total} 条，命中 {matched} 条")
                continue
            total += 1
            topic_counter[msg.topic] += 1
            hit = (args.match is None) or (args.match in msg.topic) or (args.match in msg.text)
            if hit:
                matched += 1
                info[t] = _summary(msg.payload)
                if printed < args.limit:
                    printed += 1
                    print(f"[{matched}] {msg.topic}\n     {_summary(msg.payload)}")
            if args.max_total and total >= args.max_total:
                print(f"\n[提前结束] 已达到 --max-total={args.max_total}")
                break
    except KeyboardInterrupt:
        print("\n[中断] 用户停止")
    finally:
        client.disconnect()

    print("-" * 100)
    print(f"总计 {total} 条，命中 {matched} 条，不同 topic {len(topic_counter)} 个")
    if topic_counter:
        print(f"\nTOP {args.top} 活跃 topic：")
        for t, c in topic_counter.most_common(args.top):
            flag = "  <<< 命中" if args.match and args.match in t else ""
            print(f"  {c:>6}  {t}{flag}")
    else:
        print("\n一条都没收到，可能原因：")
        print("  1) 该 broker 上确实没有这个前缀的流量（前缀选错 / 设备连的是别的环境）")
        print("  2) 设备离线或未开机")
        print("  3) 订阅通配符写法问题，可试 --topic '#' --duration 30 全量扫")

    if args.save:
        out = Path(args.save)
        out.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"# 嗅探环境：{env}", f"# 订阅：{args.topic}",
                 f"# 时长：{args.duration:.0f}s  总计 {total} 条 / {len(topic_counter)} 个 topic",
                 f"# 抓取时间：{time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
        for t, c in topic_counter.most_common():
            lines.append(f"{c}\t{t}\t{info.get(t, '')}")
        out.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n[已保存] {len(topic_counter)} 个设备 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
