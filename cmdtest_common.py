"""指令下发测试 公共库（小白也能看懂）。

本文件封装「下发指令并验证是否生效」所需的通用动作，供下面 4 个独立脚本复用：
    test_reboot.py       重启设备
    test_factory_reset.py 恢复出厂
    test_sim_switch.py    设备切卡
    test_sleep_time.py    休眠时间

设计原则：
* 全部基于已有的 core/ 模块（command_builder / mqtt_client / topic_builder /
  config_loader），不重复造轮子。
* 每个脚本都可直接运行：python test_xxx.py --device <id> --env test
* dry-run（--dry-run）只生成 payload、不连 broker，方便离线检查命令格式。

Topic 族 -> 指令协议 映射（与 mqtt_debug.py 保持一致，避免 import 那个大文件）：
    云卡 / 达诺 / 启瑞 中兴微 / 拓昌云卡  -> zte（单层 JSON）
    黑石 / 几米 / 大塔 / 达诺 ASR / 拓昌展锐 -> unisoc（cmds 数组）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 行缓冲 + UTF-8：避免 Windows gbk 控制台下 ✅/❌ 等字符编码崩溃（与 mqtt_debug 一致）。
try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

from core.config_loader import load_env, load_devices, DeviceConfig  # noqa: E402
from core.topic_builder import build_topics, TOPIC_PROFILES, DeviceTopics  # noqa: E402
from core.command_builder import build_command, CommandNotApplicable  # noqa: E402
from core.mqtt_client import MQTTTestClient  # noqa: E402

# 测试脚本只关心判定结果，屏蔽 core 的 INFO 日志噪声（保留 WARNING 以上）。
# 注意：必须在 core 导入之后执行——setup_logging 在导入 core 时才把 mqtt_auto.* 设成 DEBUG。
import logging
logging.getLogger().setLevel(logging.WARNING)
for _n in list(logging.root.manager.loggerDict):
    if _n == "mqtt_auto" or _n.startswith("mqtt_auto."):
        logging.getLogger(_n).setLevel(logging.WARNING)

# Topic 族 -> 指令协议（与 mqtt_debug.GROUP_PROTOCOL 一致）
GROUP_PROTOCOL = {
    "dl_yc": "zte", "dl_sn": "zte", "tc_yc": "zte",
    "hs": "unisoc", "dt": "unisoc", "tc": "unisoc",
}

REPORTS = ROOT / "reports"
REPORTS.mkdir(exist_ok=True)

# 上报 14 位时间戳格式：20260908181939
_TS14 = "%Y%m%d%H%M%S"


# ============================================================== 设备解析
def get_device(opts) -> DeviceConfig:
    """按 --device（id）/ --sn+--group / 默认第一个启用设备 解析出目标设备。"""
    if getattr(opts, "device", None):
        devs = load_devices(ids=[opts.device], only_enabled=False)
        if devs:
            return devs[0]
        raise SystemExit(f"[错误] devices.yaml 中找不到 id={opts.device!r} 的设备"
                         f"（含 disabled）。")
    if getattr(opts, "sn", None) and getattr(opts, "group", None):
        grp = opts.group
        if grp not in TOPIC_PROFILES:
            raise SystemExit(f"[错误] 未知 --group={grp!r}，可选：{sorted(TOPIC_PROFILES)}")
        profile = TOPIC_PROFILES[grp]
        id_type = profile.identity_type
        return DeviceConfig(
            id="adhoc", vendor="", chip="",
            topic_group=grp, identity_type=id_type,
            protocol=GROUP_PROTOCOL.get(grp, "zte"),
            sn=opts.sn if id_type == "SN" else "",
            imei=opts.sn if id_type == "IMEI" else "",
        )
    # 默认：取第一个启用的设备
    devs = load_devices(only_enabled=True)
    if not devs:
        raise SystemExit("[错误] devices.yaml 中没有启用（enabled:true）的设备，"
                         "请用 --device <id> 或 --sn+--group 指定。")
    return devs[0]


def resolve_topics(device: DeviceConfig) -> Tuple[DeviceTopics, str]:
    """返回 (Topic 集合, 协议 zte/unisoc)。"""
    topics = build_topics(
        device.topic_group, device.identity(),
        identity_type=device.identity_type or None,
        has_result=getattr(device, "ack_enabled", None),
    )
    protocol = device.protocol or GROUP_PROTOCOL.get(device.topic_group, "zte")
    return topics, protocol


def make_client(env, tag="cmdtst", reconnect_interval: Optional[float] = None) -> MQTTTestClient:
    """创建客户端。短时指令测试一般跑不到 20 分钟，但仍继承环境的重连设置。

    :param reconnect_interval: 覆盖环境的重连间隔（秒）；None=跟随 env.yaml，0=关闭。
    """
    if reconnect_interval is None:
        reconnect_interval = getattr(env, "reconnect_interval", 1200.0)
    return MQTTTestClient(
        host=env.host, port=env.port, username=env.username, password=env.password,
        client_id_prefix=f"{env.client_id_prefix}_{tag}", keepalive=env.keepalive,
        transport=env.transport, share_group_start=env.share_group_start,
        normalize_leading_slash=env.normalize_leading_slash,
        reconnect_interval=float(reconnect_interval or 0.0),
        auto_recover=True,
        on_status=lambda s: print(f"  {s}"),
    )


# ============================================================== 下发 / 回执 / 上报
def publish_command(client: MQTTTestClient, topics: DeviceTopics, cmd,
                    ack_timeout: float) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """下发指令并返回 (是否成功下发(收到PUBACK), 回执dict或None)。

    * 高危指令（reboot/reset）协议定义为无回执 → 回执恒为 None，只用「下发成功」判定。
    * 有回执指令（sim_switch/sleep 等）→ 等回执并解析 result。
    """
    client.publish(topics.command, cmd.payload, qos=topics.qos_command)
    published_ok = True  # publish() 内部已 wait_for_publish（QOS>0 会等 PUBACK）

    receipt = None
    if topics.has_result and cmd.expect_ack:
        m = client.wait_for_receipt(topics.result, cmd.ack_name, ack_timeout)
        if m is not None:
            receipt = m.json_obj
    return published_ok, receipt


def wait_one_report(client: MQTTTestClient, topics: DeviceTopics, timeout: float,
                    predicate=None) -> Optional[Dict[str, Any]]:
    """等一条设备上报（dict），超时返回 None。"""
    m = client.wait_for_message(
        topic=topics.report, timeout=timeout,
        predicate=lambda x: isinstance(x.json_obj, dict) and (predicate is None or predicate(x.json_obj)),
    )
    return m.json_obj if m else None


# ============================================================== 判定小工具
def is_dual_sim(report: Optional[Dict[str, Any]]) -> bool:
    """双卡判定（用户要求：双卡设备上报两个 iccid）。

    命中任一即视为双卡：dualSim 标志为 1 / 存在 iccid2 / 出现 2 个以上不同 iccid。
    """
    if not isinstance(report, dict):
        return False
    if str(report.get("dualSim")) in ("1", "true", "True"):
        return True
    if report.get("iccid2"):
        return True
    iccids = {report.get(k) for k in ("iccid", "iccid1", "iccid2") if report.get(k)}
    return len(iccids) >= 2


def parse_ts14(value: Any) -> Optional[datetime]:
    """解析 14 位时间戳字符串 -> datetime；失败返回 None。"""
    if not isinstance(value, str) or len(value) != 14 or not value.isdigit():
        return None
    try:
        return datetime.strptime(value, _TS14)
    except ValueError:
        return None


def boot_uptime_seconds(report: Optional[Dict[str, Any]]) -> Optional[int]:
    """估算设备已开机时长 = currentTime - boot_time（秒）。字段缺失/非法返回 None。"""
    if not isinstance(report, dict):
        return None
    ct = parse_ts14(report.get("currentTime"))
    bt = parse_ts14(report.get("boot_time"))
    if ct is None or bt is None:
        return None
    return int((ct - bt).total_seconds())


def _clean_hex(value: Any) -> str:
    """去掉 MAC 地址里的分隔符（: - .），仅保留十六进制字符。"""
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value if ch.isalnum())


def expected_default_ssid(device: DeviceConfig,
                          baseline: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """恢复出厂后默认 WiFi 名：Boorgeel- + XXXXXX。

    来源由 device.wifi_id_source 决定：
        sn        -> SN 后 6 位（多数设备）
        macaddress-> 设备上报字段 macaddress 后 6 位（部分设备以 wifimac 后 6 位命名）
    返回 (期望ssid, 来源说明)。
    """
    source = getattr(device, "wifi_id_source", "sn") or "sn"
    if source == "macaddress" and baseline is not None:
        mac = _clean_hex(baseline.get("macaddress", ""))
        tail = mac[-6:] if len(mac) >= 6 else mac
        return f"Boorgeel-{tail}", "macaddress(上报字段)"
    tail = (device.sn or "")[-6:]
    return f"Boorgeel-{tail}", "SN后6位"


# ============================================================== 重启监测（reboot / reset 通用）
def watch_reboot(client: MQTTTestClient, topics: DeviceTopics,
                 baseline: Optional[Dict[str, Any]], budget: float = 240.0,
                 offline_gap: float = 100.0) -> Dict[str, Any]:
    """监测设备重启过程，返回结构化结果。

    流程：publish 之后设备应在 ~offline_gap 秒内停止上报（下线），然后在
    offline_gap 内重新上报（启动完成、恢复上报）。返回：
        went_offline   是否检测到下线（上报出现 >offline_gap 的空窗）
        recovered      空窗后是否收到新上报
        post_report    空窗后第一条上报（用于 boot_time / ssid 判定）
        gap_seconds    检测到的最大空窗时长
    """
    result: Dict[str, Any] = {
        "went_offline": False, "recovered": False,
        "post_report": None, "gap_seconds": 0.0,
    }
    deadline = time.time() + budget
    last_ts = time.time()
    max_gap = 0.0
    offline_start: Optional[float] = None
    while time.time() < deadline:
        remaining = deadline - time.time()
        wait = min(remaining, 15.0)
        m = client.wait_for_message(topic=topics.report, timeout=wait,
                                    predicate=lambda x: isinstance(x.json_obj, dict))
        now = time.time()
        if m is None:
            # 本片没收到上报：累计空窗
            gap = now - last_ts
            max_gap = max(max_gap, gap)
            if offline_start is None and gap >= offline_gap:
                offline_start = last_ts
                result["went_offline"] = True
                print(f"  [下线] 距上次上报已 {gap:.0f}s 无新上报，疑似设备重启中…")
            if offline_start is not None and (now - offline_start) >= offline_gap:
                # 已离线足够久，再等等看是否恢复上报
                continue
            continue
        # 收到一条上报
        if offline_start is not None and not result["recovered"]:
            result["recovered"] = True
            result["post_report"] = m.json_obj
            print(f"  [恢复] 设备重新上报，启动完成（空窗约 {now - offline_start:.0f}s）")
            break
        last_ts = now
    result["gap_seconds"] = round(max_gap, 1)
    return result


# ============================================================== 报告保存 / 打印
def save_report(name: str, lines: List[str]) -> Path:
    path = REPORTS / f"cmdtest_{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[已保存] {path}")
    return path


def print_result(passed: bool, label: str) -> str:
    tag = "✅ PASS" if passed else "❌ FAIL"
    print(f"\n  >>> {tag}  {label}")
    return tag


def add_common_args(p: argparse.ArgumentParser) -> None:
    """所有测试脚本共用的命令行参数。"""
    p.add_argument("--device", default=None, help="devices.yaml 里的设备 id（优先）")
    p.add_argument("--sn", default=None, help="设备 SN 或 IMEI（需配合 --group）")
    p.add_argument("--group", default=None, help="topic 族：dl_yc/dl_sn/tc_yc/hs/dt/tc")
    p.add_argument("--env", default=None, help="环境名：test / stag / prod（默认取 env.yaml）")
    p.add_argument("--yes", action="store_true", help="确认执行高危指令（重启/恢复出厂）")
    p.add_argument("--dry-run", action="store_true", help="只生成 payload 不下发（不连 broker）")
    p.add_argument("--report-timeout", type=float, default=None, help="等待上报超时(s)")
    p.add_argument("--ack-timeout", type=float, default=None, help="等待回执超时(s)")
    p.add_argument("--reconnect-interval", type=float, default=None,
                   help="MQTT 自动重连间隔秒（默认跟随 env.yaml，通常 1200=20 分钟；0=关闭）")
    p.add_argument("--quiet", action="store_true", help="少打印过程")


def resolve_timeouts(env, opts) -> Tuple[float, float]:
    rt = getattr(opts, "report_timeout", None) or getattr(env, "report_timeout", 90)
    at = getattr(opts, "ack_timeout", None) or getattr(env, "ack_timeout", 30)
    return float(rt), float(at)


def build_command_safe(protocol: str, key: str, args=None):
    """包装 build_command，统一抛错信息。"""
    try:
        return build_command(protocol, key, tuple(args) if args else None)
    except CommandNotApplicable as exc:
        raise SystemExit(f"[不适用] {exc}")
