#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""MQTT 设备调试工具（单文件，直接运行）

覆盖五类调试能力：
  1. env      —— MQTT 环境调试：DNS/TCP/CONNECT、环回收发自测（QOS0/1/2）、SUBACK 授予 QOS
  2. scan     —— 扫描某个 Topic 族下有哪些设备在推数据
  3. watch    —— 订阅上报 Topic，实时打印设备回传的 payload + 字段校验
  4. send     —— 下发指令，等回执，并等下一次上报验证"是否真的生效"
  5. monitor  —— 长时间监测流量字段（card1_daily_flow 等），识别异常暴涨/异常清零

用法::

    python mqtt_debug.py                                  # 交互菜单

    # scan / watch / monitor 默认不限时：一直运行，按 Ctrl+C 停止时才输出结果
    python mqtt_debug.py watch   --env test --group dl_sn --sn 910260703002024 --with-result
    python mqtt_debug.py monitor --env test --group dl_sn --sn 910260703002024 --window 60
    python mqtt_debug.py scan    --env test --group dl_sn

    # 需要定时跑就给一个大于 0 的 --duration（秒）
    python mqtt_debug.py watch --env test --group dl_sn --sn 910260703002024 --duration 300

    python mqtt_debug.py env --group dl_sn --sn 910260703002024
    python mqtt_debug.py send  --group dl_sn --sn 910260703002024 --cmd wifi_2g --args "QA_2G:REPLACE_ME_123"
    python mqtt_debug.py send  --group dl_sn --sn 910260703002024 --cmd uplink_speed --args 1024

说明
----
* 默认环境 test（`env.yaml` 中的 test，实测需直连 IP 才能收到数据），用 --env 切换。
* 所有订阅默认走**共享订阅**，不会抢走平台侧消费者的消息。
* **`--duration 0`（默认）= 不限时持续运行**，按 Ctrl+C 会先汇总再输出结果，不会丢数据。
* 所有输出同时落到 logs/，关键结论另存 reports/debug_<子命令>_<时间戳>.txt。
"""
from __future__ import annotations

import argparse
import copy
import difflib
import json
import re
import signal
import socket
import sys
import time
import uuid
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Windows 控制台编码兜底，避免中文打印报 GBK 错
try:
    if (sys.stdout.encoding or "").lower().replace("-", "") not in ("utf8",):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# 行缓冲：本工具的使用方式是「一直运行，Ctrl+C 才出结果」。
# 若 stdout 被重定向到文件（默认块缓冲 8KB），进程被终止时缓冲区内容会整块丢失，
# 用户就看不到「观察结果/监测结果」汇总块。强制 line buffering 让每行立即落盘。
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:  # noqa: BLE001
    pass

from core.command_builder import (  # noqa: E402
    CATALOG, PROTO_UNISOC, PROTO_ZTE, CommandError, CommandNotApplicable,
    build_command, validate_command_args,
)
from core.config_loader import list_envs, load_env  # noqa: E402
from core.logger import get_logger, setup_logging  # noqa: E402
from core.mqtt_client import MQTTTestClient, MqttConnectionError  # noqa: E402
from core.topic_builder import TOPIC_PROFILES, build_topics, vendors_by_group  # noqa: E402
from core.validator import validate_report  # noqa: E402

setup_logging("INFO")
log = get_logger("debug")

REPORTS = ROOT / "reports"
REPORTS.mkdir(exist_ok=True)

# Topic 族 -> 指令协议
GROUP_PROTOCOL = {
    "dl_yc": "zte", "dl_sn": "zte", "tc_yc": "zte",
    "hs": "unisoc", "hs_yc": "unisoc", "dt": "unisoc", "tc": "unisoc",
    "zxw": "zte",    # 中兴微（非云卡直连）：zxw/out|result|in/{IMEI}，单层 JSON
    "zxw1": "zte",   # 中兴微（直连，带 device 段）：zxw/device/out|result|in/{IMEI}，单层 JSON
}

# 轮询等待单次阻塞时长(s)。
# 说明：scan / watch / monitor 都是「while 未到截止时间: 取一条消息」的轮询结构。
# 这里给的是**单次阻塞**时长，不是整体等待时长——没消息时最多阻塞这么久就返回 None，
# 外层循环随即检查是否已到 --duration 截止时间，因此不影响「到点即退出」的精度。
# 实测上报周期 60s，取 15s 可显著降低空转次数（CPU 与日志噪音），同时保证
# 一条上报到达后最多 15s 内被处理，不会漏消息（队列本身有缓冲）。
POLL_TIMEOUT = 15.0

# 超过该秒数没有收到任何设备上报，就提示「请检查设备是否在线」。
# 正常设备约 60s 上报一次，100s 足够容纳两三个周期的抖动；每满 100s 提醒一次，
# 收到上报后自动重新计时。
OFFLINE_HINT_SECONDS = 100.0

# currentTime 上报间隔异常阈值(s)：正常约 60s 一报，留 30s 网络抖动容差；
# 相邻两条 currentTime 间隔超过该值 → 判定「上报间隔异常」。
TIME_GAP_DEFAULT_SECONDS = 90.0

# 设备上报时间(currentTime)与本地接收时间的偏差阈值：前后误差超过 5 分钟
# → 判定「时间偏差异常」（设备时钟与本地时间不同步，可能是时钟漂移/未授时）。
TIME_OFFSET_MAX_SECONDS = 300.0

# currentTime 合理范围：早于 2020-01-01（如 2000 年）或晚于本机时间 2 天以上，
# 判定「时间值离谱」（设备时钟异常）。
TIME_MIN_VALID = datetime(2020, 1, 1)

# 自动重连间隔（秒）。实测长连接约 20 分钟会被 broker 踢下线一次，
# 因此默认每 20 分钟**主动**重连一次，把被动掉线变成可控动作；
# 另外连接一旦非主动断开，也会由后台线程自动拉起（5s 起退避重试）。
# 传 0 关闭定时重连（仍保留掉线自愈）。可用 --reconnect-interval 覆盖。
DEFAULT_RECONNECT_INTERVAL = 1200.0
TIME_FUTURE_TOLERANCE = timedelta(days=2)

# absolute（累计上报，如启瑞）模式下的流量上限：日/月累计流量不能超过 3000GB。
# 注意：流量字段值按 KB 解释（与 delta 模式一致）。可用 --daily-max-gb / --monthly-max-gb 覆盖。
ABS_DAILY_MAX_GB = 3000
ABS_MONTHLY_MAX_GB = 3000

# 指令 -> (验证生效时看的上报字段, 期望值计算函数)
VERIFY_RULES: Dict[str, Tuple[Optional[str], Any]] = {
    "wifi_2g": ("ssid", lambda a: str(a[0]).split(":")[0]),
    "wifi_5g": ("ssid", lambda a: str(a[0]).split(":")[0]),
    "sim_switch": ("mainSim", lambda a: str(a[0])),
    "uplink_speed": ("speed_limit_up", lambda a: str(a[0])),
    "downlink_speed": ("speed_limit_down", lambda a: str(a[0])),
    "wifi_channel": ("wifi_channel", lambda a: str(a[0])),
    "wifi_sleep_time": ("wifi_sleep_time", lambda a: str(a[0])),
    "wifi_sleep_flag": ("wifi_sleep_flag", lambda a: str(a[0])),
}

FLOW_FIELDS = [
    "card1_daily_flow", "card1_monthly_flow",
    "card2_daily_flow", "card2_monthly_flow",
    "card3_daily_flow", "card3_monthly_flow",
    "card4_daily_flow", "card4_monthly_flow",
    # ---- 实测固件别名（test 环境 dl/sn 通道 AM200 固件使用这三个字段名）----
    "dayFlow", "monthFlow", "flow",
    # ---- 大塔（dt 族）设备字段（无 network_ 前缀）----
    # 上行 / 下行流量，增量上报，值为本分钟增量（KB 数字或 "3KB" 带单位字符串）。
    "upload_dataflow",                        # 上行（下载/上传中的上传方向）
    "download_dataflow",                      # 下行（下载方向）
    # ---- 拓昌（tc 族，unisoc 协议）network_* 字段 ----
    # 值是 "3KB"/"1.5MB" 这类带单位字符串（见 _num_flow），差值上报：
    # 每条上报的值就是本分钟增量，工具累加；下载单次不能超过 600MB
    # （FIELD_SINGLE_MAX_MB）。
    "network_upload_dataflow",               # 日上传
    "network_download_dataflow",             # 日下载（重点，单次 ≤600MB）
    "network_daily_upload_dataflow",         # 日上传（汇总）
    "network_daily_download_dataflow",       # 日下载（汇总）
    "network_daily_updown_dataflow",         # 日上传+下载（汇总）
    "network_monthly_upload_dataflow",       # 月上传
    "network_monthly_download_dataflow",     # 月下载
    "network_monthly_updown_dataflow",       # 月上传+下载
    "network_total_dataflow_current_card",   # 当前卡总流量（绝对值）
    "network_total_dataflow",                # 总流量（绝对值）
]

# 流量字段归类：delta 模式下据此判断累加进「日计数器」「月计数器」还是「总计数器」。
# “flow” 类字段由设备直接给绝对值，不累加。
_DAILY_FIELDS = {"card1_daily_flow", "card2_daily_flow", "card3_daily_flow",
                 "card4_daily_flow", "dayFlow",
                 "upload_dataflow", "download_dataflow",
                 "network_upload_dataflow", "network_download_dataflow",
                 "network_daily_upload_dataflow", "network_daily_download_dataflow",
                 "network_daily_updown_dataflow"}
_MONTHLY_FIELDS = {"card1_monthly_flow", "card2_monthly_flow", "card3_monthly_flow",
                   "card4_monthly_flow", "monthFlow",
                   "network_monthly_upload_dataflow", "network_monthly_download_dataflow",
                   "network_monthly_updown_dataflow"}
# 总流量字段：几米云卡 / 拓昌等增量上报设备的「当前卡总流量 / 总流量」。
# 这些字段同样是「本分钟增量」，但语义是历史累计总量，跨日 / 跨月【都不清零】，
# 只累加、只判「单次增量超上限 / 累加值不下降」，不判跨日/跨月清零。
_TOTAL_FIELDS = {"network_total_dataflow_current_card", "network_total_dataflow"}

# 拓昌约定：单条上报的增量上限（KB）。上报值即本分钟增量，超过即异常。
# 目前只有日下载明确了 600MB；其余字段沿用全局 --max-delta（默认 800MB）。
FIELD_SINGLE_MAX_MB: Dict[str, float] = {
    "network_download_dataflow": 600,
}


def _flow_category(field: str) -> str:
    if field in _DAILY_FIELDS:
        return "daily"
    if field in _MONTHLY_FIELDS:
        return "monthly"
    if field in _TOTAL_FIELDS:
        return "total"
    return "absolute"  # 例如 flow：设备直接给绝对值


KEY_FIELDS = ["sn", "imei", "iccid", "currentTime", "ssid", "wifiStatus", "mainSim",
              "capacity", "connected_num", "network_status", "rsrp",
              "rssi", "temperature", "uptime", "version"]


# ---------------------------------------------------------------- 输出辅助
def hr(char: str = "-", width: int = 92) -> str:
    return char * width


def title(text: str) -> None:
    print(f"\n{hr('=')}\n  {text}\n{hr('=')}")


def kv(pairs: List[Tuple[str, Any]], indent: str = "  ") -> None:
    for k, v in pairs:
        print(f"{indent}{k:<22}{v}")


def save(name: str, lines: List[str]) -> Path:
    """把结论写入 reports/ 并返回路径。"""
    path = REPORTS / f"debug_{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[已保存] {path}")
    return path


def _write_report(name: str, lines: List[str]) -> Path:
    """把完整执行步骤写入 reports/debug_<name>_*.txt（含时间戳，不打印冗余提示）。

    与 ``save`` 的区别：这里 lines 已是完整流程记录（含每一步 print 内容），
    只负责落盘；文件名带时间戳避免多条指令（批量执行）互相覆盖。
    """
    path = REPORTS / f"debug_{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# 流量值单位 → KB 换算系数（大小写不敏感，兼容 "3KB" / "1.5MB" / "2 GB" 等）
_FLOW_UNIT_KB = {"B": 1 / 1024.0, "KB": 1.0, "MB": 1024.0, "GB": 1024.0 * 1024.0}


def _num_flow(value: Any) -> Optional[float]:
    """解析流量值为 KB（float）。

    兼容三类写法：
    * 数字 / 数字字符串（KB，与既有 delta 字段约定一致）：``1234`` / ``"1234"``
    * 带单位字符串（拓昌 network_* 字段）：``"3KB"`` / ``"1.5MB"`` / ``"2GB"``
    * 解析失败返回 None（调用方按「字段缺失/无效」处理）。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    m = re.match(r"^([0-9.]+)\s*([KkMmGg][Bb])$", s)
    if not m:
        return None
    factor = _FLOW_UNIT_KB[m.group(2).upper()]
    try:
        return float(m.group(1)) * factor
    except ValueError:
        return None


def _dev_time(payload: Dict[str, Any]) -> str:
    """优先用设备上报的 currentTime，否则用本地时间。"""
    ct = str(payload.get("currentTime", ""))
    if len(ct) == 14 and ct.isdigit():
        return f"{ct[0:4]}-{ct[4:6]}-{ct[6:8]} {ct[8:10]}:{ct[10:12]}:{ct[12:14]}"
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _flatten_report(data: Dict[str, Any]) -> Dict[str, Any]:
    """把嵌套结构的设备上报拍平成顶层键值，供监控与导出统一消费。

    背景：拓昌(tc)设备的 payload 是分组的——流量在 ``network_info``、身份在
    ``device_info``（dev_sn / dev_imei1 / dev_imei2）、卡信息在 ``sim_info``、
    时间在 ``system_info.sys_current_time``。而流量看护、字段发现、Excel 导出
    都按顶层键取值，不拍平就会全部「缺字段」（表现为 Excel 只有时间列）。

    规则：
    * 一层子 dict 的键合并进顶层（子键自带前缀 network_*/dev_*/sys_*，不会冲突）；
    * ``sim_info`` 列表里每张卡的所有字段（sim_dbm / sim_signal_level /
      sim_operator / sim_band / sim_imsi / sim_tac 等）**全部**拍平进顶层，
      单卡时保留原字段名（sim_dbm），多卡时加 ``sim{id}_`` 前缀区分；
    * ``sim_info`` 每张卡的 ``sim_iccid`` 仍映射成 ``iccid1``/``iccid2``...，
      当前卡（cur_sim_id 对应）的再派生为 ``iccid``；
    * 派生通用别名（仅在缺失时补，不覆盖真实顶层字段）：
      ``sn``←dev_sn、``imei``←dev_imei1、``currentTime``←sys_current_time
      （"2026-09-28 22:50:53" 转 14 位整数，让 FieldWatcher 的时间判定直接复用）。
    """
    flat: Dict[str, Any] = {}
    cur_sim = data.get("cur_sim_id")
    for k, v in data.items():
        if isinstance(v, dict):
            for sk, sv in v.items():
                flat.setdefault(sk, sv)
        elif k == "sim_info" and isinstance(v, list):
            sim_items = [it for it in v if isinstance(it, dict)]
            multi_sim = len(sim_items) > 1
            for idx, item in enumerate(sim_items):
                # 兼容两种卡字段命名：达诺/拓昌用 sim_iccid，大塔(dt)等直接 iccid。
                iccid = item.get("sim_iccid") or item.get("iccid")
                sid = item.get("sim_id")
                if iccid not in (None, ""):
                    if isinstance(sid, int):
                        flat.setdefault(f"iccid{sid + 1}", iccid)
                    if sid == cur_sim:
                        flat.setdefault("iccid", iccid)
                # 关键：把该卡的**所有字段**拍平进顶层，确保 sim_dbm / sim_signal_level
                # / sim_operator / sim_band / sim_imsi 等信息都能进入 Excel，而不是只留 iccid。
                # * 单卡：保留原字段名（sim_dbm），与上报 JSON 完全一致、最直观；
                # * 多卡：加 sim{id}_ 前缀（sim1_dbm / sim2_dbm）避免字段名冲突。
                # * sim_iccid / iccid 已由上面的 iccid 派生逻辑单独收录，这里跳过，
                #   避免在 flat 里产生冗余的 iccid 槽位干扰 FieldWatcher 的 ICCID 判定。
                slot = sid if isinstance(sid, int) else idx
                for sk, sv in item.items():
                    if sv is None:
                        continue
                    if sk in ("sim_iccid", "iccid"):
                        continue
                    base = sk[4:] if sk.startswith("sim_") else sk
                    key = f"sim{slot}_{base}" if multi_sim else sk
                    flat.setdefault(key, sv)
        else:
            flat[k] = v
    # ---- 派生通用别名（setdefault：有真顶层字段时不覆盖） ----
    flat.setdefault("sn", flat.get("dev_sn"))
    # IMEI 兼容多种命名：拓昌 dev_imei1/dev_imei2、大塔(dt) device_info.imei1、
    # sim_info[].imei；优先单卡 IMEI，其次双卡。
    flat.setdefault("imei", flat.get("dev_imei1") or flat.get("dev_imei2")
                    or flat.get("imei1") or flat.get("imei"))
    if flat.get("iccid") in (None, ""):
        for kk in ("iccid1", "iccid2", "iccid3", "iccid4"):
            if flat.get(kk) not in (None, ""):
                flat["iccid"] = flat[kk]
                break
    # 设备时间兼容多种命名：拓昌 sys_current_time、大塔(dt) system_info.current_time。
    sct = flat.get("sys_current_time") or flat.get("current_time")
    if "currentTime" not in flat and isinstance(sct, str):
        try:
            dt = datetime.strptime(sct, "%Y-%m-%d %H:%M:%S")
            flat["currentTime"] = int(dt.strftime("%Y%m%d%H%M%S"))
        except ValueError:
            pass
    return {k: v for k, v in flat.items() if v is not None}


def _indent_block(text: str, pad: str = "    ") -> str:
    """把多行文本整体缩进（用于打印 MQTTX 风格的缩进 JSON）。"""
    return "\n".join(f"{pad}{line}" if line else line for line in text.splitlines())


# ---- MQTTX 风格打印：topic/Qos 头 + 缩进 JSON + 语法着色（仅终端时启用） ----
_ANSI_KEY = "\033[31m"      # 键名：红
_ANSI_STR = "\033[32m"      # 字符串值：绿
_ANSI_NUM = "\033[33m"      # 数字：黄
_ANSI_LIT = "\033[35m"      # true/false/null：紫
_ANSI_END = "\033[0m"

_JSON_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\])*"(?=\s*:)'                # 键（后面跟冒号）
    r'|"(?:\\.|[^"\\])*"'                       # 字符串值
    r'|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?'        # 数字
    r'|true|false|null'
)


def _colorize_json(text: str) -> str:
    """给 json.dumps(indent=2) 的输出加 MQTTX 同款配色。"""
    def _repl(m: "re.Match[str]") -> str:
        tok = m.group(0)
        if tok.startswith('"'):
            tail = text[m.end():].lstrip()
            color = _ANSI_KEY if tail.startswith(":") else _ANSI_STR
        elif tok in ("true", "false", "null"):
            color = _ANSI_LIT
        else:
            color = _ANSI_NUM
        return f"{color}{tok}{_ANSI_END}"
    return _JSON_TOKEN_RE.sub(_repl, text)


def print_mqttx(topic: str, qos: int, data: Any) -> None:
    """按 MQTTX 风格打印一条上报：

        topic:tc/device/out/601141000633  Qos: 0

        {
          "api_version": "1.0",
          ...
        }

    JSON 缩进 2 格、无额外前缀；重定向到文件时自动关闭着色。
    """
    print(f"\ntopic:{topic}  Qos: {qos}\n")
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        print(f"    {data!r}")
        return
    try:
        if sys.stdout.isatty():
            text = _colorize_json(text)
    except Exception:  # noqa: BLE001 - 着色失败不影响输出
        pass
    print(text)


# ---------------------------------------------------------------- 客户端
def make_client(env, tag: str = "dbg", after_reconnect: Optional[Callable] = None,
                reconnect_interval: Optional[float] = None) -> MQTTTestClient:
    """创建客户端。

    :param reconnect_interval: 覆盖环境的重连间隔（秒）；None=跟随 env.yaml，0=关闭。
    :param after_reconnect:    重连成功后的业务补偿回调（见 MQTTTestClient.reconnect）。
    """
    if reconnect_interval is None:
        reconnect_interval = getattr(env, "reconnect_interval", DEFAULT_RECONNECT_INTERVAL)
    return MQTTTestClient(
        host=env.host, port=env.port, username=env.username, password=env.password,
        client_id_prefix=f"{env.client_id_prefix}_{tag}", keepalive=env.keepalive,
        transport=env.transport, share_group_start=env.share_group_start,
        normalize_leading_slash=env.normalize_leading_slash,
        reconnect_interval=float(reconnect_interval or 0.0),
        auto_recover=True,
        on_status=lambda s: print(f"  {s}"),
        after_reconnect=after_reconnect,
    )


def resolve_reconnect_interval(args, env) -> float:
    """解析自动重连间隔（秒）：命令行 > env.yaml > 内置默认 20 分钟；<=0 表示关闭。"""
    value = getattr(args, "reconnect_interval", None)
    if value is None:
        value = getattr(env, "reconnect_interval", DEFAULT_RECONNECT_INTERVAL)
    return max(0.0, float(value or 0.0))


def resolve(group: str, identity: str):
    if group not in TOPIC_PROFILES:
        raise SystemExit(f"未知 --group={group!r}，可选：{sorted(TOPIC_PROFILES)}")
    protocol = GROUP_PROTOCOL.get(group)
    if protocol is None:
        # 新增 Topic 族时漏配 GROUP_PROTOCOL 会在这里暴露（zxw 曾漏配导致 KeyError）
        raise SystemExit(
            f"Topic 族 {group!r} 未配置指令协议映射，请在 mqtt_debug.py 的 "
            f"GROUP_PROTOCOL 中补充；已配置：{sorted(GROUP_PROTOCOL)}"
        )
    return build_topics(group, identity), protocol


# ================================================================ 1. 环境调试
def cmd_env(args) -> int:
    env = load_env(args.env)
    lines: List[str] = []
    title("1. MQTT 环境调试")
    kv([
        ("环境名", env.name),
        ("Broker", f"{env.host}:{env.port}"),
        ("鉴权", env.username or "无鉴权"),
        ("传输层", env.transport),
        ("keepalive", env.keepalive),
        ("client_id 前缀", env.client_id_prefix),
        ("共享订阅起点", env.share_group_start or "随机"),
        ("归一化前导斜杠", env.normalize_leading_slash),
    ])
    lines.append(f"环境: {env}")

    # --- DNS ---
    print(f"\n{hr()}\n[1/5] DNS 解析")
    try:
        t0 = time.time()
        ip = socket.gethostbyname(env.host)
        print(f"  {env.host} -> {ip}  ({int((time.time()-t0)*1000)} ms)")
        lines.append(f"DNS: {env.host} -> {ip} OK")
    except Exception as exc:  # noqa: BLE001
        print(f"  [失败] DNS 解析失败：{exc}")
        lines.append(f"DNS: FAILED {exc}")
        save("env", lines)
        return 1

    # --- TCP ---
    print(f"\n[2/5] TCP 连通性 {ip}:{env.port}")
    try:
        t0 = time.time()
        with socket.create_connection((ip, env.port), timeout=env.connect_timeout):
            cost = (time.time() - t0) * 1000
        print(f"  TCP 握手成功  ({cost:.0f} ms)")
        lines.append(f"TCP: OK {cost:.0f}ms")
    except Exception as exc:  # noqa: BLE001
        print(f"  [失败] TCP 连接失败：{exc}")
        lines.append(f"TCP: FAILED {exc}")
        save("env", lines)
        return 1

    client = make_client(env, "env")
    try:
        print(f"\n[3/5] MQTT CONNECT (client_id={client.client_id})")
        t0 = time.time()
        client.connect(timeout=env.connect_timeout)
        print(f"  CONNACK 成功  ({int((time.time()-t0)*1000)} ms)")
        lines.append("MQTT CONNECT: OK")

        # --- 环回收发自测 ---
        print(f"\n[4/5] 环回收发自测（发布到自己订阅的临时 topic，验证收发链路与 QOS）")
        loop_topic = f"mqtt_debug/loopback/{uuid.uuid4().hex[:10]}"
        client.subscribe(loop_topic, qos=2, shared=False)
        print(f"  订阅 {loop_topic} -> 授予 QOS {client.last_granted_qos}")
        for qos in (0, 1, 2):
            payload = json.dumps({"qos": qos, "ts": datetime.now().isoformat()})
            client.clear_buffer(loop_topic)
            client.publish(loop_topic, payload, qos=qos)
            msg = client.wait_for_message(topic=loop_topic, timeout=5)
            ok = msg is not None and msg.text == payload
            print(f"  QOS{qos}: {'OK' if ok else '未收到/内容不符'}  (收到 qos={msg.qos if msg else '-'})")
            lines.append(f"环回 QOS{qos}: {'OK' if ok else 'FAILED'}")

        # --- 目标 topic 订阅确认 ---
        print(f"\n[5/5] 目标 Topic 订阅确认")
        if args.group and args.sn:
            topics, protocol = resolve(args.group, args.sn)
            client.subscribe(topics.report, qos=topics.qos_report)
            print(f"  上报 {topics.report}")
            print(f"    -> 实际订阅 {client.subscriptions[-1][1]}，授予 QOS {client.last_granted_qos}")
            if topics.has_result:
                client.subscribe(topics.result, qos=topics.qos_result)
                print(f"  回执 {topics.result} -> 授予 QOS {client.last_granted_qos}")
            if args.check_command:
                client.subscribe(topics.command, qos=topics.qos_command)
                print(f"  下发 {topics.command}（--check-command：订阅以观察平台下发了什么）"
                      f"-> 授予 QOS {client.last_granted_qos}")
            kv([("推断协议", protocol), ("身份类型", topics.identity_type)])
            lines.append(f"目标 topic: {topics}")
        else:
            print("  （未给 --group/--sn，跳过。可用 --group dl_yc --sn <SN> 让工具顺便确认订阅是否成功）")

        print(f"\n{hr()}\n结论：环境可用 ✅")
        lines.append("结论: 环境可用")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[失败] {type(exc).__name__}: {exc}")
        lines.append(f"结论: 失败 {exc}")
        return 1
    finally:
        client.disconnect()
    save("env", lines)
    return 0


# ================================================================ 2. 扫描设备
def cmd_scan(args) -> int:
    env = load_env(args.env)
    groups = [g.strip() for g in args.group.split(",") if g.strip()]
    title("2. 扫描在线设备")
    print(f"  环境：{env}")
    print(f"  族  ：{groups}")
    print(f"  时长：{args.duration}s")

    client = make_client(env, "scan")
    client.connect(timeout=env.connect_timeout)
    for g in groups:
        profile = TOPIC_PROFILES[g]
        client.subscribe(profile.report.format(id="#"), qos=args.qos)
    print(f"  已订阅 {len(groups)} 个族\n{hr()}")

    counter: Counter = Counter()
    sample: Dict[str, str] = {}
    duration = args.duration
    deadline = (time.time() + duration) if duration > 0 else None
    started = time.time()
    interrupted = False
    if deadline is None:
        print(f"\n  持续扫描中（--duration 0 = 不限时）。随时按 Ctrl+C 停止并输出结果。\n{hr()}")
    try:
        while deadline is None or time.time() < deadline:
            msg = client.wait_for_message(topic=None, timeout=POLL_TIMEOUT)
            if msg is None:
                if deadline is not None and time.time() >= deadline:
                    break
                print(f"    ... 运行 {time.time()-started:.0f}s，"
                      f"已发现 {len(counter)} 个设备 / {sum(counter.values())} 条")
                continue
            counter[msg.topic] += 1
            if msg.topic not in sample:
                sample[msg.topic] = msg.text[:200]
                print(f"    [新设备] {msg.topic}")
    except KeyboardInterrupt:
        interrupted = True
        print(f"\n\n[收到 Ctrl+C] 停止扫描，正在汇总结果 ...")
        sys.stdout.flush()
    finally:
        # 中断路径用 wait=False：不做线程 join，避免二次信号把进程连同
        # 未落盘的汇总结果一起杀掉（Windows 退出码 0xC000013A）。
        client.disconnect(wait=not interrupted)

    elapsed = time.time() - started
    print(f"\n{hr()}\n扫描结果：{len(counter)} 个设备，"
          f"累计 {sum(counter.values())} 条，耗时 {elapsed:.0f}s"
          + ("（手动停止）" if deadline is None else ""))
    lines = [f"环境: {env}", f"族: {groups}", f"设备数: {len(counter)}",
             f"耗时: {elapsed:.0f}s"]
    for t, c in counter.most_common(args.top):
        print(f"  {c:>5}  {t}")
        lines.append(f"{c}\t{t}")
    if not counter:
        print("  一条都没收到：确认设备在线 / 族是否选对 / SN-IMEI 寻址是否正确")
    save("scan", lines)
    return 0


# ================================================================ 3. 观察上报
def cmd_watch(args) -> int:
    env = load_env(args.env)
    topics, protocol = resolve(args.group, args.sn)
    # 字段级不变性看护（IMEI/ICCID/currentTime）+ 流量异常监测
    flow_mode_w = _detect_flow_mode(args)
    detector_w: Optional[FlowModeDetector] = (FlowModeDetector()
                                              if flow_mode_w == "auto" else None)
    probe_flats_w: List[Dict[str, Any]] = []   # 自动判定窗口内的上报（判定后回放）
    active_fields_w = None
    if getattr(args, "flow_fields", None):
        active_fields_w = [f.strip() for f in args.flow_fields.split(",") if f.strip()]
    field_watch = FieldWatcher(vendor=getattr(args, "vendor", "") or "",
                               multi_imei=getattr(args, "multi_imei", False),
                               time_gap_seconds=getattr(args, "time_gap",
                                                        TIME_GAP_DEFAULT_SECONDS))
    flow_mon = FlowMonitor(getattr(args, "window", 60),
                           getattr(args, "max_delta", 800 * 1024 * 1024),
                           getattr(args, "window_max", 50 * 1024 * 1024),
                           flow_mode=flow_mode_w if flow_mode_w != "auto" else "delta",
                           fields=active_fields_w,
                           daily_max_kb=getattr(args, "daily_max_gb", ABS_DAILY_MAX_GB) * 1024 * 1024,
                           monthly_max_kb=getattr(args, "monthly_max_gb", ABS_MONTHLY_MAX_GB) * 1024 * 1024,
                           reset_on_reconnect=getattr(args, "reset_on_reconnect", False))
    rec_interval = resolve_reconnect_interval(args, env)
    title("3. 观察设备上报")
    kv([
        ("环境", f"{env.name} {env.host}:{env.port}"),
        ("Topic 族", f"{topics.group}（{TOPIC_PROFILES[topics.group].desc}）"),
        ("身份", f"{topics.identity_type}={topics.identity}"),
        ("上报 Topic", f"{topics.report}  (QOS{topics.qos_report})"),
        ("回执 Topic", f"{topics.result}  (QOS{topics.qos_result})" if topics.has_result else "（该族未定义）"),
        ("推断协议", protocol),
        ("流量统计模式",
         "自动判定（观察上报值序列：出现下降/归零→差值；连续单调递增→累计）"
         if flow_mode_w == "auto"
         else "delta（差值上报：每分钟增量累加，跨日/跨月清零）" if flow_mode_w == "delta"
         else "absolute（累计上报：当日/当月累计，应递增不减少，日/月≤3000GB，跨日/跨月清零）"),
        ("字段看护", f"IMEI={'双(多)' if field_watch.multi_imei else '单'}"
         f" / 厂商={field_watch.vendor or '未指定'}"),
        ("自动重连", f"每 {rec_interval / 60:.0f} 分钟重建连接（含掉线自愈）"
         if rec_interval > 0 else "仅掉线自愈（未设定时重连）"),
        ("时长", "不限时（Ctrl+C 停止）" if args.duration <= 0 else f"{args.duration}s"),
    ])
    print(hr())

    def _after_reconnect(reason: str) -> None:
        """自动重连成功后的双向补偿：时间判定豁免 + 流量累计续接。"""
        field_watch.note_connection_gap(reason)
        flow_mon.note_reconnect(reason)

    client = make_client(env, "watch", reconnect_interval=rec_interval,
                         after_reconnect=_after_reconnect)
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)
    if args.with_result and topics.has_result:
        client.subscribe(topics.result, qos=topics.qos_result)

    field_errs = 0
    rows: List[Dict[str, Any]] = []   # 每条上报一行，供导出 Excel（与 cmd_monitor 一致）

    count, errors, gaps = 0, 0, []
    unique, dup_count, retain_count, dup_flag = 0, 0, 0, 0
    seen: Dict[str, float] = {}          # payload 指纹 -> 首次到达时间
    last_ts: Optional[float] = None      # 仅统计「非重复」消息的到达时刻
    duration = args.duration
    deadline = (time.time() + duration) if duration > 0 else None
    started = time.time()
    interrupted = False
    last_rx: Optional[float] = None          # 最近一次收到报文的时刻（None=还没收到过）
    next_offline_warn = started + OFFLINE_HINT_SECONDS  # 下次提示「可能离线」的时刻
    lines = [f"设备: {topics.identity}", f"Topic: {topics.report}"]
    if deadline is None:
        print(f"\n  持续运行中（--duration 0 = 不限时）。随时按 Ctrl+C 停止并输出结果。\n{hr()}")
    try:
        while deadline is None or time.time() < deadline:
            msg = client.wait_for_message(topic=None, timeout=POLL_TIMEOUT)
            if msg is None:
                if deadline is not None and time.time() >= deadline:
                    break
                now = time.time()
                if count == 0:
                    print(f"    ... 运行 {now-started:.0f}s，暂未收到报文")
                # 超过 OFFLINE_HINT_SECONDS 没有任何报文 → 提示设备可能离线
                if now >= next_offline_warn:
                    idle = now - (last_rx if last_rx is not None else started)
                    print(f"    ⚠ 已 {idle:.0f}s 没有收到设备上报（超过 {OFFLINE_HINT_SECONDS:.0f}s），请检查设备是否在线")
                    next_offline_warn = now + OFFLINE_HINT_SECONDS
                continue
            last_rx = time.time()
            next_offline_warn = last_rx + OFFLINE_HINT_SECONDS
            count += 1
            now = time.time()

            # ---- 重复消息识别：同一 payload 在 --dup-window 内再次到达 ----
            fp = f"{msg.topic}|{msg.payload!r}"
            first = seen.get(fp)
            is_dup = msg.dup or (first is not None and now - first <= args.dup_window)
            if is_dup:
                dup_count += 1
            else:
                unique += 1
                seen[fp] = now
                if last_ts:
                    gaps.append(now - last_ts)
                last_ts = now
            if msg.dup:
                dup_flag += 1
            if msg.retain:
                retain_count += 1

            is_result = topics.has_result and msg.topic == topics.result
            tag = "回执" if is_result else "上报"
            flags = "".join([
                " RETAIN" if msg.retain else "",
                " DUP" if msg.dup else "",
                " 重复" if is_dup and not msg.dup else "",
            ])
            meta = f"[#{count}] {tag}（本地 {datetime.now():%H:%M:%S}{flags}）"

            data = msg.json_obj
            if not isinstance(data, dict):
                # 非 JSON 对象（纯文本 / 十六进制 / base64 等）：无法结构化，打印原文。
                print(f"\ntopic:{msg.topic}  Qos: {msg.qos}\n    [非 JSON 对象] {msg.text[:300]}")
                lines.append(f"[非JSON] {msg.text[:200]}")
                continue
            # MQTTX 风格：topic/Qos 头 + 缩进 JSON（含语法着色）。
            # 无论是否 --raw，只要是 JSON 一律按缩进 JSON 展示（--raw 仅影响后续
            # 是否做字段/流量看护与 Excel 收集，不再影响展示格式）。
            print_mqttx(msg.topic, msg.qos, data)
            if args.raw:
                lines.append(msg.text)
                continue
            # 拓昌等设备字段嵌套在子对象里，拍平后看护才能发现身份/时间/流量字段
            flat = _flatten_report(data)
            print(f"    —— {meta} 设备时间: {_dev_time(flat)}")
            lines.append(json.dumps(data, ensure_ascii=False))

            # 字段不变性 + 流量异常：仅对上报（非回执）做看护。
            # flow_mode_w == auto 时：先观察值序列自动判定上报模式（前几条不产流量异常），
            # 判定完成后按对应模式重建 FlowMonitor 并回放窗口内上报，再继续正常判定。
            report_anoms = []
            if not is_result:
                report_anoms += field_watch.add(flat)
                if detector_w is not None:
                    verdict_w = detector_w.feed(flat)
                    if verdict_w is None:
                        n_w = len(detector_w.samples)
                        print(f"    ⏳ 正在自动判定流量上报模式"
                              f"（{n_w}/{FlowModeDetector.PROBE_LIMIT}），观察字段值序列 ...")
                        probe_flats_w.append(flat)
                    else:
                        flow_mode_w = verdict_w
                        print(f"    ✅ 自动判定完成：该设备为"
                              f"【{'差值上报(delta)' if verdict_w == 'delta' else '累计上报(absolute)'}】")
                        print(f"       依据：{detector_w.reason}")
                        detector_w = None
                        if flow_mon.flow_mode != verdict_w:
                            flow_mon = FlowMonitor(getattr(args, "window", 60),
                                                   getattr(args, "max_delta", 800 * 1024 * 1024),
                                                   getattr(args, "window_max", 50 * 1024 * 1024),
                                                   flow_mode=verdict_w, fields=active_fields_w,
                                                   daily_max_kb=getattr(args, "daily_max_gb", ABS_DAILY_MAX_GB) * 1024 * 1024,
                                                   monthly_max_kb=getattr(args, "monthly_max_gb", ABS_MONTHLY_MAX_GB) * 1024 * 1024,
                                                   reset_on_reconnect=getattr(args, "reset_on_reconnect", False))
                        for pf in probe_flats_w:
                            flow_mon.add(pf)
                        probe_flats_w = []
                        report_anoms += flow_mon.add(flat)   # 判定完成的当前条按新模式处理
                else:
                    report_anoms += flow_mon.add(flat)
            if report_anoms:
                field_errs += len(report_anoms)
                for m in report_anoms:
                    print(f"    ⚠ [字段/流量异常] {m}")

            # 每条上报记一行，供结束时导出 Excel（与 cmd_monitor 一致）：
            # imei/iccid/上报时间/card1_daily_flow/card1_monthly_flow 及所有上报字段。
            if not is_result:
                is_delta_now = flow_mon.flow_mode == "delta"
                seen_w = flow_mon._active_fields
                raw_flows_w = {f: flat.get(f) for f in seen_w}
                rows.append({
                    "dev_time": _dev_time(flat),
                    "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "sn": flat.get("sn") or "",
                    "imei": flat.get("imei") or "",
                    "iccid": flat.get("iccid") or "",
                    "flows": ({f: flow_mon.last_effective.get(f) for f in seen_w}
                              if is_delta_now else raw_flows_w),
                    "raw": raw_flows_w,
                    "flat": dict(flat),
                    "minute_incr": flow_mon.last_minute_incr,
                    "anomalies": report_anoms,
                })

            if not is_result:
                res = validate_report(data, numeric_ok=True, allow_missing=True)
                if res.errors:
                    errors += 1
                    print(f"    [校验错误] {res.errors}")
                elif res.warnings:
                    print(f"    [软告警 {len(res.warnings)} 条] {res.warnings[:2]}")
    except KeyboardInterrupt:
        interrupted = True
        print(f"\n\n[收到 Ctrl+C] 停止采集，正在汇总结果 ...")
        sys.stdout.flush()
    finally:
        # 中断路径 wait=False：不 join 后台线程，确保汇总块一定打印完整
        client.disconnect(wait=not interrupted)

    elapsed = time.time() - started
    title("观察结果")
    avg = (sum(gaps) / len(gaps)) if gaps else 0
    kv([
        ("运行时长", f"{elapsed:.0f}s" + ("（不限时，手动停止）" if deadline is None else "")),
        ("收到条数", count),
        ("去重后条数", unique),
        ("重复消息", f"{dup_count} 条（DUP 标志 {dup_flag} 条）"),
        ("RETAIN 消息", f"{retain_count} 条"),
        ("校验硬错误条数", errors),
        ("字段/流量异常条数", field_errs),
        ("平均间隔(去重)", f"{avg:.1f}s" if gaps else "-"),
        ("最小/最大间隔", f"{min(gaps):.1f}s / {max(gaps):.1f}s" if gaps else "-"),
    ])
    if dup_count:
        print(f"\n  提示：收到 {dup_count} 条重复消息。若设备上报周期本应为 60s，")
        print("       请检查是否有多余订阅、或 broker 重发了同一报文。")
    if count == 0:
        print("\n  未收到任何上报。排查：")
        print("   1) 先跑 `python mqtt_debug.py env --group <族> --sn <SN>` 确认订阅成功")
        print("   2) 再跑 `python mqtt_debug.py scan --group <族>` 看这个族下有没有设备")
        print("   3) 确认 identity_type：云卡/拓昌云卡/拓昌展锐用 SN，黑石/大塔/达诺ASR 用 IMEI")
    elif gaps:
        print(f"\n  上报节奏：平均 {avg:.1f}s 一条（{len(gaps)+1} 条去重报文 / {elapsed:.0f}s）")
    if field_errs:
        print("\n" + "\n".join(field_watch.summary()))
        print("\n" + "\n".join(flow_mon.summary()))
    if detector_w is not None and detector_w.samples:
        print("  ℹ 流量上报模式自动判定未完成（有效样本不足），判定窗口内未做流量异常判定")
    save("watch", lines + [
        f"运行时长: {elapsed:.0f}s", f"条数: {count}", f"去重后: {unique}",
        f"重复: {dup_count}(DUP标志{dup_flag})",
        f"RETAIN: {retain_count}", f"硬错误: {errors}", f"字段/流量异常: {field_errs}",
        f"平均间隔(去重): {avg:.1f}s",
        f"流量模式: {flow_mode_w}",
    ])

    # 导出 Excel：所有上报字段 + 流量明细 + 异常标记（与 cmd_monitor 一致）。
    # 累计上报(absolute)与差值上报(delta)都要导出，字段包含 imei/iccid/上报时间/
    # card1_daily_flow/card1_monthly_flow 及上报的所有字段。
    # 落盘阶段屏蔽 Ctrl+C：避免用户在保存 Excel 时再次按键把文件写坏。
    with _suppress_interrupt():
        xlsx = _export_flow_xlsx(rows, flow_mon.anomalies,
                                  is_delta=(flow_mon.flow_mode == "delta"),
                                  fields=flow_mon._active_fields,
                                  filename_prefix=f"{topics.group}{topics.identity}")
    if xlsx:
        print(f"  [Excel] 上报明细已导出：{xlsx}")
    return 1 if field_errs else 0


# ================================================================ 4. 下发并验证
# 交互菜单展示顺序 = 推荐执行顺序：限速 → 切卡 → WiFi → 休眠 → 重启
# → 恢复出厂（倒数第二）→ 关机（最后）。「0=自动执行全部」即按此顺序跑。
COMMAND_MENU_ORDER = (
    "uplink_speed", "downlink_speed", "sim_switch", "second_auth",
    "wifi_2g", "wifi_5g", "wifi_sleep_flag", "wifi_sleep_time",
    "reboot", "reset", "power_off",
)


def command_menu_keys() -> List[str]:
    """交互菜单要显示的指令 key（按推荐执行顺序）。

    * menu_hidden（黑名单/OTA/信道，按约定不测试）不列出；
    * CATALOG 新增但未登记进 COMMAND_MENU_ORDER 的指令追加在末尾，保证不遗漏。
    """
    visible = [k for k in COMMAND_MENU_ORDER
               if k in CATALOG and not CATALOG[k].menu_hidden]
    extra = [k for k, s in CATALOG.items()
             if not s.menu_hidden and k not in visible]
    return visible + extra


def resolve_command_choice(raw: str, keys: List[str]) -> Tuple[Optional[List[str]], str]:
    """解析指令菜单的「序号」输入（2026-10-07 现场要求：输序号，不输指令名）。

    返回 ``(选中的 key 列表, 错误提示)``：
    * 空输入                              -> ``(None, "")``   返回菜单
    * ``0`` / ``a`` / ``all`` / ``全部``   -> 全部指令（按菜单顺序）
    * ``3``                                -> 单个序号
    * ``1,3,5`` / ``1 3 5``                -> 多选（按输入顺序执行，自动去重）
    * 直接输指令 key（如 ``wifi_2g``）     -> 兼容老习惯，也能选中
    * 无效输入                             -> ``([], 错误说明)``，调用方打印后重问
    """
    text = (raw or "").strip().lower()
    if not text:
        return None, ""
    parts = [p for p in text.replace("，", ",").replace(" ", ",").split(",") if p]
    if any(p in ("0", "a", "all", "全部") for p in parts):
        return list(keys), ""
    picked: List[str] = []
    for p in parts:
        if p.isdigit() and 1 <= int(p) <= len(keys):
            k = keys[int(p) - 1]
        elif p in keys:
            k = p
        else:
            close = difflib.get_close_matches(p, keys, n=3, cutoff=0.5)
            hint = f"（最接近：{', '.join(close)}）" if close else ""
            return [], f"无效序号/指令 {p!r}：请输入 1-{len(keys)} 的序号，0=全部{hint}"
        if k not in picked:
            picked.append(k)
    if not picked:
        return [], f"未识别任何序号：{raw!r}"
    return picked, ""


def _expect_from_payload(cmd, field: str) -> str:
    """从已渲染的下发 payload 反推「验证生效」的期望值（批量/默认参数场景）。

    ``build_command`` 渲染的 payload 就是设备收到的实际值，据此推导期望值，
    比依赖 VERIFY_RULES 的 lambda 取 args[0] 更稳健（后者在批量模式 args=[] 会越界）。
    """
    obj = getattr(cmd, "obj", None)
    if not isinstance(obj, dict):
        return ""
    # 展锐/ASR：{"cmds":[{"cmd_name":..., "cmd_params":{...}}]}
    if "cmds" in obj and isinstance(obj["cmds"], list) and obj["cmds"]:
        p = obj["cmds"][0].get("cmd_params", {})
        key_map = {
            "wifi_2g": "hotspot_name", "wifi_5g": "hotspot_name",
            "sim_switch": "sim_id", "uplink_speed": "value",
            "downlink_speed": "value", "wifi_sleep_time": "mode",
            "second_auth": "switch",
        }
        key = key_map.get(cmd.key)
        if key and key in p:
            return str(p[key])
        # 无参数指令（reboot/recovery/power_off）没有可观测的数值期望
        return ""
    # 中兴微：单层 JSON
    if cmd.key in ("wifi_2g", "wifi_5g"):
        raw = str(obj.get("ssid_pwd", ""))
        return raw.split(":", 1)[0]        # 期望值是账号（上报 ssid 应变成账号）
    if cmd.key == "sim_switch":
        return str(obj.get("simSwitch", ""))
    if cmd.key == "uplink_speed":
        return str(obj.get("speed_uplink", ""))
    if cmd.key == "downlink_speed":
        return str(obj.get("speed_downlink", ""))
    if cmd.key == "wifi_sleep_time":
        return str(obj.get("wifi_sleep_time", ""))
    if cmd.key == "wifi_sleep_flag":
        return str(obj.get("wifi_sleep_flag", ""))
    if cmd.key == "wifi_channel":
        return str(obj.get("wifi_channel", ""))
    if cmd.key == "second_auth":
        return str(obj.get("second_auth", ""))
    return ""


def cmd_send(args) -> int:
    env = load_env(args.env)
    topics, protocol = resolve(args.group, args.sn)
    # 前置条件：显式指定的指令集优先（中兴微 zte / 展锐·ASR unisoc），
    # 避免 Topic 族协议推断与设备实际固件不一致时下发错协议的指令。
    forced = getattr(args, "protocol", None)
    if forced in (PROTO_ZTE, PROTO_UNISOC):
        protocol = forced

    try:
        cmd = build_command(protocol, args.cmd, tuple(args.args) if args.args else None)
    except CommandNotApplicable as exc:
        msg = f"[不适用] {exc}"
        print(msg)
        _write_report("send", [f"设备: {getattr(args, 'sn', '')}", f"指令: {getattr(args, 'cmd', '')}", msg])
        return 2
    except CommandError as exc:
        msg = f"[错误] {exc}"
        print(msg)
        _write_report("send", [f"设备: {getattr(args, 'sn', '')}", f"指令: {getattr(args, 'cmd', '')}", msg])
        return 2
    if not cmd.applicable:
        msg = f"[不适用] {cmd.reason}"
        print(msg)
        _write_report("send", [f"设备: {topics.identity_type}={topics.identity}",
                               f"指令: {cmd.label} ({cmd.key})", msg])
        return 2

    # 日志记录器：所有执行步骤（下发/回执/验证/超时/拦截等）都 print + 记入 lines，
    # 最终统一写进 reports/debug_send_*.txt，便于事后追溯完整流程。
    lines: List[str] = []

    def record(text: str = "") -> None:
        """打印一行，并同步记入调试日志（text 为空则只记录空行）。"""
        print(text)
        lines.append(text)

    title("4. 指令下发 + 生效验证")
    for k, v in [("设备", f"{topics.identity_type}={topics.identity}"),
                 ("协议", protocol),
                 ("指令", f"{cmd.label} ({cmd.key})"),
                 ("下发 Topic", f"{topics.command}  (QOS{topics.qos_command})"),
                 ("回执 Topic", topics.result if topics.has_result else "（无）"),
                 ("回执模式", cmd.ack_mode),
                 ("payload", cmd.payload)]:
        record(f"  {k:<22}{v}")
    if args.dry_run:
        record("\n[dry-run] 只生成不下发")
        _write_report("send", lines)
        return 0
    if cmd.dangerous and not args.yes:
        record("\n[已拦截] 这是高危指令（重启/恢复出厂/关机/OTA），确认请加 --yes")
        _write_report("send", lines)
        return 3

    client = make_client(env, "send")
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)
    has_result = topics.has_result and cmd.expect_ack
    if has_result:
        client.subscribe(topics.result, qos=topics.qos_result)

    try:
        # 基线上报（可选）
        baseline = None
        if args.verify:
            record(f"\n{hr()}\n[1/4] 取一条基线上报（最多等 {args.report_timeout}s）")
            m = client.wait_for_message(topic=topics.report, timeout=args.report_timeout,
                                        predicate=lambda x: isinstance(x.json_obj, dict))
            if m:
                baseline = m.json_obj
                record(f"  基线: {json.dumps({k: baseline.get(k) for k in KEY_FIELDS if k in baseline}, ensure_ascii=False)}")
            else:
                record("  [警告] 未取到基线上报，仍继续下发")

        # 下发
        record("\n[2/4] 下发指令")
        if has_result:
            client.clear_buffer(topics.result)
        client.publish(topics.command, cmd.payload, qos=topics.qos_command)
        record(f"  -> {topics.command}\n     {cmd.payload}")

        # 回执
        receipt = None
        record(f"\n[3/4] 等待回执（{args.ack_timeout}s）")
        if not has_result:
            record("  该指令协议定义无回执 / 该族无回执 Topic，跳过")
        else:
            m = client.wait_for_receipt(topics.result, cmd.ack_name, args.ack_timeout)
            if m is None:
                record(f"  [超时] 未收到 cmd={cmd.ack_name} 的回执")
                # 诊断：把「收到了但 cmd 不匹配」的回执捞出来，直接看出正确的 cmd 名
                others = [x for x in client.unmatched(topics.result)
                          if isinstance(x.json_obj, dict) and "cmd" in x.json_obj]
                if others:
                    record(f"  [提示] 实际收到了 {len(others)} 条回执，cmd 与期望不符，"
                           f"请核对 command_builder 里的 {protocol}_ack_name：")
                    for x in others[:5]:
                        record(f"        {x.text}")
                    lines.append("回执: cmd 不匹配 -> " + "; ".join(x.text for x in others[:3]))
                else:
                    record(f"  [提示] {topics.result} 上一条报文都没有 —— "
                           f"该族可能没有回执通道，或设备固件未实现")
                    lines.append("回执: 超时（该 topic 无任何报文）")
            else:
                receipt = m.json_obj
                record(f"  <- {m.topic}\n     {m.text}")
                ok = str(receipt.get("result")) == "1"
                record(f"  回执判定：{'成功 result=1' if ok else '失败 result=%s' % receipt.get('result')}")
                lines.append(f"回执: {m.text}")

        # 生效验证
        record("\n[4/4] 验证是否生效")
        if not args.verify:
            record("  已跳过（--no-verify）")
        else:
            field, expect_fn = VERIFY_RULES.get(cmd.key, (None, None))
            if not field:
                record(f"  指令 {cmd.key} 没有内置的上报字段映射，请用 --verify-field/--expect 手动指定")
            else:
                # 期望值优先从「实际生效参数」取：参数显式给出用显式值；否则（批量
                # 模式 args=[]，走内置默认参数）用 build_command 已渲染好的默认值，
                # 避免对空元组做 a[0] 取下标导致 IndexError。
                expect = None
                if args.args:
                    expect = str(expect_fn(tuple(args.args))) if expect_fn else None
                elif expect_fn is not None:
                    expect = _expect_from_payload(cmd, field)
                if args.expect:
                    expect = args.expect
                if args.verify_field:
                    field = args.verify_field
                record(f"  观测字段={field}  期望={expect}  基线={baseline.get(field) if baseline else '-'}")
                client.clear_buffer(topics.report)
                m = client.wait_for_message(topic=topics.report, timeout=args.report_timeout,
                                            predicate=lambda x: isinstance(x.json_obj, dict))
                if m is None:
                    record(f"  [超时] 未在 {args.report_timeout}s 内收到生效后的上报")
                    lines.append("生效验证: 超时")
                else:
                    after = m.json_obj
                    actual = str(after.get(field))
                    record(f"  上报原文: {m.text[:400]}")
                    record(f"  实际值  : {field}={actual}")
                    hit = (expect is None) or (actual == expect)
                    record(f"  生效判定：{'✅ 已生效' if hit else '❌ 未生效'}"
                           f"（期望 {expect} / 实际 {actual}）")
                    lines.append(f"生效验证: {'生效' if hit else '未生效'} {field}={actual} expect={expect}")
    finally:
        client.disconnect()
    _write_report("send", lines)
    return 0


def run_commands_batch(keys: List[str], common) -> None:
    """多选 / 自动执行全部模式：按顺序逐条下发，每条使用内置默认参数。

    * common：已收集好公共参数的对象（env/group/sn/protocol/dry_run/yes/verify/
      ack_timeout/report_timeout），cmd/args/verify_field/expect 逐条覆盖；
    * args 置空列表 -> build_command 自动取内置默认参数；
    * 单条失败（不适用 / 超时 / 报错）**不中断批次**，最后统一汇总判定。
    """
    status_map = {0: "✅ 完成", 1: "❌ 执行出错", 2: "⛔ 不适用/参数错误", 3: "🚫 高危未确认"}
    results: List[Tuple[str, str, int]] = []
    total = len(keys)
    for i, key in enumerate(keys, 1):
        spec = CATALOG[key]
        print("\n" + hr("="))
        print(f"  批量执行 [{i}/{total}]：{spec.label}（{key}）")
        print(hr("="))
        b = copy.copy(common)
        b.cmd = key
        b.args = []              # 使用内置默认参数
        b.verify_field = None    # 多指令场景无法逐条手填，用内置映射
        b.expect = None
        try:
            rc = cmd_send(b)
        except Exception as exc:  # noqa: BLE001
            log.exception("批量执行 %s 出错", key)
            print(f"  ! 执行出错：{exc.__class__.__name__}: {exc}")
            rc = 1
        results.append((key, spec.label, rc))

    print("\n" + hr("="))
    print(f"  批量执行汇总（共 {total} 条）")
    print(hr("="))
    ok = 0
    for i, (key, label, rc) in enumerate(results, 1):
        mark = status_map.get(rc, f"❌ 退出码 {rc}")
        ok += 1 if rc == 0 else 0
        print(f"   {i:>2}  {key:<18}{label}{'' if mark.startswith('✅') else '  ' + mark}")
    tail = ("✅ 全部下发完成" if ok == total
            else f"❌ {total - ok}/{total} 条未成功，原因见上方各条输出")
    print(hr("-"))
    print(f"  判定：{tail}")


# ================================================================ 5. 流量长时间监测
class FlowMonitor:
    """流量字段异常检测。

    检测规则
    --------
    delta 模式（差值上报，如达诺）：
    * SPIKE          相邻两条上报之间增量 > --max-delta（默认 800MB，按 KB 解释）
    * WINDOW_SPIKE   一个统计窗口（默认 60s）内增量 > --window-max
    * RESET_DAILY    日计数器在非 0 点跨日时回退（异常清零）
    * RESET_MONTHLY  月计数器在非月初 1 号回退（异常清零）
    * INVALID        字段缺失或不是数字

    absolute 模式（累计上报，适用于所有「累计上报」的厂家设备，不限于某一家）——
    上报值即当日/当月累计流量，判定规则如下（除此之外不再做任何阈值判定）：
    * RESET_DAILY    日累计值下降且不是跨日（过 24:00）清零
                      ——「当天统计应递增，不能减少」
    * RESET_MONTHLY  月累计值下降且不是跨月（次月 1 号）清零
                      ——「当月统计应递增，不能减少」
    * MAX_DAILY      日累计流量超过 --daily-max-gb（默认 3000GB）
    * MAX_MONTHLY    月累计流量超过 --monthly-max-gb（默认 3000GB）
    * INVALID        字段缺失或不是数字
    说明：absolute 模式**不做**「单条增量 / 窗口暴涨」等阈值判定（累计上报的增量
      大小不代表异常），也不会做窗口阈值判定——只判「递增 / 不减少 / 不超 3000G」。
    """

    def __init__(self, window: float, max_delta: float, window_max: float,
                 flow_mode: str = "absolute",
                 fields: Optional[List[str]] = None,
                 daily_max_kb: Optional[float] = None,
                 monthly_max_kb: Optional[float] = None,
                 reset_on_reconnect: bool = False) -> None:
        self.window = window
        self.max_delta = max_delta
        self.window_max = window_max
        self.flow_mode = flow_mode
        # fields=None：根据实际收到的 payload 动态发现字段；
        # fields=[...]：只监测用户明确关注的字段，避免输出一堆 null。
        self.fields = fields
        self._active_fields: List[str] = list(fields) if fields else []
        self.prev: Dict[str, Optional[float]] = {}
        self.prev_time: Optional[float] = None
        self.window_base: Dict[str, Optional[float]] = {}
        self.window_start = time.time()
        self.anomalies: List[Dict[str, Any]] = []
        self.max_seen: Dict[str, float] = {}
        self.reports = 0
        self.windows: List[Dict[str, Any]] = []
        # delta 模式：累加计数器（单位 KB）
        self.daily_acc: Dict[str, float] = {}
        self.monthly_acc: Dict[str, float] = {}
        # total（总流量）累加计数器：跨日/跨月均不清零（历史累计总量）
        self.total_acc: Dict[str, float] = {}
        self.last_dt: Optional[datetime] = None   # 上一条上报的设备时间（用于跨日/跨月判定）
        # delta 模式下阈值按 KB 解释（原始默认值是字节）
        self.max_delta_kb = (max_delta / 1024.0) if flow_mode == "delta" else None
        self.window_max_kb = (window_max / 1024.0) if flow_mode == "delta" else None
        # absolute（累计上报）模式：日/月累计流量上限（KB），None = 不限
        self.daily_max_kb = daily_max_kb
        self.monthly_max_kb = monthly_max_kb
        # 最近一条上报的设备时间（absolute 模式也记录，用于跨日/跨月清零判定）
        self.last_dev_dt: Optional[datetime] = None
        # 每次 add 之后的有效值 / 原始值 / 本分钟增量，供实时打印与导出
        self.last_effective: Dict[str, Any] = {}
        self.last_raw: Dict[str, Any] = {}
        self.last_minute_incr: Optional[float] = None
        # 「有上报但没数据」判定：首条上报时刻 / 最近一次出现非 0 流量的时刻
        self.first_rx_ts: Optional[float] = None
        self.last_nonzero_ts: Optional[float] = None
        # ---- 自动重连时的累计流量续接（仅 delta 模式需要）----
        # 默认 False：工具自己发起的重连【不清零】，之前的累计值带着一起往上加；
        # 只有用户手动停止（Ctrl+C）进程才清零。设 True 则每次重连都从头累计
        # （--reset-on-reconnect，用于需要对账到「本次连接」粒度的场景）。
        self.reset_on_reconnect = bool(reset_on_reconnect)
        self.reconnect_count = 0                # 工具侧自动重连次数
        self.carryover_snapshot: Dict[str, float] = {}  # 每次重连前的累计值快照
        self._pending_carry_check = False       # 重连后第一条待做「续接」校验

    def note_reconnect(self, reason: str = "MQTT 客户端重连") -> None:
        """客户端**自动重连**成功后的补偿（由 after_reconnect 回调驱动）。

        差值上报（delta）模式下，工具侧累加的日/月计数器属于「本次会话」的
        统计结果。约定：

        * **工具自动重连（定时重连 / 掉线自愈）**：不是新的一次会话，累计值
          **必须保留**，重连后第一条上报在原有累计值上继续往上加
          （例：重连前 card1_daily_flow 累计 1000KB，重连后收到 +20KB
          → 结果 1020KB，而不是 20KB）；
        * **用户手动断开 / Ctrl+C 停止**：进程结束，计数自然清零。

        因此这里默认只**快照**当前累计值，并在重连后第一条上报时校验偏移量
        确实被计入（见 ``add()`` 末尾的 CARRY_BREAK 判定）。
        """
        self.reconnect_count += 1
        if self.flow_mode != "delta":
            # absolute 模式：上报值本身就是设备侧累计值，重连不影响判定基准，
            # 仅需把 prev 留 Pin 定，确保「递增」比对连续。
            log.info("自动重连（%s）第 %d 次：absolute 模式累计值由设备上报，无需续接",
                     reason, self.reconnect_count)
            return
        if not self._active_fields:
            return

        self.carryover_snapshot = {}
        for f in self._active_fields:
            cat = _flow_category(f)
            if cat == "daily":
                self.carryover_snapshot[f] = self.daily_acc.get(f, 0.0)
            elif cat == "monthly":
                self.carryover_snapshot[f] = self.monthly_acc.get(f, 0.0)
            elif cat == "total":
                self.carryover_snapshot[f] = self.total_acc.get(f, 0.0)

        if self.reset_on_reconnect:
            for f in list(self.daily_acc) + list(self.monthly_acc) + list(self.total_acc):
                self.daily_acc[f] = 0.0
                self.monthly_acc[f] = 0.0
                self.total_acc[f] = 0.0
            self.prev = {f: None for f in self.prev}
            self.window_base = {f: None for f in self.window_base}
            print(f"    [重连清零] 第 {self.reconnect_count} 次重连（{reason}）："
                  f"按 --reset-on-reconnect 已从 0 重新累计")
            return

        self._pending_carry_check = True
        shown = ", ".join(f"{f}={v:,.0f}KB" for f, v in self.carryover_snapshot.items())
        print(f"    [流量续接] 第 {self.reconnect_count} 次重连（{reason}）："
              f"累计流量不清零，新上报在原值上继续累加 —— {shown or '（暂无流量字段）'}")
        log.info("自动重连（%s）第 %d 次：delta 计数器保留 %s",
                 reason, self.reconnect_count, self.carryover_snapshot)

    def _ensure_field(self, f: str) -> None:
        """把字段加入活跃字段列表，并初始化相关状态。"""
        if f not in self._active_fields:
            self._active_fields.append(f)
        if f not in self.prev:
            self.prev[f] = None
        if f not in self.window_base:
            self.window_base[f] = None
        cat = _flow_category(f)
        if cat == "daily" and f not in self.daily_acc:
            self.daily_acc[f] = 0.0
        if cat == "monthly" and f not in self.monthly_acc:
            self.monthly_acc[f] = 0.0
        if cat == "total" and f not in self.total_acc:
            self.total_acc[f] = 0.0

    def _acc_for(self, f: str) -> Dict[str, float]:
        """按字段类别返回对应的累加计数器字典（daily / monthly / total）。"""
        cat = _flow_category(f)
        if cat == "daily":
            return self.daily_acc
        if cat == "monthly":
            return self.monthly_acc
        return self.total_acc

    def add(self, payload: Dict[str, Any]) -> List[str]:
        """处理一条上报，返回本条产生的异常描述列表。

        absolute 模式：上报值即「当日/当月累计流量」，直接比对相邻上报。
        delta 模式：达诺云卡方案——上报值是「本分钟增量(KB)」，此处维护累加
            计数器；跨日 0:00 清零日计数器、跨月 1 号 0:00 清零月计数器。
            异常检测（SPIKE / WINDOW_SPIKE / RESET）作用在「累加后的有效值」上，
            阈值按 KB 解释。
        """
        self.reports += 1
        now = time.time()
        dev_t = _dev_time(payload)
        try:
            t = datetime.strptime(dev_t, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            t = datetime.now()
        found: List[str] = []
        eff: Dict[str, Any] = {}
        raw: Dict[str, Any] = {}
        minute_incr = 0.0   # 本分钟各计数器累加的 KB 总和（delta 模式）

        # ---- 跨日 / 跨月清零（仅 delta 模式）----
        daily_reset = monthly_reset = False
        if self.flow_mode == "delta" and self.last_dt is not None and t > self.last_dt:
            if t.day != self.last_dt.day:
                daily_reset = True
                for f in _DAILY_FIELDS:
                    self.daily_acc[f] = 0.0
                log.info("[日清零] 计数器归零：%s", dev_t)
                print(f"    [日清零] 日流量计数器归零：{dev_t}")
            if t.month != self.last_dt.month:
                monthly_reset = True
                for f in _MONTHLY_FIELDS:
                    self.monthly_acc[f] = 0.0
                log.info("[月清零] 计数器归零：%s", dev_t)
                print(f"    [月清零] 月流量计数器归零：{dev_t}")
        if self.flow_mode == "delta":
            self.last_dt = t

        # ---- 确定本条要处理的活跃字段 ----
        # 用户指定了 fields：严格只处理这些字段；
        # 未指定：根据当前 payload 中出现且非 null 的字段动态发现。
        if self.fields:
            present = self.fields
        else:
            present = [f for f in FLOW_FIELDS
                       if f in payload and payload.get(f) is not None]
        for f in present:
            self._ensure_field(f)

        for f in self._active_fields:
            v = _num_flow(payload.get(f))
            raw[f] = payload.get(f) if f in payload else None

            if f not in payload or v is None:
                if self.flow_mode != "delta" and self.prev.get(f) is not None:
                    self._log("INVALID", f, payload, f"字段缺失或非数字：{payload.get(f)!r}")
                    found.append(f"{f} 无效")
                # 缺失时沿用上次有效值（避免计数器断档 / 误报）
                eff[f] = self.prev.get(f)
                continue

            if self.flow_mode == "delta":
                cat = _flow_category(f)
                if cat == "absolute":
                    # flow 等绝对值字段：按原逻辑处理
                    self.max_seen[f] = max(self.max_seen.get(f, 0), v)
                    prev = self.prev.get(f)
                    if prev is not None:
                        delta = v - prev
                        if delta < 0:
                            self._log("RESET", f, payload,
                                      f"{f} 异常回退 {prev} -> {v}（不在清零时点 {dev_t}）")
                            found.append(f"{f} 异常回退 {prev}->{v}")
                        elif self.max_delta and delta > self.max_delta:
                            self._log("SPIKE", f, payload,
                                      f"{f} 单次增量 {delta:,.0f} 超过阈值 {self.max_delta:,.0f}")
                            found.append(f"{f} 暴涨 +{delta:,.0f}")
                    eff[f] = v
                    self.prev[f] = v
                    continue

                # ---- daily / monthly / total 累加 ----
                if v < 0:
                    self._log("NEG_DELTA", f, payload,
                              f"{f} 本分钟增量为负 {v}（计数器不应下降）")
                    found.append(f"{f} 增量异常 {v}")
                    eff[f] = self._acc_for(f).get(f)
                    continue
                # 单条上报上限（拓昌约定：日下载 network_download_dataflow
                # 单次不能超过 600MB；差值上报的「上报值」就是「本分钟增量」）
                single_cap_kb = FIELD_SINGLE_MAX_MB.get(f)
                if single_cap_kb is not None and v > single_cap_kb * 1024:
                    self._log("SINGLE_MAX", f, payload,
                              f"{f} 单次上报增量 {v:,.0f}KB（约 {v / 1024 / 1024:.1f}GB）"
                              f"超过单次上限 {single_cap_kb:,.0f}MB")
                    found.append(f"{f} 单次超上限 {v / 1024 / 1024:.1f}GB")
                acc = self._acc_for(f)
                acc[f] += v
                # 本分钟增量列只统计「日」字段：日/月字段上报的是同一笔流量，
                # 月字段仅重置时点不同，计入会重复计算；total 字段也是同一笔
                # 流量的「历史累计总量」维度，同样不重复计入。
                if cat == "daily":
                    minute_incr += v
                cur_eff = acc[f]
                eff[f] = cur_eff
                self.max_seen[f] = max(self.max_seen.get(f, 0), cur_eff)
                # 异常检测：与上次有效值比较（清零时点附近跳过 RESET；total 字段
                # 跨日/跨月均不清零，因此永远不跳过回退判定）
                prev_eff = self.prev.get(f)
                if prev_eff is not None and not (cat == "daily" and daily_reset) \
                        and not (cat == "monthly" and monthly_reset):
                    delta_eff = cur_eff - prev_eff
                    if delta_eff < 0:
                        kind = {"daily": "RESET_DAILY", "monthly": "RESET_MONTHLY",
                                "total": "RESET_TOTAL"}[cat]
                        self._log(kind, f, payload,
                                  f"{f} 计数器异常回退 {prev_eff} -> {cur_eff}（不在清零时点 {dev_t}）")
                        found.append(f"{f} 异常回退 {prev_eff}->{cur_eff}")
                    elif self.max_delta_kb and delta_eff > self.max_delta_kb:
                        self._log("SPIKE", f, payload,
                                  f"{f} 单分钟增量 {delta_eff:,.0f}KB 超过阈值 "
                                  f"{self.max_delta_kb:,.0f}KB")
                        found.append(f"{f} 暴涨 +{delta_eff:,.0f}KB")
                self.prev[f] = cur_eff
                continue

            # ===== absolute 模式（累计上报，如启瑞）=====
            # 规则：当天/当月累计值应**递增，不能减少**（跨日/跨月清零除外）；
            #       日累计不超过 --daily-max-gb（默认 3000GB），月累计同理。
            #       不再做「单条增量超阈值」的 SPIKE 判定。
            self.max_seen[f] = max(self.max_seen.get(f, 0), v)
            prev = self.prev.get(f)
            cat_abs = _flow_category(f)          # daily / monthly / absolute
            if prev is not None:
                delta = v - prev
                if delta < 0:
                    # 清零是否合理：必须设备时间确实跨日（过 24:00）/ 跨月（次月 1 号）。
                    # 只有日期真正推进才算合法清零；同一天 / 同一月内的下降一律判异常，
                    # 不再用「0:00~0:05 / 每月1号0:00~0:10」这类时间窗兜底（会误把
                    # 同日 00:02 的下降当成清零）。
                    if cat_abs == "daily":
                        ok_reset = (self.last_dev_dt is not None
                                   and t.date() != self.last_dev_dt.date())
                    elif cat_abs == "monthly":
                        ok_reset = (self.last_dev_dt is not None
                                   and (t.year, t.month) != (self.last_dev_dt.year,
                                                             self.last_dev_dt.month))
                    else:
                        ok_reset = False
                    if ok_reset:
                        log.info("[流量清零] %s %s: %s -> %s （%s，符合规范）",
                                 dev_t, f, prev, v,
                                 "日清零" if cat_abs == "daily" else "月清零")
                        reset_label = ("日清零(过24点)" if cat_abs == "daily"
                                       else "月清零(次月)")
                        print(f"    [流量清零] {dev_t} {f}: {prev:,.0f} -> {v:,.0f}"
                              f"（{reset_label}，符合规范）")
                    else:
                        kind = "RESET_DAILY" if cat_abs == "daily" else "RESET_MONTHLY"
                        period = "当天" if cat_abs == "daily" else "当月"
                        self._log(kind, f, payload,
                                  f"{f} {period}累计流量下降 {prev:,.0f} -> {v:,.0f}"
                                  f"（{period}统计应递增，不能减少；{dev_t}）")
                        found.append(f"{f} {period}累计下降 {prev:,.0f}->{v:,.0f}")
            # 上限判定：日/月累计流量不能超过 3000GB（默认，可用参数覆盖）
            cap = None
            if cat_abs == "daily":
                cap = self.daily_max_kb
            elif cat_abs == "monthly":
                cap = self.monthly_max_kb
            if cap is not None and v > cap:
                gb = cap / (1024 * 1024)
                period = "当日" if cat_abs == "daily" else "当月"
                kind = "MAX_DAILY" if cat_abs == "daily" else "MAX_MONTHLY"
                self._log(kind, f, payload,
                          f"{f} {period}累计流量 {v:,.0f}KB（约 {v/1024/1024:,.1f}GB）"
                          f"超过最大流量 {gb:,.0f}GB")
                found.append(f"{f} {period}累计超上限 +{v:,.0f}KB")
            eff[f] = v
            self.prev[f] = v

        if self.flow_mode == "absolute":
            self.last_dev_dt = t

        # 窗口统计（delta 模式用有效值 eff，单位 KB）
        if now - self.window_start >= self.window:
            win_delta = {}
            for f in self._active_fields:
                base, cur = self.window_base.get(f), eff.get(f)
                if base is not None and cur is not None and cur >= base:
                    d = cur - base
                    win_delta[f] = d
                    # 仅差值(delta)模式做「窗口暴涨」阈值判定；
                    # 累计(absolute)模式不做任何窗口/增量阈值判定——只判递增与上限。
                    if self.flow_mode == "delta" and self.window_max_kb and d > self.window_max_kb:
                        self._log("WINDOW_SPIKE", f, payload,
                                  f"{f} 在 {self.window:.0f}s 窗口内增长 {d:,.0f}KB，"
                                  f"超过窗口阈值 {self.window_max_kb:,.0f}KB")
                        found.append(f"{f} 窗口暴涨 +{d:,.0f}KB")
            self.windows.append({
                "start": datetime.fromtimestamp(self.window_start).strftime("%H:%M:%S"),
                "seconds": round(now - self.window_start, 1),
                "reports": self.reports,
                "delta": win_delta,
            })
            print(f"\n  ---- 窗口 {self.window:.0f}s 统计（{len(self.windows)}）----")
            if win_delta:
                for f, d in win_delta.items():
                    unit = "KB" if self.flow_mode == "delta" else ""
                    flag = ("  ⚠ 超阈值" if self.flow_mode == "delta" and self.window_max_kb
                            and d > self.window_max_kb else "")
                    print(f"    {f:<22} +{d:>14,.0f}{unit}{flag}")
            else:
                print("    （窗口内流量字段无有效变化）")
                # 有上报但流量一直为 0：超过 100s 就实时提醒（不用等停止汇总）
                if self.last_nonzero_ts is None and self.first_rx_ts is not None \
                        and now - self.first_rx_ts > OFFLINE_HINT_SECONDS:
                    print(f"    ⚠ 流量值已持续 {now - self.first_rx_ts:.0f}s 为 0，"
                          f"请检查设备是否真正上报数据")
            self.window_start = now
            self.window_base = dict(eff)

        if not self._active_fields or self.window_base.get(self._active_fields[0]) is None:
            self.window_base = {f: eff.get(f) for f in self._active_fields}
        self.prev_time = now
        self.last_effective = eff
        self.last_raw = raw
        self.last_minute_incr = minute_incr if self.flow_mode == "delta" else None
        # ---- 自动重连续接校验：重连前的累计值必须被带过来（delta 模式）----
        if self._pending_carry_check and self.flow_mode == "delta":
            self._pending_carry_check = False
            for f, before in self.carryover_snapshot.items():
                cat = _flow_category(f)
                if (cat == "daily" and daily_reset) or (cat == "monthly" and monthly_reset):
                    continue        # 跨日 / 跨月清零属于正常业务行为
                acc = self._acc_for(f)
                after = acc.get(f)
                if after is None or before <= 0:
                    continue
                if after < before:
                    self._log("CARRY_BREAK", f, payload,
                              f"{f} 重连后累计值 {after:,.0f}KB 低于重连前的 "
                              f"{before:,.0f}KB，累计统计未续接"
                              f"（自动重连不清零，只有手动停止才清零）")
                    found.append(f"{f} 重连后未续接 {before:,.0f}->{after:,.0f}KB")

        # 「有上报但没数据」跟踪：任意有效流量字段 > 0 就刷新非 0 时刻
        if self.first_rx_ts is None:
            self.first_rx_ts = now
        if any(isinstance(x, (int, float)) and x > 0 for x in eff.values()):
            self.last_nonzero_ts = now
        return found

    def _log(self, kind: str, field: str, payload: Dict[str, Any], msg: str) -> None:
        rec = {
            "kind": kind, "field": field, "msg": msg,
            "time": _dev_time(payload),
            "sn": payload.get("sn") or payload.get("imei"),
        }
        self.anomalies.append(rec)
        log.warning("[流量异常][%s] %s", kind, msg)
        print(f"    ⚠ [{kind}] {msg}")

    def summary(self) -> List[str]:
        by_kind = Counter(a["kind"] for a in self.anomalies)
        mode_desc = ("累计上报：日/月递增不减少、日/月≤3000GB"
                     if self.flow_mode == "absolute"
                     else "差值上报：每分钟增量累加、跨日/跨月清零")
        lines = [
            hr("="),
            "  流量监测最终结论",
            hr("="),
            f"  上报总条数      : {self.reports}",
            f"  异常总条数      : {len(self.anomalies)}",
            f"  统计窗口数      : {len(self.windows)}",
            f"  流量统计模式    : {self.flow_mode}（{mode_desc}）",
        ]
        if self.flow_mode == "delta":
            lines += [
                f"  窗口阈值        : {self.window:.0f}s / {self.window_max_kb:,.0f}KB",
                f"  单条增量阈值    : {self.max_delta_kb:,.0f}KB",
            ]
        else:
            lines += [
                "  阈值判定        : 仅「递增/不减少」+ 日/月累计 ≤ 3000GB"
                "（不做窗口/增量暴涨等其它阈值判定）",
            ]
        if self.reconnect_count:
            if self.flow_mode != "delta":
                carry_desc = "（absolute 模式：累计值来自设备上报，不受影响）"
            elif self.reset_on_reconnect:
                carry_desc = "（按 --reset-on-reconnect，每次重连从 0 重新累计）"
            else:
                carry_desc = "（累计值续接：每次在原值上继续累加，只有手动停止才清零）"
            lines.append(f"  工具自动重连    : {self.reconnect_count} 次{carry_desc}")
        lines += [
            "",
            "  异常分类：",
        ]
        if by_kind:
            for k, c in by_kind.most_common():
                lines.append(f"    {k:<16}{c} 条")
        else:
            lines.append("    （无异常）")
        lines += ["", "  各字段峰值（KB）："]
        for f in self._active_fields:
            if f in self.max_seen:
                lines.append(f"    {f:<40}{self.max_seen[f]:>16,.0f} KB")
        if self.anomalies:
            lines += ["", "  异常明细（前 20 条）："]
            for a in self.anomalies[:20]:
                lines.append(f"    [{a['kind']}] {a['time']} sn={a['sn']} {a['msg']}")
        lines += ["", "  判定：" + self._verdict(time.time())]
        return lines

    def _verdict(self, now: float) -> str:
        """最终判定：区分「完全没收到上报」与「有上报但流量一直为 0」。

        这两种情况都不是流量异常，而是设备侧没数据，因此不并入异常条数，
        单独给出「请检查设备是否（真正）上报」的提示。
        """
        if self.reports == 0:
            return ("⚠ 整个监测期间未收到任何上报，请检查设备是否在线"
                    f"（超过 {OFFLINE_HINT_SECONDS:.0f}s 无上报即应关注）")
        if self.last_nonzero_ts is None and self.first_rx_ts is not None \
                and now - self.first_rx_ts > OFFLINE_HINT_SECONDS:
            return ("⚠ 设备持续上报但流量值一直为 0（超过 "
                    f"{now - self.first_rx_ts:.0f}s），请检查设备是否真正上报数据")
        if self.last_nonzero_ts is not None \
                and now - self.last_nonzero_ts > OFFLINE_HINT_SECONDS:
            return ("⚠ 已超过 "
                    f"{now - self.last_nonzero_ts:.0f}s 没有收到非 0 流量数据，"
                    "请检查设备是否真正上报")
        return "❌ 存在流量异常" if self.anomalies else "✅ 未发现流量异常"


# ================================================================ 字段级不变性看护
class FieldWatcher:
    """设备**身份 / 时间**字段的不变性检测（与流量无关）。

    背景（产线实测约定）
    -------------------
    * ``imei`` / ``iccid`` 这类身份字段在正常工作时**不应变化**：
      - 单 IMEI 设备：IMEI 恒定；出现任何一个不同值都异常。
      - 拓昌类设备：上报**两个 IMEI**（主卡 + 副卡），预期最多 2 个；
        出现第 3 个、或某个 IMEI 中途丢失，视为异常。双卡可能单卡离线，
        因此「某条上报没带齐两个 IMEI」不报异常，只报「超过预期数量」。
      - ``iccid`` 只在**切卡（sim_switch）**时才变化，其余时间恒定；
        任何变化都提示（说明里标注「正常仅在切卡时发生」）。
    * ``currentTime`` 设备上报时间（如 20260908181939）应**单调递增**，
      一般每分钟 +1；回退或停滞都异常。此外：
      - **上报间隔**：相邻两条间隔超过 ``time_gap_seconds``（默认 90s，
        正常 60s 一报 + 30s 抖动容差）判定「上报间隔异常」；
      - **时间值离谱**：时间早于 2020 年（如 2000 年）或晚于本机时间 2 天
        以上，判定设备时钟异常。

    检测规则
    --------
    * IMEI_CHANGED     IMEI 数量超过预期 / 单 IMEI 设备出现不同值
    * ICCID_CHANGED    ICCID 变化（正常仅在切卡时发生）
    * TIME_BACKWARD    设备时间比上一条小（必须单调递增）
    * TIME_STALL       设备时间与上一条相同（应每分钟 +1）
    * TIME_GAP         距上一条上报的时间间隔超过阈值（默认 90s）
    * TIME_OFFSET      设备时间与本地接收时间偏差超过阈值（默认 5 分钟）
    * TIME_ABSURD      时间值离谱（如 2000 年 / 未来时间）

    字段名按「包含关键字」模糊匹配，兼容不同固件命名
    （imei / imei2；iccid / iccid2；currentTime / time）。
    """

    def __init__(self, vendor: str = "", multi_imei: bool = False,
                 sim_count: int = 2,
                 time_gap_seconds: float = TIME_GAP_DEFAULT_SECONDS,
                 time_offset_seconds: float = TIME_OFFSET_MAX_SECONDS) -> None:
        self.vendor = vendor or ""
        # 拓昌类设备上报两个 IMEI；其余厂家单 IMEI。可用 --multi-imei 覆盖。
        self.multi_imei = bool(multi_imei) or (self.vendor == "拓昌")
        self.sim_count = sim_count
        # currentTime 上报间隔异常阈值（秒）：正常 60s 一报，默认 90s 容差
        self.time_gap_seconds = float(time_gap_seconds)
        # 设备时间与本地时间的偏差阈值（秒）：前后误差超过 5 分钟判异常
        self.time_offset_seconds = float(time_offset_seconds)
        self.reports = 0
        self.anomalies: List[Dict[str, Any]] = []
        self._imei_baseline: Optional[set] = None
        self._iccid_baseline: Dict[str, Any] = {}
        self._last_time: Optional[int] = None
        self._last_dt: Optional[datetime] = None   # 上一条 currentTime 解析出的时间
        self._skip_next_gap = False                # 见 note_connection_gap()

    def note_connection_gap(self, reason: str = "MQTT 客户端重连") -> None:
        """告诉本观察器：中间有一段报文是**工具侧**没收到的（非设备问题）。

        典型场景：客户端定时重连期间设备仍在正常上报，只是我们漏收了 1~2 条。
        若不处理，恢复后的第一条会因 ``currentTime`` 间隔突增而被误判成
        「上报间隔异常」。这里只豁免**紧接着的一条**的间隔判定，
        时间单调性（回退/不递增）与离谱时间判定仍然照常生效。
        """
        self._skip_next_gap = True
        log.info("已跳过一次「上报间隔」判定，原因：%s", reason)

    @staticmethod
    def _collect(data: Dict[str, Any], token: str) -> Dict[str, Any]:
        """按关键字模糊收集字段值（兼容不同固件命名，过滤空值）。"""
        out = {}
        for k, v in data.items():
            if token in str(k).lower() and v not in (None, ""):
                out[str(k)] = v
        return out

    @staticmethod
    def _time_int(data: Dict[str, Any]) -> Optional[int]:
        for key in ("currentTime", "time", "timestamp"):
            v = data.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return int(v)
            if isinstance(v, str) and v.isdigit():
                return int(v)
        return None

    @staticmethod
    def _parse_clock(t: int) -> Optional[datetime]:
        """把 14 位时间（20260918135826）解析成 datetime；解析不了返回 None。"""
        s = str(t)
        if len(s) != 14 or not s.isdigit():
            return None
        try:
            return datetime.strptime(s, "%Y%m%d%H%M%S")
        except ValueError:
            return None

    def add(self, data: Dict[str, Any]) -> List[str]:
        """处理一条上报，返回本条产生的异常描述列表。"""
        self.reports += 1
        msgs: List[str] = []

        # ---- IMEI ----
        imeis = self._collect(data, "imei")
        if imeis:
            cur = {str(v) for v in imeis.values()}
            if self._imei_baseline is None:
                self._imei_baseline = set(cur)
            elif self.multi_imei:
                # 拓昌类：预期最多 sim_count 个；超过才异常。单卡离线不报。
                all_seen = self._imei_baseline | cur
                if len(all_seen) > self.sim_count:
                    msgs.append(
                        f"IMEI 数量异常：累计出现 {len(all_seen)} 个 "
                        f"{sorted(all_seen)}（{self.vendor or '多 IMEI'} 设备预期最多 "
                        f"{self.sim_count} 个）")
                self._imei_baseline |= cur
            else:
                # 单 IMEI 设备：任何变化都异常
                new = cur - self._imei_baseline
                missing = self._imei_baseline - cur
                if new:
                    msgs.append(f"IMEI 变化（新增 {sorted(new)}）：IMEI 不应变化")
                if missing:
                    msgs.append(f"IMEI 变化（丢失 {sorted(missing)}）：IMEI 不应变化")
                self._imei_baseline |= cur

        # ---- ICCID ----
        iccids = self._collect(data, "iccid")
        for slot, val in iccids.items():
            val = str(val)
            prev = self._iccid_baseline.get(slot)
            if prev is None:
                self._iccid_baseline[slot] = val
            elif prev != val:
                self._iccid_baseline[slot] = val
                msgs.append(
                    f"ICCID 变化（{slot}）：{prev} -> {val}"
                    f"（正常仅在切卡 sim_switch 时发生，其余时间不变）")

        # ---- currentTime 单调 / 间隔 / 合理性 ----
        t = self._time_int(data)
        if t is not None:
            if self._last_time is not None:
                if t < self._last_time:
                    msgs.append(
                        f"时间回退：{self._last_time} -> {t}"
                        f"（设备时间 currentTime 必须单调递增，一般每分钟 +1）")
                elif t == self._last_time:
                    msgs.append(f"时间未递增：{t}（与上一条相同，应每分钟 +1）")
            cur_dt = self._parse_clock(t)
            if cur_dt is not None:
                # 时间值离谱：早于 2020 年（如 2000 年）或晚于本机时间 2 天以上
                if cur_dt < TIME_MIN_VALID or cur_dt > datetime.now() + TIME_FUTURE_TOLERANCE:
                    msgs.append(
                        f"时间值离谱：{t}（设备时钟异常——正常应在 2020 年之后、"
                        f"且不超前本机时间 2 天以上）")
                # 时间偏差：设备上报时间与本地接收时间前后误差超过 5 分钟即异常
                # （对所有厂家通用，说明设备时钟与本地不同步——可能未授时/时钟漂移）
                offset = abs((cur_dt - datetime.now()).total_seconds())
                if offset > self.time_offset_seconds:
                    direction = "超前" if cur_dt > datetime.now() else "滞后"
                    msgs.append(
                        f"时间偏差异常：设备时间 {cur_dt:%Y-%m-%d %H:%M:%S} 与本地接收时间"
                        f"偏差 {offset:.0f}s（{direction}），超过阈值 "
                        f"{self.time_offset_seconds:.0f}s（设备时钟未同步）")
                # 上报间隔：相邻两条 currentTime 间隔超过阈值（正常约 60s 一报）
                if self._last_dt is not None and cur_dt > self._last_dt:
                    gap = (cur_dt - self._last_dt).total_seconds()
                    if self._skip_next_gap:
                        # 工具侧漏收（如客户端重连）导致的间隔变大，不计为设备异常
                        self._skip_next_gap = False
                        log.info("豁免一次间隔判定（%.0fs）：该空档由 MQTT 客户端重连造成", gap)
                    elif gap > self.time_gap_seconds:
                        msgs.append(
                            f"上报间隔异常：距上一条 {gap:.0f}s"
                            f"（正常约 60s 一报，阈值 {self.time_gap_seconds:.0f}s）")
                self._last_dt = cur_dt
            self._last_time = t

        for m in msgs:
            self.anomalies.append({
                "kind": "FIELD", "msg": m,
                "time": _dev_time(data),
                "sn": data.get("sn") or data.get("imei"),
            })
            log.warning("[字段异常] %s", m)
        return msgs

    def summary(self) -> List[str]:
        lines = [
            hr("="),
            "  字段不变性监测结论",
            hr("="),
            f"  上报总条数     : {self.reports}",
            f"  异常总条数     : {len(self.anomalies)}",
            f"  IMEI 基线      : {sorted(self._imei_baseline) if self._imei_baseline else '-'}",
            f"  ICCID 基线     : {self._iccid_baseline or '-'}",
            f"  末次设备时间   : {self._last_time}",
        ]
        if self.anomalies:
            lines += ["", "  异常明细（前 20 条）："]
            for a in self.anomalies[:20]:
                lines.append(f"    [FIELD] {a['time']} sn={a['sn']} {a['msg']}")
        lines += ["", f"  判定：{'❌ 存在字段异常' if self.anomalies else '✅ 未发现字段异常'}"]
        return lines


def _excel_cell(value: Any) -> Any:
    """把上报字段值安全化，确保能写入 Excel 单元格。

    openpyxl 无法写入 list / dict（会抛 ``ValueError: Cannot convert [] to Excel``）。
    设备上报里常见 ``sim_info``、``hotspot_connected_clients``、``hotspot_black_clients``
    等数组字段，以及 ``rtdis_info`` 等子对象字段。这里统一：
    * list / dict / tuple → JSON 字符串（保留完整信息）；
    * 其它标量（str/int/float/bool/None）原样返回。
    """
    if isinstance(value, (list, dict, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return value


def _export_flow_xlsx(rows: List[Dict[str, Any]], anomalies: List[Dict[str, Any]],
                       is_delta: Optional[bool] = None,
                       fields: Optional[List[str]] = None,
                       filename_prefix: Optional[str] = None) -> Optional[Path]:
    """把流量监测明细导出成 Excel，便于比对每条上报、定位异常。

    工作表 1「流量明细」：序号 / 上报设备时间 / 本地接收时间 / SN / IMEI / ICCID
                        + 每个流量字段 + 异常标记；命中异常的整行标黄。
    工作表 2「异常明细」：序号 / 时间 / SN / 异常类型 / 字段 / 描述。

    * fields 为空时，只导出实际出现过的流量字段，避免一列列 null。
    * delta 模式下每个字段拆「原始(KB)」「累计(KB)」两列。
    * filename_prefix 传入时，文件名用「{prefix}_{时间戳}.xlsx」命名，
      便于一眼看出是哪台设备（如 dl_yc910206703002011_20261116_102257.xlsx）；
      不传则退回默认的 flow_monitor_<时间戳>.xlsx。

    依赖 openpyxl（已在 venv 预装）；缺包时降级为不导出并提示，不影响主流程。
    """
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except Exception as exc:  # noqa: BLE001
        print(f"  [Excel] 未安装 openpyxl，跳过导出：{exc}")
        return None

    wb = Workbook()
    ws = wb.active
    ws.title = "流量明细"
    # delta 模式下：同时导出「原始上报值」和「累计计数器」，避免 card1_daily_flow
    # 列语义混淆。_原始(KB) 直接等于设备 MQTT payload 里的值；_累计(KB) 是工具
    # 按「每分钟增量」累加后的计数器。absolute 模式保持原样。
    if is_delta is None:
        is_delta_export = bool(rows) and rows[0].get("minute_incr") is not None
    else:
        is_delta_export = is_delta

    # 确定要导出的字段：始终收集「上报的所有字段」，让 imei / iccid / 上报时间 /
    # card1_daily_flow / card1_monthly_flow 以及 rsrp / version 等所有上报字段都
    # 体现在表格里，而不是只有流量字段。
    # * fields（若传入）作为「必须包含的流量字段」优先合并进列表（即使个别上报
    #   暂未出现，也保留该列，避免列在监测过程中左右跳动）；
    # * 已作为固定列的身份/时间字段不再重复输出整列。
    _FIXED_COLS = {"sn", "imei", "iccid", "currentTime",
                   "dev_sn", "dev_imei1", "dev_imei2", "sys_current_time"}
    seen: List[str] = list(fields or [])
    for r in rows:
        src = r.get("flat") or r.get("raw") or {}
        for k in src.keys():
            if k not in seen and k not in _FIXED_COLS:
                seen.append(k)
    # 流量字段（FLOW_FIELDS）在前、其余上报字段按首次出现顺序跟在后面，
    # 保证 card1_daily_flow / card1_monthly_flow 等核心流量列靠前、其他字段齐全。
    export_fields = [f for f in FLOW_FIELDS if f in seen]
    export_fields += [f for f in seen if f not in FLOW_FIELDS]
    # 拓昌等差值设备的主字段排最前（下载/上传优先），其余字段按原顺序跟在后面。
    _prio = [f for f in ("network_download_dataflow", "network_upload_dataflow")
             if f in export_fields]
    export_fields = _prio + [f for f in export_fields if f not in _prio]

    headers = ["序号", "上报设备时间", "本地接收时间", "SN", "IMEI", "ICCID"]
    if is_delta_export:
        # 「流量总和累计(KB)」：所有活跃流量字段（日/月/总三类）累计值之和，
        # 给增量上报的所有厂家设备一个「总流量」汇总列，便于快速看趋势。
        headers.append("流量总和累计(KB)")
        # 「card1_daily_flow 累计(KB)」：达诺云卡核心字段的累加计数器值，
        # 与终端打印的累计值一一对应，便于直接比对。
        # 仅当该字段确实活跃时输出（拓昌等无 card1 字段的设备不占空列）。
        show_card1 = "card1_daily_flow" in export_fields
        if show_card1:
            headers.append("card1_daily_flow累计(KB)")
        # 每个「流量字段」拆「原始(KB)」「累计(KB)」两列（逐条累加）；
        # 非流量字段（身份/信号/版本等）只导原始值一列。
        for f in export_fields:
            if f in FLOW_FIELDS:
                headers.append(f"{f}_原始(KB)")
                headers.append(f"{f}_累计(KB)")
            else:
                headers.append(f)
    else:
        headers += [*export_fields]
    headers.append("异常标记")
    ws.append(headers)

    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="305496")
    warn_fill = PatternFill("solid", fgColor="FFF2CC")
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for i, r in enumerate(rows, 1):
        row_vals = [i, r["dev_time"], r["local_time"], r["sn"], r["imei"], r["iccid"]]
        src = r.get("flat") or {}
        if is_delta_export:
            # 「流量总和累计(KB)」：本行 flows（累计值）中所有数值之和
            flows_map = r.get("flows") or {}
            total_sum = sum(x for x in flows_map.values()
                            if isinstance(x, (int, float)))
            row_vals.append(_excel_cell(total_sum if flows_map else None))
            if show_card1:
                row_vals.append(r["flows"].get("card1_daily_flow"))
            for f in export_fields:
                if f in FLOW_FIELDS:
                    row_vals.append(_excel_cell(r["raw"].get(f)))   # 原始值（本分钟增量）
                    row_vals.append(_excel_cell(r["flows"].get(f))) # 累计值（逐条累加）
                else:
                    row_vals.append(_excel_cell(src.get(f)))        # 非流量字段：原始值
        else:
            for f in export_fields:
                if f in FLOW_FIELDS:
                    row_vals.append(_excel_cell(r["flows"].get(f)))
                else:
                    row_vals.append(_excel_cell(src.get(f)))
        mark = "; ".join(r["anomalies"]) if r["anomalies"] else ""
        row_vals.append(mark)
        ws.append(row_vals)
        if mark:
            for c in range(1, len(headers) + 1):
                ws.cell(row=i + 1, column=c).fill = warn_fill

    # 列宽自适应（中文按 ~2 字符宽估算）
    for c in range(1, len(headers) + 1):
        col = get_column_letter(c)
        max_len = len(str(headers[c - 1]))
        for r in range(2, len(rows) + 2):
            v = ws.cell(row=r, column=c).value
            if v is not None:
                max_len = max(max_len, len(str(v)))
        ws.column_dimensions[col].width = min(max(max_len + 2, 8), 28)
    ws.freeze_panes = "A2"

    # 第二表：异常明细
    ws2 = wb.create_sheet("异常明细")
    a_headers = ["序号", "时间", "SN", "异常类型", "字段", "描述"]
    ws2.append(a_headers)
    for c in range(1, len(a_headers) + 1):
        cell = ws2.cell(row=1, column=c)
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for j, a in enumerate(anomalies, 1):
        ws2.append([j, a.get("time", ""), a.get("sn", ""),
                    a.get("kind", ""), a.get("field", ""), a.get("msg", "")])
    for c in range(1, len(a_headers) + 1):
        col = get_column_letter(c)
        max_len = len(str(a_headers[c - 1]))
        for r in range(2, len(anomalies) + 2):
            v = ws2.cell(row=r, column=c).value
            if v is not None:
                max_len = max(max_len, len(str(v)))
        ws2.column_dimensions[col].width = min(max(max_len + 2, 8), 40)
    ws2.freeze_panes = "A2"

    # 文件名：优先用「厂家型号(族名)+SN/IMEI」前缀，如 dl_yc910206703002011_20261116_102257.xlsx；
    # 无前缀时退回默认 flow_monitor_<时间戳>.xlsx。前缀里的非法文件名字符会被替换掉。
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if filename_prefix:
        safe_prefix = re.sub(r"[\\/:*?\"<>|\s]+", "", str(filename_prefix))
        path = REPORTS / f"{safe_prefix}_{ts}.xlsx"
    else:
        path = REPORTS / f"flow_monitor_{ts}.xlsx"
    wb.save(path)
    return path


class FlowModeDetector:
    """通过观察上报**值序列**自动判定流量上报模式（对所有厂家通用，不按厂商名）。

    判定规则（按顺序命中即返回）：
      R1 任一活跃字段出现**下降**（后值 < 前值）        -> delta
         累计上报的日/月流量在当天/当月内「递增，不能减少」；
      R2 任一字段出现**非零后归零**                     -> delta
         累计日流量当天不会归零；差值的「本分钟增量」经常为 0；
      R3 观察满 PROBE_LIMIT 条：全部字段**单调不减**且至少一个 >0 -> absolute
      R4 观察满 PROBE_LIMIT 条仍无特征（如流量全 0）    -> delta 兜底
         （全 0 时两种模式的判定行为等价，不产生误报）
    """

    PROBE_LIMIT = 4   # 观察条数：R1/R2 两条即可判定；R3/R4 观察满 4 条

    def __init__(self) -> None:
        self.samples: List[Dict[str, float]] = []   # 每条上报的有效流量值(KB)
        self.reason = ""                            # 判定依据（打印用）

    def feed(self, flat: Dict[str, Any]) -> Optional[str]:
        """喂一条拍平后的上报。

        返回 None = 还需继续观察；否则返回判定的模式（"absolute" / "delta"）。
        """
        vals: Dict[str, float] = {}
        for f in FLOW_FIELDS:
            v = _num_flow(flat.get(f))
            if v is not None:
                vals[f] = v
        if not vals:
            return None                      # 本条没有有效流量字段，不计入
        self.samples.append(vals)
        per = self._per_field()
        # R1 下降 / 归零 -> delta（归零是下降的特例，给更精准的说明文案）
        for f, series in per.items():
            for prev, cur in zip(series, series[1:]):
                if cur < prev:
                    if cur == 0:
                        self.reason = (f"字段 {f} 出现非零后归零（{prev:g} → 0 KB）——"
                                       f"累计日流量当天不会归零，判定为差值上报")
                    else:
                        self.reason = (f"字段 {f} 出现下降（{prev:g} → {cur:g} KB）——"
                                       f"累计上报当天/当月内不能减少，判定为差值上报")
                    return "delta"
        # 观察未满：继续
        if len(self.samples) < self.PROBE_LIMIT:
            return None
        # R3/R4：到这一步必然「无下降、无归零」，即全部单调不减
        if any(v > 0 for s in per.values() for v in s):
            self.reason = (f"连续 {len(self.samples)} 条全部字段单调不减且持续大于 0 ——"
                           f"符合「当日/当月累计」特征，判定为累计上报"
                           f"（如判定有误，可用 --flow-mode 强制指定）")
            return "absolute"
        self.reason = (f"观察 {len(self.samples)} 条流量全为 0，无判定特征，"
                       f"默认按差值上报处理（全 0 时两种模式判定行为等价）")
        return "delta"

    def _per_field(self) -> Dict[str, List[float]]:
        """按字段聚合值序列（不同上报出现的字段集合可能不同）。"""
        out: Dict[str, List[float]] = {}
        for s in self.samples:
            for f, v in s.items():
                out.setdefault(f, []).append(v)
        return out


def _detect_flow_mode(args) -> str:
    """判定设备的流量上报方式：累计(absolute) 还是 差值(delta)。

    该判定对**所有厂家**通用，不再按厂商名硬编码（如「启瑞=累计」）。
    判定优先级：
    1. 命令行 --flow-mode 显式指定（delta / absolute）-> 直接用；
    2. 设备清单 devices.yaml 中该设备的 flow_mode 字段
       （累计上报=absolute / 差值上报=delta）；
    3. 以上都没有 -> 返回 "auto"：由监测循环用 FlowModeDetector 观察前几条
       上报的值序列自动判定，判定完成后按对应逻辑处理。

    累计上报(absolute)：设备上报的 card*_daily_flow / card*_monthly_flow 即为
      当日/当月累计流量，工具只做「递增/不减少/不超上限」判定，
      跨日 0:00 / 跨月 1 号清零由设备自身完成。
    差值上报(delta)：设备上报的是「本分钟增量(KB)」，工具累加，
      跨日 0:00 / 跨月 1 号清零。
    """
    fm = getattr(args, "flow_mode", "auto") or "auto"
    if fm in ("delta", "absolute"):
        return fm
    sn = getattr(args, "sn", "") or ""
    if sn:
        try:
            from core.config_loader import load_devices
            # 用户显式传入 --sn，故即便设备在 devices.yaml 中标为 enabled:false
            # 也要能查到它的 flow_mode；用 only_enabled=False 全量查找。
            for d in load_devices(only_enabled=False):
                if (d.sn and d.sn == sn) or (d.imei and d.imei == sn):
                    fm_dev = getattr(d, "flow_mode", None)
                    if fm_dev in ("delta", "absolute"):
                        return fm_dev
        except Exception:  # noqa: BLE001
            pass
    # 无显式配置 -> 自动判定（观察上报值序列，见 FlowModeDetector）
    return "auto"


def cmd_monitor(args) -> int:
    env = load_env(args.env)
    topics, protocol = resolve(args.group, args.sn)
    flow_mode = _detect_flow_mode(args)
    auto_detect = flow_mode == "auto"          # 无配置 -> 观察上报值序列自动判定
    detector: Optional[FlowModeDetector] = FlowModeDetector() if auto_detect else None
    probe_flats: List[Dict[str, Any]] = []     # 判定窗口内的上报（判定后回放给 FlowMonitor）
    probe_row_idx: List[int] = []              # 判定窗口内各条对应 rows 的下标（判定后刷新累计列）
    mode_note = ""                             # 自动判定结论（写入汇总）
    active_fields: Optional[List[str]] = None
    if getattr(args, "flow_fields", None):
        active_fields = [f.strip() for f in args.flow_fields.split(",") if f.strip()]
    title("5. 流量字段长时间监测")
    is_delta = flow_mode == "delta"
    unit = "KB" if is_delta else "字节"
    field_desc = (f"用户指定 {len(active_fields)} 个：" + ", ".join(active_fields)
                  if active_fields
                  else f"动态发现（默认候选 {len(FLOW_FIELDS)} 个：{', '.join(FLOW_FIELDS)}）")
    rec_interval = resolve_reconnect_interval(args, env)
    kv([
        ("环境", f"{env.name} {env.host}:{env.port}"),
        ("设备", f"{topics.identity_type}={topics.identity}"),
        ("上报 Topic", f"{topics.report}  (QOS{topics.qos_report})"),
        ("连接模式", "长连接（一直保持，Ctrl+C 才断开）"),
        ("自动重连", f"每 {rec_interval / 60:.0f} 分钟重建连接（掉线也会自动拉起）"
         if rec_interval > 0 else "仅掉线自愈（未设定时重连）"),
        ("提示", "monitor 不自动断开：--duration 被忽略，连接持续到你手动停止"),
        ("流量统计模式",
         "自动判定（观察上报值序列：出现下降/归零→差值；连续单调递增→累计；"
         "也可用 --flow-mode 直接指定）" if auto_detect
         else "delta（差值上报：每分钟增量累加，跨日/跨月清零）" if is_delta
         else "absolute（累计上报：当日/当月累计，应递增不减少，日/月≤3000GB，跨日/跨月清零）"),
        ("累计流量上限", f"日 {getattr(args, 'daily_max_gb', ABS_DAILY_MAX_GB):,.0f}GB / "
                        f"月 {getattr(args, 'monthly_max_gb', ABS_MONTHLY_MAX_GB):,.0f}GB"
         if not is_delta else "（差值模式不适用）"),
        ("时间间隔阈值", f"{getattr(args, 'time_gap', TIME_GAP_DEFAULT_SECONDS):,.0f}s"
                        f"（正常约 60s 一报）"),
        ("统计窗口", f"{args.window}s"),
        ("单条增量阈值",
         f"{args.max_delta/(1024*1024):,.0f}MB" if is_delta else "（累计模式不做此判定）"),
        ("窗口增量阈值",
         f"{args.window_max/(1024*1024):,.0f}MB" if is_delta else "（累计模式不做此判定）"),
        ("监测字段", field_desc),
    ])
    print(hr())

    monitor = FlowMonitor(args.window, args.max_delta, args.window_max,
                          flow_mode=flow_mode if flow_mode != "auto" else "delta",
                          fields=active_fields,
                          daily_max_kb=getattr(args, "daily_max_gb", ABS_DAILY_MAX_GB) * 1024 * 1024,
                          monthly_max_kb=getattr(args, "monthly_max_gb", ABS_MONTHLY_MAX_GB) * 1024 * 1024,
                          reset_on_reconnect=getattr(args, "reset_on_reconnect", False))
    # 字段级不变性看护：IMEI 不变 / ICCID 仅切卡变化 / currentTime 单调递增
    field_watch = FieldWatcher(vendor=getattr(args, "vendor", "") or "",
                               multi_imei=getattr(args, "multi_imei", False),
                               time_gap_seconds=getattr(args, "time_gap",
                                                        TIME_GAP_DEFAULT_SECONDS))
    def _after_reconnect(reason: str) -> None:
        """自动重连成功后的双向补偿：时间判定豁免 + 流量累计续接。"""
        field_watch.note_connection_gap(reason)
        monitor.note_reconnect(reason)

    client = make_client(env, "mon", reconnect_interval=rec_interval,
                         after_reconnect=_after_reconnect)
    client.connect(timeout=env.connect_timeout)
    client.subscribe(topics.report, qos=topics.qos_report)

    # 长连接模式：monitor 不自动断开，连接一直保持到用户手动停止（Ctrl+C）。
    # 因此忽略 --duration：即使传了值也不到点退出，避免「自己断开连接」。
    if args.duration and args.duration > 0:
        print(f"  ⚠ 已忽略 --duration={args.duration:.0f}s：流量监测为长连接模式，"
              f"连接持续到你按 Ctrl+C 手动停止。")
    deadline = None
    started = time.time()
    interrupted = False
    last_rx: Optional[float] = None          # 最近一次收到上报的时刻（None=还没收到过）
    next_offline_warn = started + OFFLINE_HINT_SECONDS  # 下次提示「可能离线」的时刻
    print(f"\n  长连接监测中（一直保持连接，Ctrl+C 才断开）。随时按 Ctrl+C 停止并输出结果。\n{hr()}")

    raw_lines = []
    rows: List[Dict[str, Any]] = []   # 每条上报一行，供导出 Excel
    try:
        while deadline is None or time.time() < deadline:
            msg = client.wait_for_message(topic=topics.report, timeout=POLL_TIMEOUT,
                                          predicate=lambda x: isinstance(x.json_obj, dict))
            if msg is None:
                now = time.time()
                if monitor.reports == 0:
                    print(f"    ... 运行 {now-started:.0f}s，暂未收到上报")
                # 超过 OFFLINE_HINT_SECONDS 没有任何上报 → 提示设备可能离线
                # （每满 100s 提醒一次，收到上报后自动重新计时）
                if now >= next_offline_warn:
                    idle = now - (last_rx if last_rx is not None else started)
                    print(f"    ⚠ 已 {idle:.0f}s 没有收到设备上报（超过 {OFFLINE_HINT_SECONDS:.0f}s），请检查设备是否在线")
                    next_offline_warn = now + OFFLINE_HINT_SECONDS
                continue
            last_rx = time.time()
            next_offline_warn = last_rx + OFFLINE_HINT_SECONDS
            data = msg.json_obj
            # 拓昌等设备字段嵌套在 network_info / device_info / sim_info 子对象里，
            # 拍平后监控与导出才能发现身份、时间、流量字段（payload 打印保持原样）。
            flat = _flatten_report(data)
            # 字段级不变性看护：IMEI / ICCID / currentTime（与流量模式无关，全程开启）
            field_anoms = field_watch.add(flat)

            # ---- 自动判定流量上报模式：判定完成前只观察，不产流量异常 ----
            if detector is not None:
                verdict = detector.feed(flat)
                if verdict is None:
                    # 仍在判定窗口：展示上报但暂不做流量判定
                    print_mqttx(msg.topic, msg.qos, data)
                    print(f"    ⏳ 正在自动判定流量上报模式"
                          f"（{len(detector.samples)}/{FlowModeDetector.PROBE_LIMIT}），"
                          f"观察字段值序列：出现下降/归零→差值，连续单调递增→累计 ...")
                    if field_anoms:
                        print("    —— 本条异常：")
                        for m in field_anoms:
                            print(f"    ⚠ {m}")
                    probe_flats.append(flat)
                    raw_lines.append(json.dumps(data, ensure_ascii=False))
                    rows.append({
                        "dev_time": _dev_time(flat),
                        "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "sn": flat.get("sn") or "",
                        "imei": flat.get("imei") or "",
                        "iccid": flat.get("iccid") or "",
                        "flows": {},
                        "raw": {f: flat.get(f) for f in FLOW_FIELDS
                                if flat.get(f) is not None},
                        "flat": dict(flat),
                        "minute_incr": None,
                        "anomalies": field_anoms,
                    })
                    probe_row_idx.append(len(rows) - 1)
                    continue
                # 判定完成：按判定结果重建 FlowMonitor 并回放窗口内的上报
                flow_mode = verdict
                is_delta = verdict == "delta"
                mode_note = ("差值上报(delta)：每分钟增量累加，工具按增量阈值/单次上限判定"
                             if is_delta else
                             "累计上报(absolute)：当日/当月累计，递增不减少、日/月≤3000GB")
                print(f"\n{hr('-')}")
                print(f"  ✅ 自动判定完成：该设备为【{'差值上报(delta)' if is_delta else '累计上报(absolute)'}】")
                print(f"     依据：{detector.reason}")
                print(f"     后续按{'差值' if is_delta else '累计'}逻辑处理：{mode_note}")
                print(hr("-") + "\n")
                detector = None
                if monitor.flow_mode != verdict:
                    monitor = FlowMonitor(args.window, args.max_delta, args.window_max,
                                          flow_mode=verdict, fields=active_fields,
                                          daily_max_kb=getattr(args, "daily_max_gb", ABS_DAILY_MAX_GB) * 1024 * 1024,
                                          monthly_max_kb=getattr(args, "monthly_max_gb", ABS_MONTHLY_MAX_GB) * 1024 * 1024,
                                          reset_on_reconnect=getattr(args, "reset_on_reconnect", False))
                for pf in probe_flats:          # 回放判定窗口内的上报
                    monitor.add(pf)
                if is_delta:                    # 刷新窗口内各行的累计列
                    for idx in probe_row_idx:
                        rows[idx]["flows"] = {f: monitor.last_effective.get(f)
                                              for f in monitor._active_fields}
                probe_flats, probe_row_idx = [], []
                # 当前这条继续走下方正常处理流程

            anoms = monitor.add(flat)
            all_anoms = anoms + field_anoms
            # 只显示/导出实际活跃（非 null）的流量字段，避免终端和 Excel 充斥 null。
            seen = monitor._active_fields
            raw_flows = {f: flat.get(f) for f in seen}
            tag = "（计数器累加 KB）" if is_delta else ""
            # MQTTX 风格：topic/Qos 头 + 缩进 JSON（含语法着色）
            print_mqttx(msg.topic, msg.qos, data)
            meta = f"[#{monitor.reports}] {_dev_time(flat)} sn={flat.get('sn') or flat.get('imei')}{tag}"
            if is_delta:
                eff_show = "  ".join(
                    f"{f}={monitor.last_effective.get(f)}" for f in seen)
                print(f"    —— {meta}  累计(KB): {eff_show}")
            if all_anoms:
                print("    —— 本条异常：")
                for m in all_anoms:
                    print(f"    ⚠ {m}")
            raw_lines.append(json.dumps(data, ensure_ascii=False))
            rows.append({
                "dev_time": _dev_time(flat),
                "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "sn": flat.get("sn") or "",
                "imei": flat.get("imei") or "",
                "iccid": flat.get("iccid") or "",
                "flows": {f: monitor.last_effective.get(f) for f in seen} if is_delta else raw_flows,
                "raw": raw_flows,
                "flat": dict(flat),
                "minute_incr": monitor.last_minute_incr,
                "anomalies": all_anoms,
            })
    except KeyboardInterrupt:
        interrupted = True
        print(f"\n\n[收到 Ctrl+C] 停止监测，正在汇总结果 ...")
        sys.stdout.flush()
    finally:
        # 中断路径 wait=False：不 join 后台线程，确保异常汇总块打印完整
        client.disconnect(wait=not interrupted)

    if detector is not None:
        mode_note = "自动判定未完成（上报条数不足 4 条有效样本），判定窗口内未做流量异常判定"
    if mode_note:
        print(f"  ℹ {mode_note}")
    lines = monitor.summary() + [""] + field_watch.summary()
    if mode_note:
        lines.insert(1, f"  流量模式判定: {mode_note}")
    print("\n" + "\n".join(lines))
    save("monitor", lines + ["", "---- 原始上报 ----", *raw_lines[-50:]])

    # 导出 Excel：所有流量明细 + 异常明细，供比对分析。
    # 落盘阶段屏蔽 Ctrl+C：避免用户在保存 Excel 时再次按键把文件写坏。
    with _suppress_interrupt():
        xlsx = _export_flow_xlsx(rows, monitor.anomalies, is_delta=is_delta,
                                  fields=monitor._active_fields,
                                  filename_prefix=f"{topics.group}{topics.identity}")
    if xlsx:
        print(f"  [Excel] 流量明细已导出：{xlsx}")
    return 1 if (monitor.anomalies or field_watch.anomalies) else 0


# ================================================================ 交互菜单
def _topic_group_menu(default: str = "") -> str:
    """生成带编号的「Topic 族 → 厂家」清单（交互输入前打印）。

    效果::

      ------------------------------------------------------------
       可用 Topic 族（输入编号或族名，回车=dl_yc）：
        1) dl_yc   云卡·中兴微、达诺·中兴微、启瑞·中兴微  标识=SN　←默认
           上报: dl/yc/device/out/{id}
        4) hs     黑石·ASR、几米·ASR  标识=IMEI
           上报: /hs/device/out/{id}
        ...
    """
    by_group = vendors_by_group()
    lines = ["  " + hr("-"),
             f"  可用 Topic 族（输入编号或族名，回车={default or '留空'}）："]
    for i, (key, prof) in enumerate(TOPIC_PROFILES.items(), 1):
        mark = "　←默认" if key == default else ""
        vendors = ("达诺专用云卡topic" if key == "dl_sn"
                   else "、".join(sorted(by_group.get(key, []))) or "-")
        lines.append(f"    {i}) {key:<6} {vendors}  标识={prof.identity_type}{mark}")
        lines.append(f"       上报: {prof.report}")
    lines.append("  " + hr("-"))
    return "\n".join(lines)


def _ask_group(default: str = "dl_yc", allow_blank: bool = False,
               multi: bool = False, hint: str = "") -> Optional[str]:
    """打印 Topic 族清单并询问；输入**编号（1-6）或族名**均可，非法输入重问。

    * ``allow_blank=True``：回车返回 ``None``（env 调试用，可不确定族）。
    * ``multi=True``：允许逗号分隔多选（scan 扫多个族用）。
    """
    keys = list(TOPIC_PROFILES)
    while True:
        suffix = hint or f"Topic 族（编号/族名，回车={default}）"
        raw = input(_topic_group_menu(default) + f"\n  {suffix}: ").strip()
        if not raw:
            return None if allow_blank else default
        parts = [chunk.strip() for chunk in raw.replace("，", ",").split(",") if chunk.strip()]
        resolved: List[str] = []
        for p in parts:
            if p.isdigit() and 1 <= int(p) <= len(keys):
                resolved.append(keys[int(p) - 1])
            elif p in TOPIC_PROFILES:
                resolved.append(p)
            else:
                print(f"  ! 无效输入 {p!r}：请输入 1-{len(keys)} 的编号或族名 {'/'.join(keys)}")
                resolved = []
                break
        if resolved:
            return ",".join(dict.fromkeys(resolved)) if multi else resolved[0]


def interactive() -> int:
    print(hr("="))
    print("  MQTT 设备调试工具")
    print(hr("="))

    # 当前环境（所有子命令共用；e 键随时切换），默认取 env.yaml 的 default_env
    try:
        cur = {"env": load_env().name}
    except Exception:
        cur = {"env": "test"}

    class A:  # 极简参数容器
        env = "test"

    def show_menu() -> None:
        danger = ""
        try:
            envs = {e["name"]: e for e in list_envs()}
            if envs.get(cur["env"], {}).get("dangerous"):
                danger = "  ⚠ 生产环境"
        except Exception:
            pass
        print(f"  1) 环境连通性调试（DNS/TCP/CONNECT/环回收发/SUBACK）")
        print(f"  2) 扫描某个族下有哪些设备在线（不限时，Ctrl+C 出结果）")
        print(f"  3) 观察设备上报（不限时，Ctrl+C 出结果）")
        print(f"  4) 下发指令并验证是否生效")
        print(f"  5) 长时间监测流量字段异常（不限时，Ctrl+C 出结果）")
        print(f"  e) 选择环境（当前: {cur['env']}{danger}）")
        print(f"  q) 退出")

    def choose_env() -> None:
        """列出 env.yaml 中全部环境，按编号/名字选择当前环境。"""
        try:
            envs = list_envs()
        except Exception as exc:  # noqa: BLE001
            print(f"  ! 读取环境配置失败：{exc}")
            return
        if not envs:
            print("  ! env.yaml 中未定义任何环境")
            return
        print(hr("-"))
        print("  可用环境：")
        for i, e in enumerate(envs, 1):
            mark = "　←默认" if e["default"] else ""
            warn = "　⚠ 生产环境，指令下发需谨慎" if e["dangerous"] else ""
            print(f"    {i}) {e['name']:<6} {e['host']}:{e['port']}{mark}{warn}")
        print(hr("-"))
        while True:
            raw = input(f"  选择环境（编号或名字，回车保持 {cur['env']}）: ").strip()
            if not raw:
                return
            pick = None
            if raw.isdigit() and 1 <= int(raw) <= len(envs):
                pick = envs[int(raw) - 1]["name"]
            else:
                for e in envs:
                    if raw.lower() == e["name"].lower():
                        pick = e["name"]
                        break
            if pick is None:
                names = "/".join(e["name"] for e in envs)
                print(f"  ! 无效输入 {raw!r}：请输入 1-{len(envs)} 的编号或环境名 {names}")
                continue
            cur["env"] = pick
            print(f"  ✔ 当前环境已切换为：{pick}")
            if envs[[e["name"] for e in envs].index(pick)].get("dangerous"):
                print("  ⚠ 这是生产环境：下发指令（reboot/reset 等）会影响真实设备，请谨慎操作！")
            return

    def ask_float(prompt: str, default: float, lo: float = 0.0, hi: float = 0.0) -> float:
        """询问浮点数：回车=默认值；非数字或超出 [lo, hi] 时提示并重问（hi=0 不设上限）。"""
        while True:
            raw = input(prompt).strip()
            if not raw:
                return default
            try:
                v = float(raw)
            except ValueError:
                print(f"  ! {raw!r} 不是数字，请输入数字或直接回车用默认 {default}")
                continue
            if v < lo or (hi and v > hi):
                rng = f"{lo:g} ~ {hi:g}" if hi else f">= {lo:g}"
                print(f"  ! {raw} 超出合理范围（{rng}），请重新输入或直接回车用默认 {default}")
                continue
            return v

    def ask_int(prompt: str, default: int, lo: int = 0, hi: int = 0) -> int:
        """询问整数：回车=默认值；非整数或超出 [lo, hi] 时提示并重问（hi=0 不设上限）。"""
        while True:
            raw = input(prompt).strip()
            if not raw:
                return default
            try:
                v = int(raw)
            except ValueError:
                print(f"  ! {raw!r} 不是整数，请输入整数或直接回车用默认 {default}")
                continue
            if v < lo or (hi and v > hi):
                rng = f"{lo} ~ {hi}" if hi else f">= {lo}"
                print(f"  ! {raw} 超出合理范围（{rng}），请重新输入或直接回车用默认 {default}")
                continue
            return v

    def ask_duration(prompt: str) -> float:
        """询问时长：回车 = 0 = 不限时；非数字或超过 7 天时提示并重问。"""
        while True:
            raw = input(prompt).strip()
            if not raw:
                return 0.0
            try:
                v = float(raw)
            except ValueError:
                print(f"  ! {raw!r} 不是数字，请输入秒数或直接回车不限时")
                continue
            if v < 0 or v > 604800:
                print(f"  ! {raw} 超出合理范围（0 ~ 604800 秒，即 7 天），请重新输入或直接回车不限时")
                continue
            return v

    def ask_sn(prompt: str, allow_blank: bool = False):
        """询问 SN/IMEI：少于 6 位视为可疑输入（如串位输成了数字参数），提示并重问。"""
        while True:
            raw = input(prompt).strip()
            if not raw:
                if allow_blank:
                    return None
                print("  ! SN/IMEI 不能为空")
                continue
            if len(raw) < 6:
                print(f"  ! {raw!r} 只有 {len(raw)} 位——SN/IMEI 一般是 15 位左右的数字，"
                      f"疑似输错，请重新输入")
                continue
            return raw

    def _run_safely(fn, *args) -> None:
        """菜单动作安全网：任何异常都打印并回到菜单，不让整个工具崩掉。"""
        try:
            fn(*args)
        except CommandError as exc:
            print(f"  ! {exc}")
        except MqttConnectionError as exc:
            # 连接失败高频且多为网络/服务器问题，给可操作的排查建议而非堆栈。
            print(f"  ! 连接 MQTT 服务器失败：{exc}")
            print("    已自动重试仍失败。排查：1) 本机网络/VPN；"
                  "2) telnet <host> <port> 测端口；3) 运维确认 broker 在线；"
                  "4) 稍后重试（瞬时波动）")
        except Exception as exc:  # noqa: BLE001
            log.exception("菜单动作 %s 执行出错", getattr(fn, "__name__", fn))
            print(f"  ! 执行出错：{exc.__class__.__name__}: {exc}")
            print("    （完整堆栈已写入 logs/ 下最新日志，反复出现请把日志发给开发）")

    while True:
        show_menu()
        choice = input("\n请选择 [1-5/e/q]: ").strip().lower()
        if choice in ("q", "quit", "exit"):
            return 0
        if choice == "e":
            choose_env()
            continue
        if choice == "1":
            a = A()
            a.env = cur["env"]
            a.group = _ask_group(default="dl_yc", allow_blank=True,
                                 hint="Topic 族（编号/族名，可留空）")
            a.sn = ask_sn("SN/IMEI（可留空）: ", allow_blank=True)
            _run_safely(cmd_env, a)
        elif choice == "2":
            a = A()
            a.env = cur["env"]
            a.group = _ask_group(default="dl_yc", multi=True,
                                 hint="Topic 族（可多选，逗号分隔，回车=dl_yc）")
            a.duration = ask_duration("扫描秒数（回车 = 不限时，Ctrl+C 停止）: ")
            a.qos = ask_int("订阅 QOS（默认 1）: ", 1, lo=0, hi=2)
            a.top = ask_int("展示条数（默认 30）: ", 30, lo=1, hi=1000)
            _run_safely(cmd_scan, a)
        elif choice == "3":
            a = A()
            a.env = cur["env"]
            a.group = _ask_group(default="dl_sn",
                                 hint="Topic 族（编号/族名，回车=dl_sn）")
            a.sn = ask_sn("SN/IMEI: ")
            # 流量上报模式：回车=自动判定（观察前几条上报的值序列）
            fm_choice = input("流量模式（1=累计上报 absolute，2=差值上报 delta，回车=自动判定）: ").strip()
            a.flow_mode = {"1": "absolute", "2": "delta"}.get(fm_choice, "auto")
            a.duration = ask_duration("观察秒数（回车 = 不限时，Ctrl+C 停止）: ")
            a.with_result = input("同时订阅回执 Topic? [y/N]: ").strip().lower() == "y"
            a.raw = input("打印完整原始 payload? [y/N]: ").strip().lower() == "y"
            a.dup_window = ask_float("重复消息判定窗口秒（默认 5）: ", 5, lo=1, hi=3600)
            _run_safely(cmd_watch, a)
        elif choice == "4":
            a = A()
            a.env = cur["env"]
            a.group = _ask_group(default="dl_yc")
            a.sn = ask_sn("SN/IMEI: ")
            # 前置条件：先确认指令集（中兴微 / 展锐·ASR），回车按 Topic 族自动判断
            proto_choice = input("指令集（1=中兴微 zte，2=展锐/ASR unisoc，回车=自动）: ").strip()
            a.protocol = {"1": "zte", "2": "unisoc"}.get(proto_choice)
            # 带序号的指令菜单：序号即推荐执行顺序（恢复出厂倒数第二、关机最后）
            menu_keys = command_menu_keys()
            print("  可用指令（输入序号选择；两种协议通用同一批指令）：")
            for i, k in enumerate(menu_keys, 1):
                warn = "  ⚠高危" if CATALOG[k].dangerous else ""
                print(f"   {i:>2}  {k:<20}{CATALOG[k].label}{warn}")
            hidden = [k for k, s in CATALOG.items() if s.menu_hidden]
            if hidden:
                print(f"    （按约定不测试，菜单不列出：{', '.join(hidden)}）")
            print("    0  自动执行以上全部指令（按序号顺序跑完，恢复出厂倒数第二、关机最后）")
            # 输错就地重问，不再让整个程序崩掉（2026-10-06 现场报错）
            selected: List[str] = []
            while not selected:
                raw = input(f"指令序号（1-{len(menu_keys)}，0=全部，可多选如 1,3；回车返回菜单）: ")
                picked, err = resolve_command_choice(raw, menu_keys)
                if picked is None:
                    break
                if err:
                    print(f"  ! {err}，请重新输入")
                    continue
                selected = picked
            if not selected:
                print("  已取消，返回菜单")
                continue
            multi = len(selected) > 1
            if multi:
                print(f"  已选 {len(selected)} 条（按此顺序执行）：{' → '.join(selected)}")
                print("  （多选/全部模式：所有指令使用内置默认参数）")
            else:
                a.cmd = selected[0]
                if CATALOG[a.cmd].validate is not None:
                    # 带参数校验的指令（如 WiFi 名称/密码）：给格式提示，输错就地重问
                    print("  参数要求：账号:密码（如 1111:12345678），密码 8~63 位，"
                          "账号最长 32 位且不含中文；直接回车用内置默认")
                    while True:
                        raw = input("参数（空格分隔，可留空）: ").strip()
                        if not raw:
                            a.args = []
                            break
                        proto_guess = a.protocol or GROUP_PROTOCOL.get(a.group, "zte")
                        try:
                            validate_command_args(proto_guess, a.cmd, tuple(raw.split()))
                            a.args = raw.split()
                            break
                        except CommandError as exc:
                            print(f"  ! {exc}，请重新输入")
                else:
                    raw = input("参数（空格分隔，可留空）: ").strip()
                    a.args = raw.split() if raw else []
            a.dry_run = input("只生成不下发(dry-run)? [y/N]: ").strip().lower() == "y"
            a.yes = input("高危指令确认执行? [y/N]: ").strip().lower() == "y"
            a.verify = input("验证是否生效? [Y/n]: ").strip().lower() != "n"
            if multi:
                a.verify_field = None   # 多指令场景用内置映射，不逐条手填
                a.expect = None
            else:
                a.verify_field = input("验证字段（留空用内置映射）: ").strip() or None
                a.expect = input("期望值（留空用内置映射）: ").strip() or None
            a.ack_timeout = ask_float("回执超时秒（默认 30）: ", 30, lo=1, hi=3600)
            a.report_timeout = ask_float("等上报超时秒（默认 120）: ", 120, lo=1, hi=3600)
            if multi:
                _run_safely(run_commands_batch, selected, a)
            else:
                _run_safely(cmd_send, a)
        elif choice == "5":
            a = A()
            a.env = cur["env"]
            a.group = _ask_group(default="dl_yc")
            a.sn = ask_sn("SN/IMEI: ")
            # 流量上报模式：回车=自动判定（观察前几条上报的值序列，见 FlowModeDetector）
            fm_choice = input("流量模式（1=累计上报 absolute，2=差值上报 delta，回车=自动判定）: ").strip()
            a.flow_mode = {"1": "absolute", "2": "delta"}.get(fm_choice, "auto")
            a.duration = 0  # monitor 为长连接模式，忽略 --duration
            print("  监测秒数：monitor 为长连接，一直保持连接直到 Ctrl+C，无需输入")
            a.window = ask_float("统计窗口秒（默认 60）: ", 60, lo=10, hi=86400)
            a.max_delta = ask_float("单条增量阈值（默认 10485760，判定为差值时才生效）: ", 10485760, lo=1024, hi=1e12)
            a.window_max = ask_float("窗口增量阈值（默认 52428800，判定为差值时才生效）: ", 52428800, lo=1024, hi=1e12)
            _run_safely(cmd_monitor, a)
        else:
            print("  无效选择")


# ================================================================ CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="MQTT 设备调试工具", formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    p.add_argument("--env", default="test", help="环境名：test / stag / prod（默认 test）")
    # 公共参数：让 --env 既能写在子命令前，也能写在子命令后
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env", default="test", help="环境名：test / stag / prod（默认 test）")
    sub = p.add_subparsers(dest="cmd")

    e = sub.add_parser("env", parents=[common], help="MQTT 环境调试")
    e.add_argument("--group", default=None, help="顺便确认订阅的 Topic 族")
    e.add_argument("--sn", default=None, help="SN/IMEI")
    e.add_argument("--check-command", action="store_true",
                   help="额外订阅下发通道（会收到平台下发给该设备的指令副本，生产慎用）")
    e.set_defaults(func=cmd_env, check_command=False)

    s = sub.add_parser("scan", parents=[common], help="扫描在线设备")
    s.add_argument("--group", default="dl_yc", help="Topic 族，逗号分隔多个")
    s.add_argument("--duration", type=float, default=0,
                   help="扫描秒数；0（默认）= 不限时，按 Ctrl+C 停止并输出结果")
    s.add_argument("--qos", type=int, default=1)
    s.add_argument("--top", type=int, default=30)
    s.set_defaults(func=cmd_scan)

    w = sub.add_parser("watch", parents=[common], help="观察设备上报")
    w.add_argument("--group", default="dl_yc")
    w.add_argument("--sn", required=True)
    w.add_argument("--duration", type=float, default=0,
                   help="观察秒数；0（默认）= 不限时，按 Ctrl+C 停止并输出结果")
    w.add_argument("--with-result", action="store_true", help="同时订阅回执 Topic")
    w.add_argument("--raw", action="store_true", help="打印完整原始 payload")
    w.add_argument("--dup-window", type=float, default=5.0,
                   help="重复消息判定窗口(s)：同 payload 在此窗口内再次到达视为重复")
    # ---- 字段不变性看护 / 流量监测参数 ----
    w.add_argument("--vendor", default="", help="厂商名（如 拓昌/达诺/黑石/几米/大塔/启瑞）。"
                   "仅用于多 IMEI 判定（拓昌类双 IMEI）。流量模式请用 --flow-mode 或 "
                   "devices.yaml 的 flow_mode 字段指定，不再按厂商名推断")
    w.add_argument("--multi-imei", action="store_true",
                   help="设备上报两个 IMEI（如拓昌类）；不传则按单 IMEI 看护")
    w.add_argument("--flow-mode", dest="flow_mode", choices=["auto", "delta", "absolute"],
                   default="auto",
                   help="流量上报方式：auto=自动判定（devices.yaml 的 flow_mode 优先；"
                        "无配置时观察上报值序列：出现下降/归零→差值，连续单调递增→累计）；"
                        "delta=差值上报（每分钟增量KB，工具累加、跨日/跨月清零）；"
                        "absolute=累计上报（设备直接给当日/当月累计值，工具判递增/不超3000GB）")
    w.add_argument("--flow-fields", dest="flow_fields", default=None,
                   help="只监测指定流量字段，逗号分隔。例：card1_daily_flow,card1_monthly_flow")
    w.add_argument("--window", type=float, default=60, help="统计窗口秒数")
    w.add_argument("--max-delta", type=float, default=800 * 1024 * 1024,
                   help="相邻两条上报的最大增量（默认 800MB）")
    w.add_argument("--window-max", type=float, default=50 * 1024 * 1024, help="窗口内最大增量")
    w.add_argument("--daily-max-gb", dest="daily_max_gb", type=float, default=ABS_DAILY_MAX_GB,
                   help="absolute（累计上报）模式：日累计流量上限 GB（默认 3000）")
    w.add_argument("--monthly-max-gb", dest="monthly_max_gb", type=float, default=ABS_MONTHLY_MAX_GB,
                   help="absolute（累计上报）模式：月累计流量上限 GB（默认 3000）")
    w.add_argument("--time-gap", dest="time_gap", type=float, default=TIME_GAP_DEFAULT_SECONDS,
                   help="currentTime 上报间隔异常阈值秒（默认 90，正常约 60~100s 一报）")
    w.add_argument("--reconnect-interval", dest="reconnect_interval", type=float, default=None,
                   help="MQTT 自动重连间隔秒（默认跟随 env.yaml，通常 1200=20 分钟；"
                        "实测 broker 约 20 分钟踢一次连接。0=关闭定时重连但仍掉线自愈）")
    w.add_argument("--reset-on-reconnect", dest="reset_on_reconnect", action="store_true",
                   help="自动重连时把 delta（差值上报）累计计数器清零、从 0 重新累计。"
                        "默认不清零：重连前的累计值保留，新上报在原值上继续累加，"
                        "只有手动停止（Ctrl+C）才清零")
    w.set_defaults(func=cmd_watch, reconnect_interval=None, reset_on_reconnect=False)

    c = sub.add_parser("send", parents=[common], help="下发指令并验证生效")
    c.add_argument("--group", default="dl_yc")
    c.add_argument("--sn", required=True)
    c.add_argument("--cmd", required=True, help=f"指令 key：{', '.join(CATALOG)}")
    c.add_argument("--args", nargs="*", default=[], help="模板参数")
    c.add_argument("--dry-run", action="store_true", help="只生成 payload 不下发")
    c.add_argument("--yes", action="store_true", help="高危指令确认执行")
    c.add_argument("--no-verify", dest="verify", action="store_false", help="跳过生效验证")
    c.add_argument("--verify-field", default=None, help="手动指定验证字段")
    c.add_argument("--expect", default=None, help="手动指定期望值")
    c.add_argument("--ack-timeout", type=float, default=30)
    c.add_argument("--report-timeout", type=float, default=120)
    c.add_argument("--protocol", dest="protocol", choices=["zte", "unisoc"], default=None,
                   help="强制指定指令集：zte=中兴微（单层 JSON），unisoc=展锐/ASR（cmds 数组）；"
                        "默认按 Topic 族自动推断")
    c.set_defaults(func=cmd_send, verify=True)

    m = sub.add_parser("monitor", parents=[common], help="长时间监测流量字段异常")
    m.add_argument("--group", default="dl_yc")
    m.add_argument("--sn", required=True)
    m.add_argument("--duration", type=float, default=0,
                   help="（已忽略）monitor 为长连接模式，一直保持连接直到 Ctrl+C 才断开")
    m.add_argument("--window", type=float, default=60, help="统计窗口秒数")
    m.add_argument("--max-delta", type=float, default=800 * 1024 * 1024,
                   help="相邻两条上报的最大增量（默认 800MB）")
    m.add_argument("--window-max", type=float, default=50 * 1024 * 1024, help="窗口内最大增量")
    m.add_argument("--flow-mode", dest="flow_mode", choices=["auto", "delta", "absolute"],
                   default="auto",
                   help="流量上报方式：auto=自动判定（devices.yaml 的 flow_mode 优先；"
                        "无配置时观察上报值序列：出现下降/归零→差值，连续单调递增→累计）；"
                        "delta=差值上报（每分钟增量KB，工具累加、跨日/跨月清零）；"
                        "absolute=累计上报（设备直接给当日/当月累计值，工具判递增/不超3000GB）")
    m.add_argument("--flow-fields", dest="flow_fields", default=None,
                   help="只监测/导出指定的流量字段，逗号分隔。例："
                        "card1_daily_flow,card1_monthly_flow。未指定时按实际出现的字段动态发现。")
    m.add_argument("--vendor", default="", help="厂商名（如 拓昌/达诺等）。"
                   "仅用于多 IMEI 判定。流量模式请用 --flow-mode 或 devices.yaml 指定")
    m.add_argument("--multi-imei", action="store_true",
                   help="设备上报两个 IMEI（如拓昌类）；不传则按单 IMEI 看护")
    m.add_argument("--daily-max-gb", dest="daily_max_gb", type=float, default=ABS_DAILY_MAX_GB,
                   help="absolute（累计上报）模式：日累计流量上限 GB（默认 3000）")
    m.add_argument("--monthly-max-gb", dest="monthly_max_gb", type=float, default=ABS_MONTHLY_MAX_GB,
                   help="absolute（累计上报）模式：月累计流量上限 GB（默认 3000）")
    m.add_argument("--time-gap", dest="time_gap", type=float, default=TIME_GAP_DEFAULT_SECONDS,
                   help="currentTime 上报间隔异常阈值秒（默认 90，正常约 60~100s 一报）")
    m.add_argument("--reconnect-interval", dest="reconnect_interval", type=float, default=None,
                   help="MQTT 自动重连间隔秒（默认跟随 env.yaml，通常 1200=20 分钟；"
                        "实测 broker 约 20 分钟踢一次连接。0=关闭定时重连但仍掉线自愈）")
    m.add_argument("--reset-on-reconnect", dest="reset_on_reconnect", action="store_true",
                   help="自动重连时把 delta（差值上报）累计计数器清零、从 0 重新累计。"
                        "默认不清零：重连前的累计值保留，新上报在原值上继续累加，"
                        "只有手动停止（Ctrl+C）才清零")
    m.set_defaults(func=cmd_monitor, reconnect_interval=None, reset_on_reconnect=False)
    return p


def _install_interrupt_guard() -> None:
    """把「点击终止程序」变成可捕获的 KeyboardInterrupt。

    背景（Windows 实测踩坑）：
      * 终端里按 Ctrl+C 会走 SIGINT -> Python 抛 KeyboardInterrupt，正常。
      * 但 IDE 的「停止/终止」按钮、以及 `GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT)`
        发的是 **CTRL_BREAK**。若进程正处于 `queue.get()` / `time.sleep()` 这类
        C 层阻塞调用中，CTRL_BREAK 可能直接把进程干掉（退出码 0xC000013A），
        Python 层拿不到异常 —— 表现就是「汇总结果整块没输出」。
      * Windows 上 `signal.SIGBREAK` 可被显式捕获。注册一个处理器，
        在其中 `raise KeyboardInterrupt`，即可在阻塞返回后统一走正常汇总路径。

    POSIX 上只有 SIGINT，重复注册无害。
    """
    def _handler(signum, frame):  # noqa: ANN001, ARG001
        raise KeyboardInterrupt

    for name in ("SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError, RuntimeError):
            # 非主线程 / 平台不支持，忽略（POSIX 下 SIGINT 默认行为依然可用）
            pass


@contextmanager
def _suppress_interrupt():
    """在关键落盘阶段临时屏蔽 Ctrl+C/SIGBREAK，避免汇总或 Excel 保存被打断。

    背景：监测循环用 try/except KeyboardInterrupt 响应 Ctrl+C 停止采集，
    但循环结束后的「汇总 + wb.save() 导出 Excel」阶段，信号处理器仍活跃。
    此时若用户再按一次 Ctrl+C（想退出或误触），会中断 zip 写入，导致：
      * Excel 文件保存一半损坏；
      * 裸抛 KeyboardInterrupt traceback。

    这里在进入时把 SIGINT/SIGBREAK 临时设为 SIG_IGN（忽略），退出时恢复为
    之前注册的处理器，确保落盘过程不可被 Ctrl+C 打断。
    """
    saved = {}
    for name in ("SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            saved[sig] = signal.getsignal(sig)
            signal.signal(sig, signal.SIG_IGN)
        except (ValueError, OSError, RuntimeError):
            # 非主线程 / 平台不支持：无处理器可改，跳过
            pass
    try:
        yield
    finally:
        for sig, old in saved.items():
            try:
                signal.signal(sig, old)
            except (ValueError, OSError, RuntimeError):
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _install_interrupt_guard()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        return interactive()
    try:
        return args.func(args)
    except MqttConnectionError as exc:
        # 连接失败不再裸打 traceback：给一行原因 + 可操作的排查建议。
        print(f"\n! 连接 MQTT 服务器失败：{exc}")
        print(hr("-"))
        print("  已自动重试仍失败。排查建议：")
        print("   1) 确认本机网络可用（能上网 / VPN 已连接）")
        print("   2) 用 `python mqtt_debug.py env` 查看当前环境地址，")
        print("      再用 `telnet <host> <port>` 测试端口是否可达")
        print("   3) 询问运维确认 broker 服务器是否在线")
        print("   4) 若为现场网络波动，稍等片刻重新运行即可")
        print(hr("-"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
