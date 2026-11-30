# 交付说明：MQTT 调试工具 + test 环境全链路打通

> 日期：2026-09-10 · 目标设备：达诺 030E / 中兴微 / SN `910260703002024` · 环境：test（`47.92.101.33:1883`，无鉴权）

## 一、本次目标

在 test 环境把四件事全部跑通并留下可复用工具：

1. MQTT 环境调试（连通性、QOS、订阅授权）
2. 上报 Topic 调试 + 打印设备回传报文
3. 指令下发 + **验证是否真的生效**（不只看回执）
4. 长时间监测流量字段（`card1_daily_flow` 等）的异常值，**有日志、有最终结论**

## 二、交付物

| 文件 | 说明 |
|---|---|
| `mqtt_debug.py` | **新增**，单文件调试工具，5 个子命令 + 交互菜单 |
| `core/topic_builder.py` | 新增 `dl_sn` Topic 族（test 环境真实前缀） |
| `core/mqtt_client.py` | 修重复投递 bug；暴露 `dup`/`retain`；新增 `unmatched()` 诊断 |
| `core/command_builder.py` | 参数数值/字符串按协议区分；参数数量容错；修正回执 cmd 名 |
| `config/env.yaml` | test 环境 host 改为 `47.92.101.33` 直连 |
| `config/devices.yaml` | 新增 `danuo_030e_test`（SN 910260703002024，`topic_group: dl_sn`） |
| `tests/test_flow_monitor.py` | **新增** 12 条，流量异常规则回归 |
| `tests/test_mqtt_client_buffer.py` | **新增** 8 条，消息投递语义回归 |
| `tests/test_offline.py` | 扩充至 26 条（参数类型、回执名、int result） |
| `README.md` | 新增第 9 章调试工具、第 10 章 test 环境实测纪要 |

## 三、实跑结果（全部真机验证）

### 3.1 环境调试 ✅
TCP 54ms / CONNACK 80ms / QOS0·1·2 环回收发全通 /
订阅 `$share/group95734/dl/sn/device/out/910260703002024` 授予 QOS2。

### 3.2 上报接收与校验 ✅
- 周期 **62s**，字段校验 **0 硬错误**
- 去重统计准确：2 条 / 0 重复 / 平均间隔 62.2s

### 3.3 指令下发 + 生效验证 ✅

| 指令 | 下发 payload | 回执 | 生效验证 |
|---|---|---|---|
| 上行限速 | `{"speed_uplink":1024}` | `{"cmd":"speed_limit","result":1}` | `speed_limit_up` 0→**1024** ✅ |
| 上行限速还原 | `{"speed_uplink":0}` | `result=1` | 1024→**0** ✅ |
| 休眠时间 | `{"wifi_sleep_time":"30"}` | `result=1` | `wifi_sleep_time` -1→**30** ✅ |
| 休眠时间还原 | `{"wifi_sleep_time":"-1"}` | `result=1` | 已还原 ✅ |

> 验证方法：取基线上报 → 下发 → 等回执 → **等下一次上报比对字段值**。
> 高危指令（reboot/reset/power_off/OTA）默认拦截，需 `--yes`。

### 3.4 流量异常监测 ✅
真实抓到异常：`card1_daily_flow` 在 17:21:38 由 2 回退到 1（非 00:00~00:05 清零时点）
→ 打 `WARNING` 日志 + 最终结论输出 `RESET_DAILY 1 条` + 异常明细 + 判定「❌ 存在流量异常」。

## 四、修掉的两个真 bug（都有回归单测）

1. **消息重复投递**：`_on_message` 把同一条报文同时写进历史缓冲 `_all` 和订阅队列，
   而 `wait_for_message` 先消费 `_all` 再消费队列 → 同一条被返回两次（上报条数翻倍、平均间隔 0.0s）。
   现改为「只从队列投递，`_all` 仅作历史诊断」，被谓词过滤的报文进 `_pending` 暂存不丢。

2. **指令参数类型丢失**：规范里 `{"speed_uplink":%s}`（不带引号=数值）与
   `{"simSwitch":"%s"}`（带引号=字符串）是有区别的，早期版本全部输出成字符串。
   现按 `arg_types` 区分，并支持「模板无占位符时忽略多余参数」「只给一个 `账号:密码` 自动拆分」。

## 五、需要你确认的 3 件事

1. **上报 QOS**：规范要求 QOS2，实测送达 **QOS0**（订阅端授予的是 QOS2，即发布端用了 QOS0）。
   如果是设备固件或 EMQX 桥接降级，需与固件侧确认是否要修。
2. **Topic 前缀**：test 环境真实前缀是 `dl/sn/`（不是 `dl/yc/`）。staging/prod 是否也如此？
   我已把 `dl_sn` 作为独立族加入，两者可共存。
3. **字段命名**：固件用 `dayFlow`/`monthFlow`/`flow`，与规范的 `card1_daily_flow` 系列不一致。
   我已在监测字段里同时覆盖两套命名，但**上报校验的字段清单**需要你确认以哪套为准。

## 六、怎么用

```bash
# 1) 环境调试
python mqtt_debug.py env --env test --group dl_sn --sn 910260703002024

# 2) 看设备上报（实时打印 payload + 校验）
python mqtt_debug.py watch --env test --group dl_sn --sn 910260703002024 --duration 150 --with-result

# 3) 下发并验证生效（自动等下一次上报比对字段）
python mqtt_debug.py send --env test --group dl_sn --sn 910260703002024 \
       --cmd uplink_speed --args 1024

# 4) 流量长时间监测
python mqtt_debug.py monitor --env test --group dl_sn --sn 910260703002024 --duration 600

# 不带参数 = 交互菜单
python mqtt_debug.py
```

离线自检（不连 broker）：`pytest -m offline` → **46 条全绿**。
