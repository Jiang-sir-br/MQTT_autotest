"""恢复出厂 下发测试（独立可运行）。

验证点（用户需求）：
1. 指令成功下发（PUBACK）。
2. 设备会重启（先下线、后恢复上报）。
3. 重启后 WiFi 名称变回默认 Boorgeel-XXXXXX：
       XXXXXX = SN 后 6 位；部分设备取 wifimac 后 6 位（devices.yaml 配 wifi_mac）。
4. 密码统一重置为 1234567890（注意：MQTT 上报不含密码字段，本测试只能验证 ssid，
   密码需手动连 WiFi 确认）。

用法：
    python test_factory_reset.py --device danuo_030e_001 --env test --yes
    python test_factory_reset.py --dry-run
"""
from __future__ import annotations

import argparse
import sys
from typing import List

import cmdtest_common as C


def run_test(opts) -> int:
    device = C.get_device(opts)
    topics, protocol = C.resolve_topics(device)
    cmd = C.build_command_safe(protocol, "reset")

    env = C.load_env(opts.env)
    rt, at = C.resolve_timeouts(env, opts)

    lines: List[str] = []
    a = lines.append
    a("=== 恢复出厂测试 ===")
    a(f"设备 : {device.summary}")
    a(f"协议 : {protocol}   下发Topic : {topics.command}")
    a(f"payload : {cmd.payload}")
    a(f"高危 : {'是' if cmd.dangerous else '否'}   回执模式 : {cmd.ack_mode}")

    if getattr(opts, "dry_run", False):
        expected_ssid, ssid_src = C.expected_default_ssid(device, None)
        a(f"期望默认WiFi名 : {expected_ssid}  （来源：{ssid_src}；密码 1234567890，需手动确认）")
        a("[dry-run] 仅生成 payload，未下发。")
        C.save_report("factory_reset", lines)
        return 0

    if cmd.dangerous and not getattr(opts, "yes", False):
        a("[已拦截] reset 是高危指令，确认执行请加 --yes")
        C.save_report("factory_reset", lines)
        return 3

    client = C.make_client(env)
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)
    try:
        baseline = C.wait_one_report(client, topics, rt)
        if baseline:
            a(f"基线 ssid={baseline.get('ssid')} boot_time={baseline.get('boot_time')} "
              f"macaddress={baseline.get('macaddress')}")

        expected_ssid, ssid_src = C.expected_default_ssid(device, baseline)
        a(f"期望默认WiFi名 : {expected_ssid}  （来源：{ssid_src}；密码 1234567890，需手动确认）")

        a(f"\n[下发] {topics.command}  {cmd.payload}")
        published_ok, _receipt = C.publish_command(client, topics, cmd, at)
        a(f"下发结果 : {'✅ 成功(已收到PUBACK)' if published_ok else '❌ 失败'}")

        budget = getattr(opts, "reboot_budget", 240.0)
        gap = getattr(opts, "offline_gap", 100.0)
        a(f"\n[监测] 等待设备重启（预算 {budget:.0f}s，下线空窗 {gap:.0f}s）…")
        rb = C.watch_reboot(client, topics, baseline, budget=budget, offline_gap=gap)

        # 验证 WiFi 名
        ssid_ok = False
        post = rb["post_report"]
        actual_ssid = None
        if post is not None:
            actual_ssid = post.get("ssid")
            a(f"恢复后首报 ssid={actual_ssid}")
            ssid_ok = (actual_ssid == expected_ssid)
            if not ssid_ok:
                a(f"[异常] WiFi 名未恢复默认：期望 {expected_ssid}，实际 {actual_ssid}")
        else:
            a("[异常] 重启后未收到新上报，无法判定 WiFi 名。")
        a("[提示] 密码已重置为 1234567890（上报不含密码字段，请手动连 WiFi 确认）。")

        passed = published_ok and rb["went_offline"] and rb["recovered"] and ssid_ok
        a("")
        a(f"下发成功   : {'✅' if published_ok else '❌'}")
        a(f"设备下线   : {'✅' if rb['went_offline'] else '❌'}  (空窗 {rb['gap_seconds']}s)")
        a(f"启动恢复   : {'✅' if rb['recovered'] else '❌'}")
        a(f"WiFi名恢复 : {'✅' if ssid_ok else '❌'}  ({actual_ssid} / {expected_ssid})")
        C.print_result(passed, "恢复出厂")
        C.save_report("factory_reset", lines)
        return 0 if passed else 1
    finally:
        client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="恢复出厂 下发测试")
    C.add_common_args(p)
    p.add_argument("--reboot-budget", type=float, default=240.0,
                   help="等待重启完成的整体预算(s)，默认 240")
    p.add_argument("--offline-gap", type=float, default=100.0,
                   help="判定设备下线的上报空窗阈值(s)，默认 100")
    return p


def main() -> None:
    sys.exit(run_test(build_parser().parse_args()))


if __name__ == "__main__":
    main()
