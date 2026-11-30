"""重启设备 下发测试（独立可运行）。

验证点（用户需求）：
1. 指令成功下发（收到 broker PUBACK）。
2. 设备约 100s 内启动完成，启动后重新上报（先下线、后恢复上报）。
3. 重启后 boot_time 字段清零、重新开始计算（即开机时长 uptime 很短）。

用法：
    python test_reboot.py --device danuo_030e_001 --env test --yes
    python test_reboot.py --sn 866977079989309 --group hs --env prod --yes
    python test_reboot.py --dry-run          # 只打印 payload，不连 broker
"""
from __future__ import annotations

import argparse
import sys
from typing import List

import cmdtest_common as C


def run_test(opts) -> int:
    device = C.get_device(opts)
    topics, protocol = C.resolve_topics(device)
    cmd = C.build_command_safe(protocol, "reboot")

    env = C.load_env(opts.env)
    rt, at = C.resolve_timeouts(env, opts)

    lines: List[str] = []
    a = lines.append
    a(f"=== 重启设备测试 ===")
    a(f"设备 : {device.summary}")
    a(f"协议 : {protocol}   下发Topic : {topics.command}")
    a(f"payload : {cmd.payload}")
    a(f"高危 : {'是' if cmd.dangerous else '否'}   回执模式 : {cmd.ack_mode}")

    if getattr(opts, "dry_run", False):
        a("[dry-run] 仅生成 payload，未下发。")
        C.save_report("reboot", lines)
        return 0

    if cmd.dangerous and not getattr(opts, "yes", False):
        a("[已拦截] reboot 是高危指令，确认执行请加 --yes")
        C.save_report("reboot", lines)
        return 3

    client = C.make_client(env)
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)
    try:
        # 1) 基线上报（记录重启前的 boot_time）
        baseline = C.wait_one_report(client, topics, rt)
        if baseline:
            a(f"基线 boot_time={baseline.get('boot_time')} currentTime={baseline.get('currentTime')}")
        else:
            a("[提示] 未取到基线上报，仍继续下发（无法对比 boot_time 前后变化）。")

        # 2) 下发
        a(f"\n[下发] {topics.command}  {cmd.payload}")
        published_ok, _receipt = C.publish_command(client, topics, cmd, at)
        a(f"下发结果 : {'✅ 成功(已收到PUBACK)' if published_ok else '❌ 失败'}")

        # 3) 监测重启（下线 -> 恢复上报）
        budget = getattr(opts, "reboot_budget", 240.0)
        gap = getattr(opts, "offline_gap", 100.0)
        a(f"\n[监测] 等待设备重启（预算 {budget:.0f}s，下线判定空窗 {gap:.0f}s）…")
        rb = C.watch_reboot(client, topics, baseline, budget=budget, offline_gap=gap)

        # 4) 判定
        offline_ok = rb["went_offline"]
        recover_ok = rb["recovered"]
        post = rb["post_report"]

        boot_ok = False
        if post is not None:
            uptime = C.boot_uptime_seconds(post)
            a(f"恢复后首报 boot_time={post.get('boot_time')} currentTime={post.get('currentTime')} "
              f"开机时长≈{uptime}s")
            if uptime is None:
                a("[提示] 恢复后上报缺少 boot_time/currentTime，无法判定是否清零。")
            else:
                # 刚启动：开机时长应很短（< 300s）。若长达数分钟说明 boot_time 未清零。
                boot_ok = uptime < 300
                if not boot_ok:
                    a(f"[异常] 开机时长 {uptime}s 过长，boot_time 似未清零。")
                if baseline and baseline.get("boot_time") == post.get("boot_time"):
                    a("[异常] 重启前后 boot_time 相同，疑似未清零。")
                    boot_ok = False
        else:
            a("[异常] 重启后未收到新上报，无法判定 boot_time。")

        passed = published_ok and offline_ok and recover_ok and boot_ok
        a("")
        a(f"下发成功   : {'✅' if published_ok else '❌'}")
        a(f"设备下线   : {'✅' if offline_ok else '❌'}  (空窗 {rb['gap_seconds']}s)")
        a(f"启动恢复   : {'✅' if recover_ok else '❌'}")
        a(f"boot_time清零: {'✅' if boot_ok else '❌'}")
        C.print_result(passed, "重启设备")
        C.save_report("reboot", lines)
        return 0 if passed else 1
    finally:
        client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="重启设备 下发测试")
    C.add_common_args(p)
    p.add_argument("--reboot-budget", type=float, default=240.0,
                   help="等待重启完成的整体预算(s)，默认 240")
    p.add_argument("--offline-gap", type=float, default=100.0,
                   help="判定设备下线的上报空窗阈值(s)，默认 100（约 60s 上报周期+抖动）")
    return p


def main() -> None:
    sys.exit(run_test(build_parser().parse_args()))


if __name__ == "__main__":
    main()
