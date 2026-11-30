"""离线单元测试：不连接 broker，验证 Topic 构建 / 指令构建 / 字段校验三大纯函数模块的逻辑。

用途：CI 冒烟、改配置后自检、无设备时也能验证框架自身正确性。
"""
from __future__ import annotations

import json

import pytest

from core.command_builder import (
    CATALOG,
    CommandError,
    CommandNotApplicable,
    build_command,
    list_commands,
)
from core.config_loader import load_devices
from core.topic_builder import (
    TOPIC_PROFILES,
    DeviceTopics,
    build_topics,
    build_topics_for,
    infer_topic_group,
)
from core.validator import REQUIRED_FIELDS, is_success_receipt, validate_receipt, validate_report

pytestmark = [pytest.mark.offline]


# ---------------------------------------------------------------- Topic
def test_topic_literals():
    tp = build_topics("dl_yc", "SN123")
    assert tp.report == "dl/yc/device/out/SN123"
    assert tp.result == "dl/yc/device/result/SN123"
    assert tp.command == "dl/yc/device/in/SN123"
    assert (tp.qos_report, tp.qos_command, tp.qos_result) == (2, 1, 1)

    tp = build_topics("hs", "867293051111111")
    assert tp.report == "/hs/device/out/867293051111111"
    assert tp.command == "/hs/device/in/867293051111111"

    tp = build_topics("dt", "867293053333333")
    assert tp.report == "dt/device/out/867293053333333"

    tp = build_topics("tc", "TCU20240001")
    assert tp.report == "/tc/device/out/TCU20240001"
    assert tp.command == "/tc/device/in/TCU20240001"

    tp = build_topics("tc_yc", "TCY20240001")
    assert tp.report == "tc/yc/device/out/TCY20240001"
    assert tp.command == "tc/yc/device/in/TCY20240001"
    assert tp.has_result is False

    # 几米云卡：/hs/yc/device/out|result|in/#，SN 标识，展锐/ASR 指令
    tp = build_topics("hs_yc", "JM20240001")
    assert tp.report == "/hs/yc/device/out/JM20240001"
    assert tp.result == "/hs/yc/device/result/JM20240001"
    assert tp.command == "/hs/yc/device/in/JM20240001"
    assert tp.identity_type == "SN"
    assert tp.has_result is True
    assert (tp.qos_report, tp.qos_command, tp.qos_result) == (2, 1, 1)

    # 中兴微：zxw/out|result|in/#，IMEI 标识，QOS 上报2/回执1/下发1
    tp = build_topics("zxw", "864894074301319")
    assert tp.report == "zxw/out/864894074301319"
    assert tp.result == "zxw/result/864894074301319"
    assert tp.command == "zxw/in/864894074301319"
    assert tp.identity_type == "IMEI"
    assert tp.has_result is True
    assert (tp.qos_report, tp.qos_command, tp.qos_result) == (2, 1, 1)

    # 中兴微(直连)：zxw/device/out|result|in/#，IMEI 标识，QOS 上报2/回执1/下发1
    tp = build_topics("zxw1", "864894074301319")
    assert tp.report == "zxw/device/out/864894074301319"
    assert tp.result == "zxw/device/result/864894074301319"
    assert tp.command == "zxw/device/in/864894074301319"
    assert tp.identity_type == "IMEI"
    assert tp.has_result is True
    assert (tp.qos_report, tp.qos_command, tp.qos_result) == (2, 1, 1)


def test_topic_identity_type():
    assert build_topics("dl_yc", "SN1").identity_type == "SN"
    assert build_topics("hs", "867293051111111").identity_type == "IMEI"
    assert build_topics("dt", "867293053333333").identity_type == "IMEI"


def test_topic_infer_by_vendor_chip():
    assert infer_topic_group("云卡", "中兴微") == "dl_yc"
    assert infer_topic_group("达诺", "中兴微") == "dl_yc"
    assert infer_topic_group("启瑞", "中兴微") == "dl_yc"
    assert infer_topic_group("拓昌", "云卡") == "tc_yc"
    assert infer_topic_group("黑石", "ASR") == "hs"
    assert infer_topic_group("几米", "ASR") == "hs"
    assert infer_topic_group("几米", "云卡") == "hs_yc"
    assert infer_topic_group("大塔", "ASR") == "dt"
    assert infer_topic_group("达诺", "ASR") == "dt"
    assert infer_topic_group("拓昌", "展锐") == "tc"


def test_topic_unknown_group():
    with pytest.raises(ValueError):
        build_topics("not_exist", "X")
    with pytest.raises(ValueError):
        infer_topic_group("未知厂商", "未知芯片")


def test_devices_yaml_all_groups_resolvable():
    devices = load_devices(only_enabled=False)
    assert devices, "devices.yaml 中没有设备"
    for dev in devices:
        assert dev.topic_group in TOPIC_PROFILES, f"{dev.id} topic_group 非法"
        tp = build_topics_for(dev)
        assert isinstance(tp, DeviceTopics)
        assert dev.identity() in tp.report


# ---------------------------------------------------------------- 指令
def test_zte_commands_shape():
    for key, spec in CATALOG.items():
        cmd = build_command("zte", key)
        if not cmd.applicable:
            continue
        obj = json.loads(cmd.payload)
        assert isinstance(obj, dict), cmd.payload
        assert cmd.ack_name


def test_unisoc_commands_shape():
    for key, spec in CATALOG.items():
        cmd = build_command("unisoc", key)
        if not cmd.applicable:
            continue
        obj = json.loads(cmd.payload)
        assert isinstance(obj, dict) and isinstance(obj["cmds"], list)
        assert "cmd_name" in obj["cmds"][0]


def test_command_literals():
    # 协议原文占位符「不带引号」= 数值；「带引号」= 字符串
    assert json.loads(build_command("zte", "uplink_speed", ("1024",)).payload) == {"speed_uplink": 1024}
    assert json.loads(build_command("zte", "downlink_speed", ("2048",)).payload) == {"speed_downlink": 2048}
    assert json.loads(build_command("zte", "sim_switch", ("3",)).payload) == {"simSwitch": "3"}
    assert json.loads(build_command("zte", "wifi_2g", ("A_2G:password8",)).payload) == {"ssid_pwd": "A_2G:password8"}
    assert json.loads(build_command("zte", "wifi_sleep_time", ("30",)).payload) == {"wifi_sleep_time": "30"}
    assert json.loads(build_command("zte", "reset").payload) == {"reset_device": 1}
    assert json.loads(build_command("zte", "reboot").payload) == {"reboot": 1}

    assert json.loads(build_command("unisoc", "uplink_speed", (1024,)).payload) == {
        "cmds": [{"cmd_name": "network_speed_limit",
                  "cmd_params": {"type": "upload", "unit": "KB", "value": 1024}}]
    }
    assert json.loads(build_command("unisoc", "sim_switch", (2,)).payload) == {
        "cmds": [{"cmd_name": "sim_switch", "cmd_params": {"sim_id": 2}}]
    }
    assert json.loads(build_command("unisoc", "wifi_sleep_time", (15,)).payload) == {
        "cmds": [{"cmd_name": "shutdown_timeout_modify", "cmd_params": {"mode": 15}}]
    }
    assert json.loads(build_command("unisoc", "wifi_5g", ("QA_5G", "password8")).payload) == {
        "cmds": [{"cmd_name": "hotspot_modify_5G",
                  "cmd_params": {"hotspot_name": "QA_5G", "hotspot_password": "password8",
                                 "hotspot_band": "1"}}]
    }


def test_command_arg_type_coercion():
    """数值占位符接受字符串形式入参；非法数值必须报错。"""
    assert json.loads(build_command("zte", "uplink_speed", ("0",)).payload) == {"speed_uplink": 0}
    assert json.loads(build_command("unisoc", "sim_switch", ("2",)).payload) == {
        "cmds": [{"cmd_name": "sim_switch", "cmd_params": {"sim_id": 2}}]
    }
    with pytest.raises(CommandError):
        build_command("zte", "uplink_speed", ("abc",))


def test_command_arg_normalization():
    """模板无占位符时忽略多余参数；账号:密码 自动拆分为两个参数。"""
    # unisoc 的 power_off 模板没有占位符，多传参数不应报错
    assert json.loads(build_command("unisoc", "power_off", ("1",)).payload) == {
        "cmds": [{"cmd_name": "power_off"}]
    }
    # 只给一个 "账号:密码" 时自动拆分
    assert json.loads(build_command("unisoc", "wifi_2g", ("QA_2G:REPLACE_ME_123",)).payload) == {
        "cmds": [{"cmd_name": "hotspot_modify",
                  "cmd_params": {"hotspot_name": "QA_2G", "hotspot_password": "REPLACE_ME_123",
                                 "hotspot_band": "0"}}]
    }
    # 密码里再含 : 时只按第一个 : 拆分（密码 "password8:rest" 共 14 位，满足 8~63）
    assert json.loads(build_command("unisoc", "wifi_2g", ("QA_2G:password8:rest",)).payload)["cmds"][0][
        "cmd_params"]["hotspot_password"] == "password8:rest"
    # 参数个数仍不对时给出明确错误
    with pytest.raises(CommandError):
        build_command("unisoc", "wifi_2g", ("onlyname",))


def test_command_not_applicable():
    """协议为 null 的指令必须被标记不适用。"""
    for key in ("wifi_sleep_flag", "add_blacklist", "del_blacklist", "ota_upgrade", "wifi_channel"):
        cmd = build_command("unisoc", key)
        assert cmd.applicable is False, key
        assert "不适用" in cmd.reason or "null" in cmd.reason
        with pytest.raises(CommandNotApplicable):
            cmd.assert_applicable()
    # 中兴微侧这些指令应当可用
    for key in ("wifi_sleep_flag", "add_blacklist", "del_blacklist", "ota_upgrade", "wifi_channel"):
        assert build_command("zte", key).applicable is True, key


def test_command_unknown():
    with pytest.raises(CommandError):
        build_command("zte", "not_exist")
    with pytest.raises(CommandError):
        build_command("foo", "reboot")


def test_command_ack_mode():
    assert build_command("zte", "reboot").ack_mode == "none"
    assert build_command("zte", "reset").ack_mode == "none"
    assert build_command("zte", "power_off").ack_mode == "best_effort"
    assert build_command("zte", "uplink_speed").expect_ack is True


def test_list_commands():
    items = list_commands("unisoc")
    assert items["wifi_sleep_flag"]["applicable"] is False
    assert items["reboot"]["applicable"] is True


def test_ack_names_match_real_firmware():
    """回执 cmd 名必须与实测固件一致（否则回执永远匹配不上）。

    * 中兴微限速回执实测为 ``speed_limit``（不是 speed_uplink / speed_downlink）
    * 中兴微切卡回执为 JSON 键名 ``simSwitch``
    * 展锐/ASR 回执用 ``cmd_name``
    """
    assert build_command("zte", "uplink_speed", ("1024",)).ack_name == "speed_limit"
    assert build_command("zte", "downlink_speed", ("2048",)).ack_name == "speed_limit"
    assert build_command("zte", "sim_switch", ("2",)).ack_name == "simSwitch"
    assert build_command("zte", "wifi_sleep_time", ("30",)).ack_name == "wifi_sleep_time"
    assert build_command("unisoc", "uplink_speed", (1024,)).ack_name == "network_speed_limit"
    assert build_command("unisoc", "sim_switch", (2,)).ack_name == "sim_switch"


# ---------------------------------------------------------------- 校验
def _sample_report(**override):
    data = {
        "imei": "867293051234567", "iccid": "89860123456789012345",
        "us": "100", "ds": "200", "speed_limit_up": "1024", "speed_limit_down": "2048",
        "rsrp": "-85", "mainSim": "1", "dualSim": "1", "wifiStatus": "1",
        "currentTime": "20250109115545", "tem": "36", "mnc": "00", "lac": "1234",
        "cell_id": "56789", "ssid": "QA_2G", "password": "REPLACE_ME_123", "connected_num": "2",
        "softwareversion": "V1.0.3", "devicemodel": "MIFI-X1", "macaddress": "AA:BB:CC:DD:EE:FF",
        "card1_daily_flow": "102400", "card1_monthly_flow": "2048000",
        "card2_daily_flow": "0", "card2_monthly_flow": "0",
        "card3_daily_flow": "0", "card3_monthly_flow": "0",
        "card4_daily_flow": "0", "card4_monthly_flow": "0",
        "network_status": "1", "sn": "SN1234567890", "boot_time": "20250109100000",
        "capacity": "78", "connected_list": '[{"mac":"11:22:33:44:55:66"}]',
        "connected_info": '[{"mac":"11:22:33:44:55:66","name":"pc"}]',
        "login_name": "admin", "login_pwd": "admin", "max_connection": "8",
        "wifi_encryption": "1", "wifi_sleep_flag": "1", "wifi_sleep_time": "30",
        "network_mode": "1", "wifi_channel": "6",
    }
    data.update(override)
    return data


def test_report_valid_sample():
    result = validate_report(_sample_report())
    assert result.ok, result.errors
    assert not result.errors


def test_report_missing_and_type():
    payload = _sample_report()
    del payload["rsrp"]
    payload["capacity"] = 78  # 非字符串
    result = validate_report(payload)
    assert not result.ok
    assert any("缺少必检字段：rsrp" in e for e in result.errors)
    assert any("capacity 应为字符串" in e for e in result.errors)


def test_report_rules():
    result = validate_report(_sample_report(
        currentTime="2025-01-09", macaddress="AABBCCDDEEFF",
        capacity="150", connected_num="9", wifiStatus="5", mainSim="7",
        connected_info="{not json}",
    ))
    assert not result.ok
    joined = "\n".join(result.errors)
    for kw in ("currentTime", "macaddress", "capacity", "connected_num", "wifiStatus",
               "mainSim", "connected_info"):
        assert kw in joined, f"未检出 {kw} 的问题：\n{joined}"


def test_report_boundary_ok():
    for capacity, num, status, sim in (("0", "0", "0", "1"), ("100", "8", "2", "4")):
        payload = _sample_report(capacity=capacity, connected_num=num,
                                 wifiStatus=status, mainSim=sim)
        result = validate_report(payload)
        hard = [e for e in result.errors if any(
            k in e for k in ("capacity", "connected_num", "wifiStatus", "mainSim"))]
        assert not hard, hard


def test_report_lenient_type():
    """兼容模式：int 字段视同合法字符串（实测中兴微固件就是这样）。"""
    payload = _sample_report()
    payload.update({"us": 0, "ds": 0, "speed_limit_up": 10240,
                    "card1_daily_flow": 1349733, "capacity": 90})
    assert not validate_report(payload).ok          # 严格模式仍然报错
    result = validate_report(payload, numeric_ok=True)
    hard = [e for e in result.errors if "应为字符串" in e]
    assert not hard, hard
    assert any("已按数值兼容" in w for w in result.warnings)


def test_report_allow_missing():
    """兼容模式：字段缺失降级为告警。"""
    payload = _sample_report()
    for k in ("tem", "network_status", "connected_info", "max_connection", "network_mode"):
        del payload[k]
    assert not validate_report(payload).ok
    result = validate_report(payload, allow_missing=True)
    assert result.ok, result.errors
    assert any("缺少必检字段" in w for w in result.warnings)


def test_report_connected_info_as_list():
    """固件直接发 JSON 数组也算合规。"""
    payload = _sample_report(connected_info=[{"mac": "11:22:33:44:55:66"}])
    assert validate_report(payload).ok, validate_report(payload).errors


def test_required_fields_count():
    assert len(REQUIRED_FIELDS) == 43
    assert len(set(REQUIRED_FIELDS)) == 43


def test_receipt_ok():
    receipt = {"cmd": "nextRptTime", "result": "1", "timeStamp": "20250109115545"}
    result = validate_receipt(receipt, expect_cmd="nextRptTime")
    assert result.ok, result.errors
    assert is_success_receipt(receipt, "nextRptTime")


def test_receipt_real_firmware_int_result():
    """实测固件回执的 result 是 **整数** 1 而非字符串 "1"，必须同样判定成功。"""
    receipt = {"cmd": "speed_limit", "result": 1, "timeStamp": "20260910173130"}
    assert validate_receipt(receipt, expect_cmd="speed_limit").ok
    assert is_success_receipt(receipt, "speed_limit")
    assert not is_success_receipt({"cmd": "speed_limit", "result": 0,
                                   "timeStamp": "20260910173130"}, "speed_limit")


def test_receipt_bad():
    assert not validate_receipt({"cmd": "a", "result": "1"}).ok                      # 缺 timeStamp
    assert not validate_receipt({"cmd": "a", "result": "2", "timeStamp": "1" * 14}).ok
    assert not validate_receipt({"cmd": "a", "result": "1", "timeStamp": "2025"}).ok
    assert not validate_receipt({"cmd": "a", "result": "1",
                                 "timeStamp": "1" * 14}, expect_cmd="b").ok
    assert not is_success_receipt({"cmd": "a", "result": "0", "timeStamp": "1" * 14})
    assert not is_success_receipt("not a dict")


# --------------------------------------- 指令 key 容错（2026-10-06 现场报错修复）
def test_build_command_key_tolerant():
    """key 带首尾空白/零宽字符/逗号/大小写时仍能匹配到正确指令，不再抛未知指令。"""
    for raw in ("wifi_sleep_time", "  wifi_sleep_time  ", "WIFI_SLEEP_TIME",
                "wifi_sleep_time\u200b", "wifi_sleep_time,", " wifi_sleep_time"):
        cmd = build_command("zte", raw, None)
        assert cmd.key == "wifi_sleep_time"
        assert cmd.payload == '{"wifi_sleep_time":"30"}'


def test_unknown_key_error_suggests_close_match():
    """输错 key 报错时给出「最接近的指令」提示 + 完整可用清单，便于现场自查。"""
    with pytest.raises(CommandError) as ei:
        build_command("zte", "wifi_sleep_tim", None)   # 少打一个 e
    msg = str(ei.value)
    assert "wifi_sleep_time" in msg        # 最接近提示
    assert "uplink_speed" in msg           # 可用清单


def test_menu_hidden_commands():
    """黑名单/OTA/信道按 2026-10-06 约定不测试，标记 menu_hidden。"""
    hidden = {k for k, s in CATALOG.items() if s.menu_hidden}
    assert hidden == {"add_blacklist", "del_blacklist", "ota_upgrade", "wifi_channel"}


def test_group_protocol_covers_all_topic_profiles():
    """每个 Topic 族都必须有指令协议映射（zxw 曾漏配导致 KeyError 崩溃）。"""
    from mqtt_debug import GROUP_PROTOCOL

    missing = set(TOPIC_PROFILES) - set(GROUP_PROTOCOL)
    assert not missing, f"GROUP_PROTOCOL 缺少 Topic 族: {missing}"
    # zxw / zxw1 都是中兴微族，协议应为 zte
    assert GROUP_PROTOCOL.get("zxw") == "zte"
    assert GROUP_PROTOCOL.get("zxw1") == "zte"


# --------------------------------------- WiFi 账号/密码校验（2026-10-06 现场报错修复）
def test_wifi_ssid_pwd_zte_format():
    """中兴微 ssid_pwd 必须是 {"ssid_pwd":"账号:密码"}；两种输入形态等价。"""
    p1 = build_command("zte", "wifi_2g", ("1111", "12345678")).payload
    p2 = build_command("zte", "wifi_2g", ("1111:12345678",)).payload
    assert p1 == p2 == '{"ssid_pwd":"1111:12345678"}'
    # 5G 同格式
    assert build_command("zte", "wifi_5g", ("1111:12345678",)).payload == '{"ssid_pwd":"1111:12345678"}'


def test_wifi_unisoc_two_params():
    """展锐/ASR 拆成 hotspot_name / hotspot_password；冒号单参数自动拆。"""
    params = build_command("unisoc", "wifi_2g", ("1111:12345678",)).obj["cmds"][0]["cmd_params"]
    assert params["hotspot_name"] == "1111"
    assert params["hotspot_password"] == "12345678"
    params5 = build_command("unisoc", "wifi_5g", ("1111", "12345678")).obj["cmds"][0]["cmd_params"]
    assert params5["hotspot_name"] == "1111"
    assert params5["hotspot_password"] == "12345678"


def test_wifi_password_length_validation():
    """密码必须 8~63 位：7 位拒、64 位拒、8/63 位过。"""
    with pytest.raises(CommandError, match="8~63"):
        build_command("zte", "wifi_2g", ("1111", "1234567"))
    with pytest.raises(CommandError, match="8~63"):
        build_command("zte", "wifi_2g", ("1111", "x" * 64))
    assert build_command("zte", "wifi_2g", ("1111", "x" * 63)).payload
    assert build_command("zte", "wifi_2g", ("1111", "12345678")).payload


def test_wifi_single_arg_without_colon_rejected():
    """现场报错还原：只发密码 123456 不带账号 → 明确报格式错，不再静默下发。"""
    with pytest.raises(CommandError, match="账号:密码"):
        build_command("zte", "wifi_2g", ("123456",))


def test_wifi_ssid_rules():
    """账号最长 32 位、不含中文。"""
    with pytest.raises(CommandError, match="32 位"):
        build_command("zte", "wifi_5g", ("s" * 33, "12345678"))
    with pytest.raises(CommandError, match="中文"):
        build_command("zte", "wifi_5g", ("中文账号", "12345678"))


# ------------------------- 交互菜单序号选择 + 自动执行全部（2026-10-07） -------------------------
def test_command_menu_keys_order_and_visibility():
    """菜单按推荐执行顺序展示；隐藏指令不列出；恢复出厂倒数第二、关机最后。"""
    from mqtt_debug import command_menu_keys

    keys = command_menu_keys()
    assert keys[0] == "uplink_speed"
    assert keys[-2:] == ["reset", "power_off"]          # 倒数第二/最后
    assert "add_blacklist" not in keys                   # 约定不测试的不列出
    assert "ota_upgrade" not in keys and "wifi_channel" not in keys
    assert len(keys) == len(set(keys))                   # 无重复
    assert set(keys) <= set(CATALOG)


def test_resolve_command_choice_numbers():
    """序号单选 / 多选 / 全部 / 取消 / 无效 各分支。"""
    from mqtt_debug import command_menu_keys, resolve_command_choice

    keys = command_menu_keys()
    # 单选：5 号是 wifi_2g（顺序表第 5 个）
    assert resolve_command_choice("5", keys) == (["wifi_2g"], "")
    # 多选：逗号 / 空格分隔，按输入顺序，自动去重
    picked, err = resolve_command_choice("1,3", keys)
    assert err == "" and picked == ["uplink_speed", "sim_switch"]
    picked, _ = resolve_command_choice("3 1 3", keys)
    assert picked == ["sim_switch", "uplink_speed"]
    # 全部：0 / a / all / 全部
    for token in ("0", "a", "all", "全部"):
        picked, err = resolve_command_choice(token, keys)
        assert err == "" and picked == keys
    # 取消：空输入
    assert resolve_command_choice("", keys) == (None, "")
    assert resolve_command_choice("   ", keys) == (None, "")
    # 直接输 key 也兼容
    assert resolve_command_choice("wifi_2g", keys) == (["wifi_2g"], "")
    # 无效：超范围 / 乱输入，返回空列表 + 错误提示
    picked, err = resolve_command_choice("99", keys)
    assert picked == [] and "无效序号" in err
    picked, err = resolve_command_choice("1,x", keys)
    assert picked == [] and "x" in err


def test_run_commands_batch_dry_run_summary(capsys):
    """批量执行（dry-run，不触网）：逐条完成 + 末尾汇总判定。"""
    from types import SimpleNamespace

    from mqtt_debug import run_commands_batch

    common = SimpleNamespace(env="test", group="dl_yc", sn="910260703003091",
                             protocol="zte", dry_run=True, yes=True, verify=False,
                             verify_field=None, expect=None,
                             ack_timeout=30, report_timeout=120)
    run_commands_batch(["uplink_speed", "downlink_speed", "wifi_2g"], common)
    out = capsys.readouterr().out
    assert "批量执行 [1/3]：上行限速" in out
    assert "批量执行 [3/3]" in out
    assert "批量执行汇总（共 3 条）" in out
    assert "✅ 全部下发完成" in out
    # dry-run 下 wifi_2g 用默认参数也应通过校验并拼成 账号:密码
    assert '{"ssid_pwd":"QA_2G:REPLACE_ME_123"}' in out


def test_run_commands_batch_marks_not_applicable(capsys):
    """批量执行中单条不适用（unisoc 无休眠 flag 指令）不中断批次，汇总标记 ⛔。"""
    from types import SimpleNamespace

    from mqtt_debug import run_commands_batch

    common = SimpleNamespace(env="test", group="hs", sn="866977079989309",
                             protocol="unisoc", dry_run=True, yes=True, verify=False,
                             verify_field=None, expect=None,
                             ack_timeout=30, report_timeout=120)
    run_commands_batch(["wifi_sleep_flag", "reboot"], common)
    out = capsys.readouterr().out
    assert "⛔ 不适用/参数错误" in out          # wifi_sleep_flag 在 unisoc 下不适用
    assert "❌ 1/2 条未成功" in out


def test_expect_from_payload_never_indexes_empty_args():
    """批量/默认参数（args=[]）下期望值从 payload 反推，不再对空元组 a[0] 越界。

    这是 2026-10-07 现场报错（VERIFY_RULES lambda 取 a[0] 的 IndexError）的回归测试。
    """
    from mqtt_debug import _expect_from_payload

    # 中兴微：默认参数渲染的 payload，期望值应为账号/数值本身
    assert _expect_from_payload(build_command("zte", "wifi_2g", None), "ssid") == "QA_2G"
    assert _expect_from_payload(build_command("zte", "uplink_speed", None), "speed_limit_up") == "1024"
    assert _expect_from_payload(build_command("zte", "downlink_speed", None), "speed_limit_down") == "2048"
    assert _expect_from_payload(build_command("zte", "sim_switch", None), "mainSim") == "2"
    assert _expect_from_payload(build_command("zte", "wifi_sleep_time", None), "wifi_sleep_time") == "30"
    # 展锐/ASR：cmds 数组结构，期望值从 cmd_params 取
    assert _expect_from_payload(build_command("unisoc", "wifi_2g", None), "ssid") == "QA_2G"
    assert _expect_from_payload(build_command("unisoc", "uplink_speed", None), "speed_limit_up") == "1024"
    assert _expect_from_payload(build_command("unisoc", "sim_switch", None), "mainSim") == "2"
    # 无参数指令（reboot/recovery/power_off）无观测数值，返回空串（不再崩溃）
    assert _expect_from_payload(build_command("zte", "reboot", None), "x") == ""
    assert _expect_from_payload(build_command("unisoc", "power_off", None), "x") == ""
