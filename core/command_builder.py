"""指令构建：按协议（中兴微 / 展锐·ASR）生成下发 JSON。

设计要点
--------
1. 模板统一写成 ``%s`` 占位 **不带引号**，参数由 :func:`json.dumps` 负责加引号，
   避免 ``{"simSwitch":"%s"}`` 这类已带引号模板出现双引号漏洞。

2. **参数按协议区分数值 / 字符串**（``arg_types``）。协议文档里这两者是有区别的：

   ==================================  ========  ======================
   协议原文                             参数类型  构建结果
   ==================================  ========  ======================
   ``{"speed_uplink":%s}``              num       ``{"speed_uplink":1024}``
   ``{..,"value":%s}``                  num       ``"value":1024``
   ``{"simSwitch":"%s"}``               str       ``{"simSwitch":"2"}``
   ``{"ssid_pwd":"%s"}``                str       ``{"ssid_pwd":"A:1"}``
   ==================================  ========  ======================

   即「占位符**在协议里带引号 = 字符串，不带引号 = 数值**」。早期版本把全部参数
   当字符串输出（``{"speed_uplink":"1024"}``），与规范不符，已修正。

3. 协议里为 ``null`` 的指令（展锐/ASR 的设备休眠、黑名单、OTA 等）不会生成 payload，
   而是返回 ``applicable=False``，由用例层 ``pytest.skip`` 标记「不适用」。

4. 回执匹配名 ``ack_name`` 按协议区分：中兴微用 JSON 键名，展锐/ASR 用 ``cmd_name``。

5. 参数数量容错：模板无占位符时忽略多余参数；需要 2 个参数而只给了 1 个
   ``"账号:密码"`` 形式时自动拆分（贴合现场使用习惯）。
"""
from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

# 协议常量
PROTO_ZTE = "zte"        # 中兴微：单层 JSON
PROTO_UNISOC = "unisoc"  # 展锐 / ASR：cmds 数组

# 回执模式
ACK_REQUIRED = "required"      # 必须等回执
ACK_NONE = "none"              # 无回执（reboot / reset 等），仅记录
ACK_BEST_EFFORT = "best_effort"  # 尽力等（如关机，设备可能来不及回）

# 占位符参数类型
ARG_NUM = "num"   # 数值：内联为 JSON number（协议原文占位符不带引号）
ARG_STR = "str"   # 字符串：json.dumps 后带双引号（协议原文占位符带引号）


class CommandNotApplicable(Exception):
    """该协议不支持此指令（协议文档为 null）。"""


class CommandError(Exception):
    """指令参数 / 模板错误。"""


@dataclass(frozen=True)
class CommandSpec:
    key: str
    label: str                                # 中文名
    zte_template: Optional[str] = None        # 为 None 表示不适用
    unisoc_template: Optional[str] = None
    zte_ack_name: Optional[str] = None
    unisoc_ack_name: Optional[str] = None
    ack_mode: str = ACK_REQUIRED
    dangerous: bool = False                   # 高危：重启/恢复出厂/关机/OTA
    default_zte_args: Tuple[Any, ...] = ()
    default_unisoc_args: Tuple[Any, ...] = ()
    zte_arg_types: Tuple[str, ...] = ()      # 与 zte_template 占位符一一对应
    unisoc_arg_types: Tuple[str, ...] = ()   # 与 unisoc_template 占位符一一对应
    menu_hidden: bool = False                # 交互菜单不列出（约定不测试的指令）
    note: str = ""
    # 参数校验/整形（可选）：(protocol, args) -> args，非法时抛 CommandError。
    # 在 build_command 渲染前调用；可修形（如 zte WiFi 把 (账号, 密码) 拼成 "账号:密码"）。
    validate: Optional[Callable[[str, Tuple[Any, ...]], Tuple[Any, ...]]] = None


# ---------------------------------------------------------------- 指令目录
def _spec(*args, **kwargs) -> CommandSpec:
    return CommandSpec(*args, **kwargs)


def _has_chinese(text: str) -> bool:
    """是否含中文（CJK 统一表意文字）。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _validate_wifi(protocol: str, args: Tuple[Any, ...]) -> Tuple[Any, ...]:
    """WiFi 名称/密码参数校验与整形（2026-10-06 现场报错修复）。

    两种输入形态都认，先统一校验再按协议整形：
        ("1111:12345678",)  或  ("1111", "12345678")
    校验规则：
        * 账号（SSID）非空、最长 32 位、不含中文
        * 密码 8~63 位（协议要求；现场只发 6 位密码被设备 result=0 拒绝）
    整形输出（与模板占位数一致）：
        * zte    : ("账号:密码",)      -> {"ssid_pwd":"账号:密码"}
        * unisoc : ("账号", "密码")    -> hotspot_name / hotspot_password
    """
    args = tuple(args or ())
    if len(args) == 1 and isinstance(args[0], str) and ":" in args[0]:
        ssid, pwd = str(args[0]).split(":", 1)
    elif len(args) == 2:
        ssid, pwd = str(args[0]), str(args[1])
    elif len(args) == 1:
        raise CommandError(
            f"只给了 1 个参数 {args[0]!r}，缺账号。WiFi 参数格式为 账号:密码"
            f"（例：1111:12345678），或两个参数：1111 12345678"
        )
    else:
        raise CommandError(
            "WiFi 指令参数为 账号:密码（例：1111:12345678），或两个参数：账号 密码"
        )
    if not ssid:
        raise CommandError("WiFi 账号（SSID）不能为空")
    if len(ssid) > 32:
        raise CommandError(f"WiFi 账号（SSID）最长 32 位，当前 {len(ssid)} 位：{ssid!r}")
    if _has_chinese(ssid):
        raise CommandError(f"WiFi 账号（SSID）不支持中文：{ssid!r}")
    if not (8 <= len(pwd) <= 63):
        raise CommandError(
            f"WiFi 密码必须 8~63 位，当前 {len(pwd)} 位：{pwd!r}"
        )
    if protocol == PROTO_ZTE:
        return (f"{ssid}:{pwd}",)
    return (ssid, pwd)


CATALOG: Dict[str, CommandSpec] = {
    # ---------------- 限速 ----------------
    "uplink_speed": _spec(
        key="uplink_speed", label="上行限速",
        zte_template='{"speed_uplink":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"network_speed_limit","cmd_params":{"type":"upload","unit":"KB","value":%s}}]}',
        zte_ack_name="speed_limit", unisoc_ack_name="network_speed_limit",
        default_zte_args=("1024",), default_unisoc_args=(1024,),
        zte_arg_types=(ARG_NUM,), unisoc_arg_types=(ARG_NUM,),   # 协议原文：{"speed_uplink":%s}
        note="实测回执 cmd=speed_limit（不是 speed_uplink）",
    ),
    "downlink_speed": _spec(
        key="downlink_speed", label="下行限速",
        zte_template='{"speed_downlink":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"network_speed_limit","cmd_params":{"type":"download","unit":"KB","value":%s}}]}',
        zte_ack_name="speed_limit", unisoc_ack_name="network_speed_limit",
        default_zte_args=("2048",), default_unisoc_args=(2048,),
        zte_arg_types=(ARG_NUM,), unisoc_arg_types=(ARG_NUM,),   # 协议原文：{"speed_downlink":%s}
        note="实测回执 cmd=speed_limit；上下行回执同名，无法区分方向",
    ),
    # ---------------- 恢复出厂 ----------------
    "reset": _spec(
        key="reset", label="恢复出厂",
        zte_template='{"reset_device":1}',
        unisoc_template='{"cmds":[{"cmd_name":"recovery"}]}',
        zte_ack_name="reset_device", unisoc_ack_name="recovery",
        ack_mode=ACK_NONE, dangerous=True,
        note="不清除限速；卡槽恢复默认；休眠恢复默认 30 分钟",
    ),
    # ---------------- 切卡 ----------------
    "sim_switch": _spec(
        key="sim_switch", label="设备切卡",
        zte_template='{"simSwitch":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"sim_switch","cmd_params":{"sim_id":%s}}]}',
        zte_ack_name="simSwitch", unisoc_ack_name="sim_switch",
        default_zte_args=("2",), default_unisoc_args=(2,),
        zte_arg_types=(ARG_STR,), unisoc_arg_types=(ARG_NUM,),   # {"simSwitch":"%s"} vs {"sim_id":%s}
    ),
    # ---------------- WiFi ----------------
    "wifi_2g": _spec(
        key="wifi_2g", label="修改 WiFi 名称/密码 2.4G",
        zte_template='{"ssid_pwd":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"hotspot_modify","cmd_params":{"hotspot_name":%s,"hotspot_password":%s,"hotspot_band":"0"}}]}',
        zte_ack_name="ssid_pwd", unisoc_ack_name="hotspot_modify",
        default_zte_args=("QA_2G:REPLACE_ME_123",), default_unisoc_args=("QA_2G", "REPLACE_ME_123"),
        zte_arg_types=(ARG_STR,), unisoc_arg_types=(ARG_STR, ARG_STR),
        validate=_validate_wifi,
        note="中兴微格式为 账号:密码；展锐/ASR 为 hotspot_name + hotspot_password 两个参数，"
             "只给一个 账号:密码 时会自动拆分",
    ),
    "wifi_5g": _spec(
        key="wifi_5g", label="修改 WiFi 名称/密码 5G",
        zte_template='{"ssid_pwd":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"hotspot_modify_5G","cmd_params":{"hotspot_name":%s,"hotspot_password":%s,"hotspot_band":"1"}}]}',
        zte_ack_name="ssid_pwd", unisoc_ack_name="hotspot_modify_5G",
        default_zte_args=("QA_5G:REPLACE_ME_123",), default_unisoc_args=("QA_5G", "REPLACE_ME_123"),
        zte_arg_types=(ARG_STR,), unisoc_arg_types=(ARG_STR, ARG_STR),
        validate=_validate_wifi,
        note="中兴微 4G/5G 同为 ssid_pwd 键；展锐/ASR 为两个参数，只给一个 账号:密码 时自动拆分",
    ),
    # ---------------- 重启 ----------------
    "reboot": _spec(
        key="reboot", label="重启设备",
        zte_template='{"reboot":1}',
        unisoc_template='{"cmds":[{"cmd_name":"reboot"}]}',
        zte_ack_name="reboot", unisoc_ack_name="reboot",
        ack_mode=ACK_NONE, dangerous=True,
    ),
    # ---------------- 休眠 ----------------
    "wifi_sleep_flag": _spec(
        key="wifi_sleep_flag", label="设备休眠",
        zte_template='{"wifi_sleep_flag":%s}',
        unisoc_template=None,  # 协议为 null → 不适用
        zte_ack_name="wifi_sleep_flag", unisoc_ack_name=None,
        default_zte_args=("1",),
        zte_arg_types=(ARG_STR,),          # 协议原文：{"wifi_sleep_flag":"1"}
        note="展锐/ASR 协议为 null",
    ),
    "wifi_sleep_time": _spec(
        key="wifi_sleep_time", label="休眠时间",
        zte_template='{"wifi_sleep_time":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"shutdown_timeout_modify","cmd_params":{"mode":%s}}]}',
        zte_ack_name="wifi_sleep_time", unisoc_ack_name="shutdown_timeout_modify",
        default_zte_args=("30",), default_unisoc_args=(30,),
        zte_arg_types=(ARG_STR,), unisoc_arg_types=(ARG_NUM,),  # {"wifi_sleep_time":"%s"} vs {"mode":%s}
        note="恢复出厂后应恢复默认 30 分钟",
    ),
    # ---------------- 黑名单 ----------------
    "add_blacklist": _spec(
        key="add_blacklist", label="添加黑名单",
        zte_template='{"add_blacklist":%s}',
        unisoc_template=None,
        zte_ack_name="add_blacklist", unisoc_ack_name=None,
        default_zte_args=("AA:BB:CC:DD:EE:FF",),
        zte_arg_types=(ARG_STR,),
        menu_hidden=True,   # 2026-10-06 约定：黑名单/OTA/信道均不测试
        note="展锐/ASR 协议为 null；按约定不测试",
    ),
    "del_blacklist": _spec(
        key="del_blacklist", label="移除黑名单",
        zte_template='{"del_blacklist":%s}',
        unisoc_template=None,
        zte_ack_name="del_blacklist", unisoc_ack_name=None,
        default_zte_args=("AA:BB:CC:DD:EE:FF",),
        menu_hidden=True,
        note="展锐/ASR 协议为 null；按约定不测试",
    ),
    # ---------------- 关机 ----------------
    "power_off": _spec(
        key="power_off", label="关机",
        zte_template='{"power_off":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"power_off"}]}',
        zte_ack_name="power_off", unisoc_ack_name="power_off",
        ack_mode=ACK_BEST_EFFORT, dangerous=True,
        default_zte_args=("0",),
        zte_arg_types=(ARG_STR,),          # 协议原文：{"power_off":"%s"}，0=关机
        note="中兴微 %s=0 为关机；展锐/ASR 模板无参数。整体测试中永远最后一步执行",
    ),
    # ---------------- OTA ----------------
    "ota_upgrade": _spec(
        key="ota_upgrade", label="OTA 升级",
        zte_template='{"ota_upgrade":%s}',
        unisoc_template=None,
        zte_ack_name="ota_upgrade", unisoc_ack_name=None,
        default_zte_args=("http://ota.boorgeelcloud.com/fw/demo.bin",),
        zte_arg_types=(ARG_STR,),
        dangerous=True,
        menu_hidden=True,
        note="展锐/ASR 协议为 null；按约定不测试",
    ),
    # ---------------- 信道 ----------------
    "wifi_channel": _spec(
        key="wifi_channel", label="切换信道",
        zte_template='{"wifi_channel":%s}',
        unisoc_template=None,
        zte_ack_name="wifi_channel", unisoc_ack_name=None,
        default_zte_args=("6",),
        menu_hidden=True,
        note="展锐/ASR 未定义信道切换；按约定不测试",
    ),
    # ---------------- 二次鉴权 ----------------
    "second_auth": _spec(
        key="second_auth", label="二次鉴权切卡",
        zte_template='{"second_auth":%s}',
        unisoc_template='{"cmds":[{"cmd_name":"second_auth","cmd_params":{"switch":%s}}]}',
        zte_ack_name="second_auth", unisoc_ack_name="second_auth",
        default_zte_args=("1",), default_unisoc_args=(1,),
        zte_arg_types=(ARG_STR,), unisoc_arg_types=(ARG_NUM,),   # {"second_auth":"%s"} vs {"switch":%s}
    ),
}


@dataclass
class BuiltCommand:
    key: str
    label: str
    protocol: str
    payload: str = ""                 # 实际下发字符串
    obj: Optional[Dict[str, Any]] = None
    ack_name: Optional[str] = None
    ack_mode: str = ACK_REQUIRED
    dangerous: bool = False
    applicable: bool = True
    reason: str = ""
    note: str = ""

    @property
    def expect_ack(self) -> bool:
        return self.applicable and self.ack_mode in (ACK_REQUIRED, ACK_BEST_EFFORT)

    def assert_applicable(self) -> "BuiltCommand":
        if not self.applicable:
            raise CommandNotApplicable(f"[{self.label}] {self.reason}")
        return self

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.label}<{self.protocol}> {self.payload}"


def _coerce(value: Any, kind: str) -> Any:
    """按占位符类型把参数规整为 JSON 可序列化的值。

    * ``ARG_NUM`` —— 允许 int/float，或能转成数字的字符串；否则报错。
    * ``ARG_STR`` —— 一律转字符串。
    """
    if kind == ARG_NUM:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return value
        text = str(value).strip()
        try:
            return int(text)
        except ValueError:
            try:
                return float(text)
            except ValueError as exc:
                raise CommandError(
                    f"参数 {value!r} 需要数值（协议原文占位符不带引号），无法转换"
                ) from exc
    return str(value)


def _normalize_args(template: str, args: Tuple[Any, ...]) -> Tuple[Any, ...]:
    """参数数量容错。

    * 模板没有 ``%s`` 占位符 → 忽略多余参数（如 unisoc 的 ``power_off``）。
    * 需要 N 个参数、只给了 1 个 ``"账号:密码"`` → 按第一个 ``:`` 拆分成 2 个。
    * 仍然对不上 → 抛 ``CommandError``，并提示期望几个参数。
    """
    need = template.count("%s")
    args = tuple(args or ())
    if need == 0:
        return ()
    if len(args) == need:
        return args
    if need == 2 and len(args) == 1 and isinstance(args[0], str) and ":" in args[0]:
        return tuple(args[0].split(":", 1))     # "账号:密码" -> ("账号", "密码")
    raise CommandError(
        f"模板需要 {need} 个参数，实际给了 {len(args)} 个：{args}"
        + ("（可写成 \"账号:密码\" 由工具自动拆分）" if need == 2 else "")
    )


def _render(template: str, args: Tuple[Any, ...], arg_types: Tuple[str, ...] = ()) -> str:
    """把参数按 JSON 规则序列化后填入 ``%s``。"""
    use_args = _normalize_args(template, args)
    kinds = tuple(arg_types) + (ARG_STR,) * max(0, len(use_args) - len(arg_types))
    rendered = tuple(
        json.dumps(_coerce(a, kinds[i] if i < len(kinds) else ARG_STR), ensure_ascii=False)
        for i, a in enumerate(use_args)
    )
    try:
        return template % rendered if rendered else template
    except TypeError as exc:
        raise CommandError(f"模板参数不匹配: {template} args={args} ({exc})") from exc


def _norm_key(key: Any) -> str:
    """指令 key 容错清洗。

    现场踩坑（2026-10-06）：输入的「wifi_sleep_time」末尾带了不可见字符
    （复制粘贴带入零宽字符 / 旧版本交互未 strip），CATALOG 匹配失败直接崩掉。
    这里统一清洗：去零宽字符 → 去首尾空白（含 \\r、全角空格）→ 去首尾逗号分号 → 转小写。
    """
    text = str(key or "")
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff"):
        text = text.replace(ch, "")
    return text.strip().strip(",，;；").strip().lower()


def build_command(protocol: str, key: str, args: Optional[Tuple[Any, ...]] = None) -> BuiltCommand:
    """构建一条指令。

    :param protocol: ``zte`` / ``unisoc``
    :param key:      :data:`CATALOG` 中的指令 key
    :param args:     模板参数；``None`` 时取该协议的默认参数
    :raises CommandNotApplicable: 该协议不支持（协议文档为 null）
    """
    key = _norm_key(key)
    spec = CATALOG.get(key)
    if spec is None:
        close = difflib.get_close_matches(key, CATALOG.keys(), n=3, cutoff=0.5)
        hint = f"；最接近的是：{', '.join(close)}" if close else ""
        raise CommandError(f"未知指令 key={key!r}{hint}；可用：{', '.join(sorted(CATALOG))}")
    if protocol not in (PROTO_ZTE, PROTO_UNISOC):
        raise CommandError(f"未知协议 protocol={protocol!r}，可选：zte / unisoc")

    if protocol == PROTO_ZTE:
        template, ack_name, defaults = spec.zte_template, spec.zte_ack_name, spec.default_zte_args
        arg_types = spec.zte_arg_types
    else:
        template, ack_name, defaults = spec.unisoc_template, spec.unisoc_ack_name, spec.default_unisoc_args
        arg_types = spec.unisoc_arg_types

    if template is None:
        return BuiltCommand(
            key=key, label=spec.label, protocol=protocol,
            ack_mode=spec.ack_mode, dangerous=spec.dangerous,
            applicable=False,
            reason=f"协议 {protocol.upper()} 未定义该指令（协议文档中为 null），标记「不适用」",
            note=spec.note,
        )

    use_args = tuple(defaults) if args is None else tuple(args)
    if spec.validate is not None:
        # 参数校验与整形（如 WiFi 账号/密码长度校验、zte 拼成 "账号:密码"）
        use_args = spec.validate(protocol, use_args)
    payload = _render(template, use_args, arg_types)
    return BuiltCommand(
        key=key, label=spec.label, protocol=protocol,
        payload=payload, obj=json.loads(payload),
        ack_name=ack_name, ack_mode=spec.ack_mode, dangerous=spec.dangerous,
        applicable=True, note=spec.note,
    )


def validate_command_args(protocol: str, key: str,
                          args: Optional[Tuple[Any, ...]] = None) -> Tuple[Any, ...]:
    """按指令的校验器检查参数（无校验器则原样返回），不构建指令。

    供交互层在输入阶段提前校验，输错就地重问，不必等 build_command 才报错。
    """
    spec = CATALOG.get(_norm_key(key))
    if spec is None or spec.validate is None:
        return tuple(args or ())
    return spec.validate(protocol, tuple(args or ()))


def list_commands(protocol: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """列出指令清单（便于报告/调试）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for key, spec in CATALOG.items():
        applicable = True
        if protocol == PROTO_ZTE:
            applicable = spec.zte_template is not None
        elif protocol == PROTO_UNISOC:
            applicable = spec.unisoc_template is not None
        out[key] = {
            "label": spec.label,
            "protocol": protocol or "all",
            "applicable": applicable,
            "ack_mode": spec.ack_mode,
            "dangerous": spec.dangerous,
            "note": spec.note,
        }
    return out


def receipt_predicate(ack_name: Optional[str]):
    """生成一个「是否是指令回执」的判定函数，供 ``wait_for_message`` 使用。"""
    def _pred(msg) -> bool:
        data = getattr(msg, "json_obj", None)
        if not isinstance(data, dict):
            return False
        if "result" not in data or "cmd" not in data:
            return False
        if ack_name and str(data.get("cmd")) != str(ack_name):
            return False
        return True

    return _pred
