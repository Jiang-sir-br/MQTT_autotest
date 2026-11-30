"""设备切卡 下发测试（独立可运行）。

验证点（用户需求）：
1. 只对双卡设备有效。单卡 / 云卡设备运行需提示「当前设备不支持切卡」并退出。
2. 双卡设备切卡后：mainSim 变为目标卡，且上报两个 iccid（iccid + iccid2）。
3. 中兴微 vs ASR展锐 的指令格式差异由协议自动选择（zte: {"simSwitch":"2"} /
   unisoc: {"cmds":[{"cmd_name":"sim_switch","cmd_params":{"sim_id":2}}]}），无需手动区分。

用法：
    python test_sim_switch.py --device <双卡设备id> --env test
    python test_sim_switch.py --device <单卡设备id> --env test   # 会提示不支持切卡
    python test_sim_switch.py --dry-run
    # 强制指定卡（默认自动切到与当前相反的那张）：
    python test_sim_switch.py --device xxx --sim-id 2
    # 手动声明 SIM 类型（无法取到上报判定时）：--sim dual | single
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

import cmdtest_common as C


def run_test(opts) -> int:
    device = C.get_device(opts)
    topics, protocol = C.resolve_topics(device)
    env = C.load_env(opts.env)
    rt, at = C.resolve_timeouts(env, opts)

    lines: List[str] = []
    a = lines.append
    a("=== 设备切卡测试 ===")
    a(f"设备 : {device.summary}")
    a(f"协议 : {protocol}   下发Topic : {topics.command}")

    # ---- 1) 判定是否为双卡设备 ----
    sim_mode = getattr(opts, "sim", "auto")  # auto / dual / single
    baseline = None
    if getattr(opts, "dry_run", False):
        # dry-run 只展示 payload，跳过连接与双卡判定
        is_dual = True
        a("双卡判定 : (dry-run 跳过，仅展示 payload)")
    elif sim_mode == "single":
        is_dual = False
    elif sim_mode == "dual":
        is_dual = True
    else:  # auto：取一条基线上报，按「是否两个 iccid」判断
        client0 = C.make_client(env)
        client0.connect(timeout=env.connect_timeout)
        client0.subscribe(topics.report, qos=topics.qos_report)
        baseline = C.wait_one_report(client0, topics, rt)
        client0.disconnect()
        is_dual = C.is_dual_sim(baseline)
        a(f"双卡判定(自动/基于上报) : {'双卡' if is_dual else '单卡/云卡'}"
          + (f"  baseline.iccid2={baseline.get('iccid2') if baseline else None}" if baseline else ""))

    if not is_dual:
        a("")
        a("⚠ 当前设备不支持切卡（单卡或云卡设备无双 SIM）。本测试跳过。")
        C.print_result(False, "设备切卡（不支持）")
        C.save_report("sim_switch", lines)
        # 退出码 2 = 跳过（非失败，便于一键跑全部时单独统计）
        return 2

    # ---- 2) 确定目标卡（默认切到与当前相反的那张，确保可见变化）----
    cur_main = str(baseline.get("mainSim")) if baseline else None
    sim_id = getattr(opts, "sim_id", None)
    if sim_id is None:
        sim_id = "2" if cur_main in (None, "", "2") else "1"
    a(f"当前主卡 mainSim={cur_main}  ->  目标卡 sim_id={sim_id}")

    cmd = C.build_command_safe(protocol, "sim_switch", (str(sim_id),))
    a(f"payload : {cmd.payload}")

    if getattr(opts, "dry_run", False):
        a("[dry-run] 仅生成 payload，未下发。")
        C.save_report("sim_switch", lines)
        return 0

    # ---- 3) 下发 + 回执 + 生效验证 ----
    client = C.make_client(env)
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)
    if topics.has_result and cmd.expect_ack:
        client.subscribe(topics.result, qos=topics.qos_result)
    try:
        a(f"\n[下发] {topics.command}  {cmd.payload}")
        published_ok, receipt = C.publish_command(client, topics, cmd, at)
        a(f"下发结果 : {'✅ 成功(已收到PUBACK)' if published_ok else '❌ 失败'}")
        if receipt is not None:
            ok = str(receipt.get("result")) == "1"
            a(f"回执 : result={receipt.get('result')}  -> {'✅' if ok else '❌'}")

        # 等切卡后下一条上报
        client.clear_buffer(topics.report)
        post = C.wait_one_report(client, topics, rt)
        if post is None:
            a("[异常] 切卡后未收到新上报，无法判定。")
            C.print_result(False, "设备切卡")
            C.save_report("sim_switch", lines)
            return 1

        new_main = str(post.get("mainSim"))
        has_two_iccid = C.is_dual_sim(post)
        a(f"切卡后 mainSim={new_main}  iccid={post.get('iccid')}  iccid2={post.get('iccid2')}"
          f"  双iccid={'是' if has_two_iccid else '否'}")

        main_ok = (new_main == str(sim_id))
        if not main_ok:
            a(f"[异常] 主卡未切换：期望 {sim_id}，实际 {new_main}")
        if not has_two_iccid:
            a("[提示] 上报未包含两个 iccid（iccid2 缺失），请确认固件是否上报 iccid2。")

        passed = published_ok and main_ok and has_two_iccid
        a("")
        a(f"下发成功   : {'✅' if published_ok else '❌'}")
        a(f"主卡已切换 : {'✅' if main_ok else '❌'}  ({new_main} / {sim_id})")
        a(f"上报双iccid: {'✅' if has_two_iccid else '❌'}")
        C.print_result(passed, "设备切卡")
        C.save_report("sim_switch", lines)
        return 0 if passed else 1
    finally:
        client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="设备切卡 下发测试")
    C.add_common_args(p)
    p.add_argument("--sim-id", default=None,
                   help="目标卡 1/2（默认自动切到与当前相反的那张）")
    p.add_argument("--sim", choices=["auto", "dual", "single"], default="auto",
                   help="SIM 类型：auto=按上报自动判定；dual=强制双卡；single=强制单卡")
    return p


def main() -> None:
    sys.exit(run_test(build_parser().parse_args()))


if __name__ == "__main__":
    main()
