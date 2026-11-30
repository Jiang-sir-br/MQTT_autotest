# 随身 WiFi 设备 MQTT 自动化测试项目

基于 Python + pytest + paho-mqtt 的 MQTT 协议自动化测试框架，覆盖**上报检测、指令下发、回执校验、端到端场景**，
配置驱动、支持多厂商 / 多芯片 / 多协议，输出 pytest HTML 报告。

---

## 1. 设计说明

### 1.1 模块职责

| 模块 | 职责 |
|---|---|
| `core/config_loader.py` | 解析 `config/env.yaml`（环境）与 `config/devices.yaml`（设备清单），按厂商/芯片自动推断 `protocol`、`topic_group`、`identity_type` |
| `core/topic_builder.py` | Topic 映射表 + 构建器。输入「厂商/芯片 + SN/IMEI」，输出 上报/回执/下发 三个 Topic 与对应 QOS |
| `core/command_builder.py` | 指令目录（15 条）。按协议生成中兴微单层 JSON 或展锐/ASR `cmds` 数组；协议为 `null` 的指令标记「不适用」 |
| `core/validator.py` | 上报字段校验（43 个必检字段 + 正则/范围/枚举/JSON 数组）与回执校验（cmd/result/timeStamp） |
| `core/mqtt_client.py` | paho 封装：连接、共享订阅、发布、消息缓冲与条件等待；paho 1.x/2.x 双兼容 |
| `core/logger.py` | 控制台 + 文件双通道日志，统一 `mqtt_auto.*` 命名空间 |
| `tests/conftest.py` | CLI 参数、`device` 参数化、连接/订阅 fixture、上报缓存、危险指令开关 |
| `tests/test_report.py` | 上报检测（9 条用例） |
| `tests/test_command.py` | 指令下发 + 回执校验（15 条指令 × 2 类用例） |
| `tests/test_e2e.py` | 端到端场景：改 WiFi / 限速 / 切卡 / 上报间隔 |
| `tests/test_offline.py` | 纯离线单测，验证 Topic、指令、校验三大模块自身正确性（无设备也能跑） |

### 1.2 数据流

```
           ┌──────────────── config/env.yaml ────────────────┐
           │  host / port / 鉴权 / client_id 前缀 / 超时      │
           └──────────────────────┬──────────────────────────┘
                                  │
  config/devices.yaml             ▼
  ┌────────────────────┐   ┌──────────────┐    ┌──────────────────┐
  │ vendor / chip / SN │──▶│ config_loader│───▶│ DeviceConfig      │
  │ imei / enabled     │   │  自动推断     │    │ protocol/group/id │
  └────────────────────┘   └──────────────┘    └────────┬─────────┘
                                                        │
                ┌───────────────────────────────────────┼─────────────────────────────┐
                ▼                                       ▼                             ▼
      ┌──────────────────┐                   ┌────────────────────┐        ┌──────────────────┐
      │  topic_builder   │                   │  command_builder   │        │  mqtt_client     │
      │ report/result/in │                   │ zte / unisoc JSON  │        │ 共享订阅 + 发布   │
      └────────┬─────────┘                   └─────────┬──────────┘        └────────┬─────────┘
               │ 订阅(QOS2 上报 / QOS1 回执)              │ 下发(QOS1)                 │
               └───────────────────────────▶ EMQX ◀──────┴──────────────────────────┘
                                              │
                        上报 JSON ◀────────────┤────────────▶ 回执 JSON
                              ▼                              ▼
                     ┌────────────────────────────────────────────┐
                     │  validator：字段/格式/范围/枚举 + 回执成功判定 │
                     └────────────────────┬───────────────────────┘
                                          ▼
                                  pytest 断言 + HTML 报告
```

### 1.3 关键设计决策

| 决策 | 说明 |
|---|---|
| **共享订阅组号自动生成** | `$share/group{N}/{topic}`，`{N}` 由客户端内计数器递增；`share_group_start=null` 时用随机起点，避免多机并发跑时组号冲突（规范要求每个订阅组号必须不同） |
| **消息双缓冲** | 所有消息同时进 `_all` 环形缓冲 + 每个订阅过滤器的独立队列；`wait_for_message` 先查历史再阻塞等待，杜绝「回执先于等待到达」的竞态丢包 |
| **模板不带引号** | 指令模板统一写 `%s`（如 `{"simSwitch":%s}`），参数统一由 `json.dumps` 序列化后填入，避免协议文档中 `{"simSwitch":"%s"}` 这种已带引号模板产生双引号 bug。**最终输出与协议字面量完全一致** |
| **`null` 指令降级为 skip** | 展锐/ASR 的设备休眠、黑名单、OTA、信道在协议中为 `null`，构建时返回 `applicable=False`，用例层 `pytest.skip` 标记「不适用」，不判失败 |
| **回执三级模式** | `required`（必须等）/ `none`（reboot、reset 等无回执，仅记录）/ `best_effort`（关机，超时只告警） |
| **危险指令安全闸** | `reset / reboot / power_off / ota_upgrade` 标记 `dangerous`；生产环境（`dangerous: true`）默认跳过，需显式 `--allow-dangerous` |
| **上报跨用例复用** | 上报周期 60s，同一设备的首条上报缓存到 session，后续用例直接复用，避免 N 个用例等 N 分钟 |
| **`normalize_leading_slash`** | `/hs/...`、`/tc/...` 这类带前导斜杠的 Topic 拼共享订阅后会出现 `$share/group1//hs/...`；若 EMQX 解析异常，在 `env.yaml` 置为 `true` 自动规整 |
| **paho 1.x / 2.x 兼容** | 自动探测 `CallbackAPIVersion`，回调统一用 `*extra` 接收可变尾参 |

---

## 2. 项目文件树

```
MQTT自动化测试/
├── requirements.txt
├── pytest.ini
├── conftest.py                   # 根目录：注册 --env/--device/--vendor 等命令行参数
├── run.py                        # 一键运行（自动附加 HTML 报告参数）
├── sniffer.py                    # 只读报文嗅探器，排查"收不到上报"
├── mqtt_debug.py                 # 交互式调试工具（环境/上报/下发/流量监测）
├── README.md
├── config/
│   ├── env.yaml                  # 三套环境（test / stag / prod）
│   └── devices.yaml              # 多厂商多芯片设备清单
├── core/
│   ├── __init__.py
│   ├── config_loader.py
│   ├── logger.py
│   ├── mqtt_client.py
│   ├── topic_builder.py
│   ├── command_builder.py
│   └── validator.py
├── tests/
│   ├── __init__.py
│   ├── conftest.py               # CLI 参数 + fixture + 设备参数化
│   ├── test_report.py            # 上报检测
│   ├── test_command.py           # 指令下发与回执
│   ├── test_e2e.py               # 端到端场景
│   ├── test_flow_monitor.py      # 流量异常检测规则（离线）
│   ├── test_mqtt_client_buffer.py# 消息缓冲/投递语义（离线）
│   └── test_offline.py           # 离线单测（无需 broker）
├── logs/                         # 运行日志（自动生成）
└── reports/                      # HTML 报告（自动生成）
```

---

## 3. 安装

```bash
pip install -r requirements.txt
```

---

## 4. 配置

### 4.1 `config/env.yaml`

三套环境已预置：

| 环境 | 地址 | 鉴权 |
|---|---|---|
| `test` | `test.boorgeelcloud.com:1883` | 无 |
| `stag` | `stag.boorgeelcloud.com:1883` | 无 |
| `prod` | `mqtt.boorgeelcloud.com:1883` | 见 `config/env.yaml`（账号密码已脱敏为占位符） |

`prod` 的 `dangerous: true`，会拦截高危指令。

### 4.2 `config/devices.yaml`

```yaml
devices:
  - id: yunka_zte_001
    vendor: 云卡          # 云卡/达诺/启瑞/拓昌/黑石/几米/大塔
    chip: 中兴微          # 中兴微 / ASR / 展锐 / 云卡(拓昌云卡)
    sn: "SN1234567890"
    imei: "867293051234567"
    enabled: true         # false 的设备不参与测试
```

自动推断规则（可在 yaml 里显式覆盖 `protocol` / `topic_group` / `identity_type`）：

| 厂商 + 芯片 | topic_group | 协议 | `#` 取 |
|---|---|---|---|
| 云卡 / 达诺 / 启瑞 + 中兴微 | `dl_yc` | zte | SN |
| 拓昌 + 云卡 | `tc_yc` | zte | SN |
| 黑石 / 几米 + ASR | `hs` | unisoc | IMEI |
| 大塔 + ASR | `dt` | unisoc | IMEI |
| 达诺 + ASR | `dt` | unisoc | IMEI |
| 拓昌 + 展锐 | `tc` | unisoc | SN |

---

## 5. 运行

```bash
# 1) 离线自检（不连 broker，验证框架自身）——推荐先跑这个
pytest -m offline

# 2) 默认环境（test）+ 全部 enabled 设备 + HTML 报告
python run.py

# 3) 等价的原生命令
pytest tests --html=reports/report.html --self-contained-html

# 4) 指定环境 / 设备 / 厂商 / 协议
pytest --env stag --device yunka_zte_001
pytest --vendor 云卡,拓昌 --protocol zte
pytest --env prod -m "not e2e"            # 生产环境只跑只读类用例

# 5) 只跑某一类
pytest -m report
pytest -m command
pytest -m e2e
pytest -m "report and not e2e"

# 6) 超时与安全
pytest --report-timeout 120 --ack-timeout 40
pytest --env prod --allow-dangerous        # 放开高危指令
pytest --run-slow                          # 执行上报间隔观测用例

# 7) 单条指令调试
pytest -m command -k "wifi_2g"
```

报告输出：`reports/report_<时间戳>.html`（单文件自包含，可直接双击打开或发给同事）。
日志输出：`logs/run_<时间戳>.log`，记录每条 topic / payload / 校验结果。

---

## 6. 用例清单

### `test_report.py`（上报检测）
| 用例 | 校验点 |
|---|---|
| `test_report_received` | 共享订阅能收到上报，topic 结尾与 SN/IMEI 一致 |
| `test_report_is_json_object` | 上报是 JSON 对象 |
| `test_report_required_fields` | 43 个必检字段存在且为字符串 |
| `test_report_format_rules` | `currentTime` 14 位、mac 地址格式 |
| `test_report_range_and_enum` | capacity 0~100、connected_num 0~8、wifiStatus 0/1/2、mainSim 1~4 |
| `test_report_connected_info` | `connected_info` 解析为 JSON 数组 |
| `test_report_identity_matches` | 上报 sn/imei 与配置一致 |
| `test_report_full_validation` | 全量校验汇总（硬错误 0） |
| `test_report_no_empty_required` | 空串统计（软性） |

### `test_command.py`
* `test_command_payload_buildable`：15 条指令按协议生成合法 JSON
* `test_command_roundtrip`：下发 → 等回执 → 校验 result=1
* `test_command_receipt_field_format`：回执字段格式专项（cmd / result 0-1 / timeStamp 14 位）

### `test_e2e.py`
* 改 WiFi 名称 → 上报 `ssid` 生效
* 下行限速 → 上报 `speed_limit_down` 生效
* 切卡 → 上报 `mainSim` 生效
* （slow）两次上报间隔 ≈ 60s

---

## 7. 生产环境实操示范（达诺 030E / 中兴微 / SN=910260703003768）

### 步骤 1：登记设备

编辑 `config/devices.yaml`（已预置，确认这几项即可）：

```yaml
- id: danuo_030e_001
  vendor: 达诺
  chip: 中兴微          # → 自动推断 topic_group=dl_yc, protocol=zte
  sn: "910260703003768"
  enabled: true
  report_timeout: 120   # 上报周期 60s，等 2 个周期
  ack_timeout: 40
```

推断结果：`上报 dl/yc/device/out/910260703003768 (QOS2)`、
`回执 dl/yc/device/result/910260703003768 (QOS1)`、
`下发 dl/yc/device/in/910260703003768 (QOS1)`。

### 步骤 2：先嗅探，确认设备在线（强烈建议）

```bash
python sniffer.py --env prod --topic "dl/yc/device/out/#" --duration 75 --match 910260703003768
```

看到 `[1] dl/yc/device/out/xxx` 说明在推数据；看到 `总计 0 条` 说明设备不在线或 SN 不对。

### 步骤 3：跑上报检测

```bash
python run.py -m report --env prod --device danuo_030e_001
# 或等价原生命令
pytest -m report --env prod --device danuo_030e_001 --html=reports/report.html --self-contained-html
```

产出：`reports/report_<时间戳>.html` + `logs/run_<时间戳>.log`。

### 步骤 4：看结果

| 报告里看到 | 含义 |
|---|---|
| 9 条全绿 | 上报字段完全合规 |
| `test_report_required_fields` 红 | 列出缺失/非字符串的字段，找固件确认 |
| `test_report_range_and_enum` 红 | capacity/connected_num/wifiStatus/mainSim 越界 |
| `test_report_received` 红 | 120s 内没收到上报，转第 8 节排查 |

> ⚠️ 生产环境 `-m command` 中的 reboot / reset / power_off / OTA 会被自动跳过，
> 需要执行时加 `--allow-dangerous`。**上报检测（-m report）是只读的，可放心跑。**

---

## 8. 排查工具 `sniffer.py`

只读嗅探器，用于回答"设备到底往哪儿发、发的啥"。

```bash
# 观察某个族的流量
python sniffer.py --env prod --topic "dl/yc/device/out/#" --duration 75

# 只关心某个 SN
python sniffer.py --env prod --topic "dl/yc/device/out/#" --duration 120 --match 910260703003768

# 一次扫多个族（逗号分隔）
python sniffer.py --env prod --topic "dl/yc/device/out/#,tc/yc/device/out/#,dt/device/out/#" --duration 70

# 导出在线设备清单（含 sn/imei/iccid），用于核对 SN
python sniffer.py --env prod --topic "dl/yc/device/out/#" --duration 75 --quiet \
                  --save reports/online_devices_prod.txt
```

常用参数：`--duration` 时长、`--match` 子串过滤、`--limit` 打印条数、`--top` 展示条数、
`--quiet` 关日志（大流量必开）、`--max-total` 提前结束保护、`--no-shared` 关闭共享订阅。

### 收不到上报的排查清单

1. **先确认设备真的在推** —— `sniffer.py --match <SN>`，这是唯一可信判据。
2. **SN 是否记错** —— 用 `--save` 导出在线清单，在里面搜你的号段。
   实测 prod 上在线 SN 形如 `910260703000xxx / 910260703001xxx`。
3. **环境是否搞错** —— `--env test` 和 `--env prod` 各扫一遍。
4. **Topic 族是否搞错** —— 达诺有两条线：中兴微走 `dl/yc`，ASR 走 `dt/device`（用 IMEI）。
5. **共享订阅前导斜杠** —— `/hs/...`、`/tc/...` 这类族会拼成 `$share/groupN//hs/...`，
   若该族一条都收不到，把 `env.yaml` 的 `normalize_leading_slash` 改 `true`。
6. **上报周期** —— 规范是开机上报 + 每分钟一次，实测部分设备更快；把 `report_timeout` 调到 120+。

---

## 9. 调试工具 `mqtt_debug.py`（推荐日常使用）

单文件、可直接运行。默认环境 `test`（无鉴权，随便折腾），用 `--env` 切换。

```bash
python mqtt_debug.py                                   # 不带参数 = 交互菜单
```

### 9.1 子命令一览

| 子命令 | 作用 | 典型命令 |
|---|---|---|
| `env` | MQTT 环境调试：DNS / TCP / CONNECT / QOS0·1·2 环回收发自测 / SUBACK 授予 QOS | `python mqtt_debug.py env --group dl_sn --sn <SN>` |
| `scan` | 扫描某个 Topic 族下有哪些设备在推数据 | `python mqtt_debug.py scan --group dl_sn` |
| `watch` | 订阅上报 Topic，实时打印设备回传 payload + 字段校验 + 重复/RETAIN 标记 | `python mqtt_debug.py watch --group dl_sn --sn <SN> --with-result` |
| `send` | 下发指令 → 等回执 → 等下一次上报**验证是否真的生效** | `python mqtt_debug.py send --group dl_sn --sn <SN> --cmd uplink_speed --args 1024` |
| `monitor` | 长时间监测流量字段，识别异常暴涨 / 异常清零 | `python mqtt_debug.py monitor --group dl_sn --sn <SN>` |

### 9.1.1 运行方式：一直跑，等你终止才出结果

`scan` / `watch` / `monitor` 的 `--duration` **默认是 `0`，即不限时**：

```bash
python mqtt_debug.py watch --group dl_sn --sn 910260703002024 --with-result
#   持续运行中（--duration 0 = 不限时）。随时按 Ctrl+C 停止并输出结果。

# 想看固定时长，显式给秒数（这时到点会自动退出并出结果）：
python mqtt_debug.py watch --group dl_sn --sn 910260703002024 --duration 300
```

按下 `Ctrl+C`（IDE 里点「停止 / 终止程序」等价）后，程序会**先把结果汇总打印出来再退出**：

```
[收到 Ctrl+C] 停止采集，正在汇总结果 ...

────────────────────────────────────  观察结果  ────────────────────────────────────
  运行时长                1842s（不限时，手动停止）
  收到条数                31
  去重后条数              31
  重复消息                0 条（DUP 标志 0 条）
  RETAIN 消息             0 条
  校验硬错误条数          0
  平均间隔(去重)          62.1s
  最小/最大间隔           61.8s / 63.4s
```

> **两个实现细节（踩过坑，勿改回去）**
>
> 1. **轮询间隔 = `POLL_TIMEOUT`（15s）**，不是 0.2s / 0.5s。上报周期本身是 60s，
>    高频空转只会拉高 CPU 并刷屏日志。队列有缓冲，不会因为等待变长而漏消息。
>    同时订阅「上报 + 回执」两个队列时降为 1s 分片轮询（没有 `select` 可用）。
> 2. **中断时不做线程 join**（`disconnect(wait=False)`）。在信号处理期间若二次
>    `Ctrl+C`，Windows 会直接杀掉进程（退出码 `0xC000013A`），未落盘的汇总结果
>    会整块丢失。因此中断路径只发 DISCONNECT 包、不 join 后台线程，
>    并强制 stdout **行缓冲**（`line_buffering=True`）保证结果即时输出。

### 9.2 `send`：怎么判断"指令真的生效了"

不做只看回执的假验证，而是**拿上报数据说话**：

```
[1/4] 取一条基线上报          -> 记录下发前 speed_limit_up = 0
[2/4] 下发指令                -> dl/sn/device/in/<SN>  {"speed_uplink":1024}
[3/4] 等待回执（QOS1）        -> result=1 成功 / result=0 失败 / 超时告警
[4/4] 等下一次上报，比对字段   -> speed_limit_up = 1024  ✅ 已生效
```

内置了指令 → 上报字段的映射（`VERIFY_RULES`），也可以手动指定：

```bash
# 手动指定验证字段
python mqtt_debug.py send --group dl_sn --sn <SN> --cmd wifi_channel --args 6 \
       --verify-field wifi_channel --expect 6

# 只生成 payload 不下发
python mqtt_debug.py send --group dl_sn --sn <SN> --cmd reboot --dry-run

# 跳过生效验证，仅下发+等回执
python mqtt_debug.py send --group dl_sn --sn <SN> --cmd reboot --no-verify
```

> ⚠️ `reboot` / `reset` / `power_off` / `ota_upgrade` 属高危指令，默认**拦截**，
> 确认执行要加 `--yes`。

### 9.3 `monitor`：流量字段异常检测 + Excel 导出

长时间跑，逐条比对 `card1_daily_flow` 等流量字段，命中规则即打 `WARNING` 日志
（`logs/`），并在**最终结论**里给出异常分类、异常明细和判定。

**连接模式：长连接。** `monitor` 不自动断开——`--duration` 被忽略，MQTT 连接
一直保持到你按 `Ctrl+C` 手动停止。这样适合挂机几天比对流量趋势，不会中途自己掉线。

**停止后自动导出 Excel**（`reports/flow_monitor_<时间戳>.xlsx`），两张表：

| 工作表 | 内容 |
|---|---|
| `流量明细` | 序号 / 上报设备时间 / 本地接收时间 / **SN** / **IMEI** / **ICCID** + 全部流量字段（`card1~4_daily_flow`、`card1~4_monthly_flow`、`dayFlow`、`monthFlow`、`flow`）+ 异常标记；**命中异常的整行标黄**，方便肉眼定位 |
| `异常明细` | 序号 / 时间 / SN / 异常类型 / 字段 / 描述 |

| 规则 | 含义（absolute 模式） | 含义（delta 模式） |
|---|---|---|
| `SPIKE` | 相邻上报增量 > `--max-delta`（默认 10MB） | 单分钟增量 > `--max-delta`（默认 10MB，按 KB 解释） |
| `WINDOW_SPIKE` | 窗口（默认 60s）内增量 > `--window-max`（默认 50MB） | 同左，按 KB |
| `RESET_DAILY` | 日流量在非 00:00~00:05 被清零/回退 | 日计数器在非跨日时被异常回退 |
| `RESET_MONTHLY` | 月流量在非月初 1 号 00:00~00:10 被清零/回退 | 月计数器在非跨月时被异常回退 |
| `NEG_DELTA` | — | 本分钟增量为负（计数器不应下降） |
| `INVALID` | 字段缺失或不是数字 | （delta 模式缺失字段不报，沿用上次值，避免计数器断档） |

#### 流量统计模式 `--flow-mode`（达诺云卡方案关键）

* **`absolute`**（默认）：上报值即「当日/当月累计流量」，直接比对相邻上报。
* **`delta`**：上报值是**每分钟增量（KB）**，由工具侧维护**累加计数器**。
  - `card1~4_daily_flow` / `dayFlow` 累加进**日计数器**；`card1~4_monthly_flow` / `monthFlow` 累加进**月计数器**。
  - 检测到设备时间**跨日 0:00 → 日计数器清零**；**跨月 1 号 0:00 → 月计数器清零**（符合规范，不报异常）。
  - 异常检测（SPIKE / RESET）作用在「累加后的有效值」上；阈值按 **KB** 解释。
  - `flow` 类字段由设备直接给绝对值，不累加。
* **`auto`**（默认）：按 SN 从 `config/devices.yaml` 的 `flow_mode` 自动推断——达诺设备已设 `delta`。

> 这是达诺云卡方案的核心语义：设备每分钟只上报「这一分钟用了多少 KB」，
> 真正的日/月累计是工具算出来的。例如一分钟上报 `card1_daily_flow=1024`、
> 下一分钟 `=1000`，计数器依次是 1024、2024，到次日 0 点归零。

```bash
# 达诺云卡：长连接挂机监测，Ctrl+C 后出结论 + 导出 Excel
# （auto 模式会按 devices.yaml 自动用 delta；也可显式 --flow-mode delta）
python mqtt_debug.py monitor --group dl_sn --sn 910260703002024

# 显式指定模式 / 调小阈值做告警演练
python mqtt_debug.py monitor --group dl_sn --sn 910260703002024 \
       --flow-mode delta --window 60 --max-delta 100 --window-max 200
```

**Excel `流量明细` 表**（delta 模式）：

| 列组 | 说明 |
|---|---|
| 基础列 | 序号 / 上报设备时间 / 本地接收时间 / **SN** / **IMEI** / **ICCID** |
| 本分钟总增量(KB) | 各日流量字段原始增量之和（设备每分钟多卡总流量） |
| `{field}_原始(KB)` | 设备 MQTT payload 里该字段的原始值；**与终端/设备侧一致** |
| `{field}_累计(KB)` | 工具按「每分钟增量」累加后的计数器；日字段次日 0 点、月字段次月 1 号 0 点清零 |
| 异常标记 | 命中异常时整行标黄 |

> 这样 `card1_daily_flow_原始(KB)` 直接对应设备上报的分钟增量，`card1_daily_flow_累计(KB)`
> 才是工具维护的日累计计数器，两边不会再对不上。

absolute 模式则保持原样：只显示各字段原始值。

监测字段同时覆盖**协议规范名**和**实测固件别名**：
`card1~4_daily_flow` / `card1~4_monthly_flow` / `dayFlow` / `monthFlow` / `flow`。

> 依赖 `openpyxl`（venv 已预装）。若环境缺包，monitor 会跳过 Excel 导出并提示，
> 不影响异常检测与结论打印。

### 9.4 输出落盘

* 全部日志：`logs/run_<时间戳>.log`
* 结论快照：`reports/debug_<子命令>_<时间戳>.txt`（可直接贴给同事/留档）

---

## 10. test 环境实测纪要（达诺 030E / 中兴微 / SN 910260703002024）

这部分是**真机实测结果**，不是纸面规范——现场调试时先看这里，能少走弯路。

### 10.1 实际生效的 Topic / QOS

| 项目 | 规范要求 | 实测 |
|---|---|---|
| 上报 Topic | `dl/yc/device/out/#` | **`dl/sn/device/out/<SN>`**（test 环境用 `dl/sn` 前缀） |
| 回执 Topic | `dl/yc/device/result/#` | `dl/sn/device/result/<SN>` ✅ 有回执 |
| 下发 Topic | `dl/yc/device/in/#` | `dl/sn/device/in/<SN>` ✅ 下发有效 |
| 上报 QOS | QOS2 | ⚠️ **实际送达 QOS0**（订阅授予 QOS2，但发布端用的是 QOS0） |
| 上报周期 | 60s | 62s 左右，稳定 |
| Broker 地址 | `test.boorgeelcloud.com` | ⚠️ 域名解析可能落到非预期节点，实测直连 **`47.92.101.33`** 才收得到 |

> 已在 `devices.yaml` 里为这台设备显式指定 `topic_group: dl_sn`。

### 10.2 实测字段与规范的差异

| 规范字段 | 实测情况 |
|---|---|
| `card1_daily_flow` 等 8 个流量字段 | 固件用别名 **`dayFlow` / `monthFlow` / `flow`**；`card1_daily_flow` 也在但数值小且会 1↔2 抖动 |
| `us` / `ds` / `speed_limit_up` / `speed_limit_down` | 是 **int**（`0`），不是字符串 |
| `tem` / `network_status` / `connected_info` / `max_connection` / `network_mode` / `card3~4_*` | **未上报** |
| `boot_time` | `2899`（秒数），不是 14 位时间戳 |
| 其他字段 | 多出 `dayFlow`/`flow`/`monthFlow`/`simNum`/`max_connect`/`nextRptTime`/`charge_status`/`disconn` |

对策：`devices.yaml` 给该设备开 `lenient_type: true` + `allow_missing: true`
（int 视同合法字符串；缺字段只告警不判失败）。想严格按协议卡就改回 `false`。

### 10.3 实测回执与指令

回执实际长这样，注意 **`result` 是整数**：

```json
{"cmd":"speed_limit","result":1,"timeStamp":"20260910173403"}
```

| 指令 | 下发 payload | 回执 cmd | 生效验证 |
|---|---|---|---|
| 上行限速 | `{"speed_uplink":1024}` | **`speed_limit`** ⚠️ 不是 `speed_uplink` | `speed_limit_up` 0→1024 ✅ |
| 下行限速 | `{"speed_downlink":0}` | `speed_limit`（与上行同名，无法区分方向） | — |
| 休眠时间 | `{"wifi_sleep_time":"30"}` | `wifi_sleep_time` | `wifi_sleep_time` -1→30 ✅ |
| 修改 WiFi 2.4G | `{"ssid_pwd":"账号:密码"}` | `ssid_pwd` | `ssid` |
| 切卡 | `{"simSwitch":"2"}` | `simSwitch` | `mainSim` |

> ⚠️ **协议原文的「引号」是有意义的**：`{"speed_uplink":%s}` 不带引号 → 数值；
> `{"simSwitch":"%s"}` 带引号 → 字符串。构建器已按此区分数值/字符串参数
> （`CommandSpec.zte_arg_types` / `unisoc_arg_types`）。
> 若某厂商固件反过来要求字符串，把对应指令的 `arg_types` 改成 `(ARG_STR,)` 即可。

### 10.4 实测发现的异常

* **`card1_daily_flow` 会回退**：17:21:38 从 2 掉回 1，且不在 00:00~00:05 清零时点 → `monitor` 报 `RESET_DAILY`。
* **回执会重复**：同一 `timeStamp` 的回执收到 2 条（上游设备/平台侧重复上报，非本工具问题）。
* 设备切换限速/休眠后，下一次上报即体现（约 60s 内），验证时把 `--report-timeout` 设 90 以上。

---

## 11. 常见问题

**Q：收不到上报？**
1. 确认设备在线且 SN/IMEI 与 `devices.yaml` 一致；
2. 确认 `identity_type` 推断正确（云卡用 SN，ASR/大塔用 IMEI）；
3. 把 `report_timeout` 调到 120（上报周期 60s）；
4. 若 Topic 以 `/` 开头（黑石、拓昌展锐），且共享订阅异常，把 `env.yaml` 的 `normalize_leading_slash` 改 `true`。

**Q：上报字段大量缺失 / 类型不是字符串？**
实测中兴微固件（达诺 030E 系列）与协议规范有出入：

| 现象 | 例子 |
|---|---|
| 数值字段发 int | `us=0`、`speed_limit_up=10240`、`card1_daily_flow=1349733` |
| 部分字段不上报 | `tem`、`card3/card4_*`、`network_status`、`connected_info`、`max_connection`、`network_mode` |
| `connected_list` 不是 JSON | `b2:45:ee:ca:b2:9a;`（分号分隔） |
| `boot_time` 不是 14 位 | `11877`（运行时长） |

在 `devices.yaml` 给对应设备打开兼容开关即可：

```yaml
lenient_type: true     # int/float 视同合法字符串
allow_missing: true    # 字段缺失只告警不判失败
```

要严格按协议规范卡，就把这两项设 `false`。两种模式的行为差异都有离线单测覆盖（`test_offline.py`）。

**Q：回执超时？**
`cmd` 名可能不匹配。中兴微用 JSON 键名（`simSwitch`、`ssid_pwd`），展锐用 `cmd_name`（`sim_switch`、`hotspot_modify`）。可在 `command_builder.py` 的 `zte_ack_name` / `unisoc_ack_name` 里按实际固件调整。

**Q：展锐上下行限速回执无法区分？**
两者 `cmd_name` 都是 `network_speed_limit`，协议层面无法区分方向；建议错开时间分别下发。
