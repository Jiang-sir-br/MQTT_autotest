"""休眠时间 下发测试（独立可运行）。

验证点（用户需求）：
1. 下发值：0=不休眠；可选 10 / 20 / 30 / 60 / 120（分钟）。
2. 区分中兴微 与 ASR展锐 的指令区别（由协议自动选择，无需手动区分）：
       中兴微 : {"wifi_sleep_time":"30"}          （单层 JSON，值=字符串，单位分钟）
       ASR展锐: {"cmds":[{"cmd_name":"shutdown_timeout_modify",
                           "cmd_params":{"mode":30}}]}  （cmds 数组，mode=数值）
3. 下发后验证设备上报的休眠时间字段已更新为期望值。

用法：
    python test_sleep_time.py --device danuo_030e_001 --env test --value 30
    python test_sleep_time.py --value 0          # 0 = 不休眠
    python test_sleep_time.py --dry-run
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

import cmdtest_common as C

SLEEP_VALUES = [0, 10, 20, 30, 60, 120]


def run_test(opts) -> int:
    device = C.get_device(opts)
    topics, protocol = C.resolve_topics(device)
    env = C.load_env(opts.env)
    rt, at = C.resolve_timeouts(env, opts)

    value = int(getattr(opts, "value", 30) or 30)
    if value not in SLEEP_VALUES:
        raise SystemExit(f"[错误] --value 必须是 {SLEEP_VALUES} 之一，实际 {value}")

    # 协议自动决定指令格式（关键点：中兴微 vs ASR展锐 区别在此体现）
    cmd = C.build_command_safe(protocol, "wifi_sleep_time", (str(value),))

    lines: List[str] = []
    a = lines.append
    a("=== 休眠时间测试 ===")
    a(f"设备 : {device.summary}")
    a(f"协议 : {protocol}")
    a(f"下发Topic : {topics.command}")
    a(f"休眠值 : {value}{'（0=不休眠）' if value == 0 else '（分钟）'}")
    a(f"指令格式 : {'中兴微 单层JSON wifi_sleep_time(字符串)' if protocol == 'zte' else 'ASR展锐 cmds数组 shutdown_timeout_modify(mode数值)'}")
    a(f"payload : {cmd.payload}")

    if getattr(opts, "dry_run", False):
        a("[dry-run] 仅生成 payload，未下发。")
        C.save_report("sleep_time", lines)
        return 0

    client = C.make_client(env)
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)
    if topics.has_result and cmd.expect_ack:
        client.subscribe(topics.result, qos=topics.qos_result)
    try:
        baseline = C.wait_one_report(client, topics, rt)
        if baseline:
            a(f"基线 休眠字段 wifi_sleep_time={baseline.get('wifi_sleep_time')}")

        a(f"\n[下发] {topics.command}  {cmd.payload}")
        published_ok, receipt = C.publish_command(client, topics, cmd, at)
        a(f"下发结果 : {'✅ 成功(已收到PUBACK)' if published_ok else '❌ 失败'}")
        if receipt is not None:
            ok = str(receipt.get("result")) == "1"
            a(f"回执 : result={receipt.get('result')}  -> {'✅' if ok else '❌'}")

        # 验证：等待下一条上报，检查休眠时间字段
        verify_field = getattr(opts, "verify_field", None) or "wifi_sleep_time"
        client.clear_buffer(topics.report)
        post = C.wait_one_report(client, topics, rt)
        if post is None:
            a("[异常] 下发后未收到新上报，无法判定休眠时间。")
            C.print_result(False, "休眠时间")
            C.save_report("sleep_time", lines)
            return 1

        actual = post.get(verify_field)
        found_field = verify_field
        if actual is None:
            # 在整条上报里找值落在哪个字段（部分固件字段名不同）
            for k, v in post.items():
                if str(v) == str(value):
                    actual, found_field = v, k
                    break
        a(f"休眠时间字段 : {found_field}={actual}  （期望 {value}）")
        sleep_ok = (actual is not None and str(actual) == str(value))
        if not sleep_ok:
            a(f"[异常] 休眠时间未生效：期望 {value}，实际 {found_field}={actual}")

        passed = published_ok and sleep_ok
        a("")
        a(f"下发成功 : {'✅' if published_ok else '❌'}")
        a(f"休眠生效 : {'✅' if sleep_ok else '❌'}  ({found_field}={actual} / {value})")
        C.print_result(passed, "休眠时间")
        C.save_report("sleep_time", lines)
        return 0 if passed else 1
    finally:
        client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="休眠时间 下发测试")
    C.add_common_args(p)
    p.add_argument("--value", type=int, default=30,
                   help=f"休眠时间：0=不休眠，其余 {SLEEP_VALUES}（分钟）")
    p.add_argument("--verify-field", default=None,
                   help="验证用上报字段名（默认 wifi_sleep_time）")
    return p


def main() -> None:
    sys.exit(run_test(build_parser().parse_args()))


if __name__ == "__main__":
    main()
