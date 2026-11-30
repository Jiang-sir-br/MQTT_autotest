# mqtt_debug.py 使用说明（小白版）

这份文档写给**第一次用这个工具的人**。目标是：照着抄命令就能跑，不用先懂 MQTT。

---

## 0. 一句话说明

`mqtt_debug.py` 是一个"和设备对话"的小工具。它可以：

- 测试能不能连上设备的服务器（MQTT broker）；
- 看哪些设备在线（扫描）；
- 实时看设备上报了什么数据（观察）；
- 给设备发指令并看指令有没有生效（下发）；
- 长时间盯着流量数据，发现异常暴涨/清零，并导出成 Excel（监测）。

---

## 1. 怎么运行这个工具

### 1.1 你电脑里需要什么

- 已经装好 **Python 3**（这个文件夹里自带一个现成的 Python 环境，叫 `.venv`，不用你再装）。
- 你已经打开了一个**命令行窗口**，并且当前位置就在这个项目文件夹里（就是有 `mqtt_debug.py` 的这个文件夹）。

> 怎么确认当前位置对不对？在命令行里输入 `dir`（Windows）能看到 `mqtt_debug.py` 这个文件就对了。

### 1.2 运行命令的固定写法

所有命令都长这样：

```
.venv\Scripts\python.exe mqtt_debug.py <子命令> [各种参数]
```

- `.venv\Scripts\python.exe`：这是项目自带的 Python，用它来运行。
- `mqtt_debug.py`：要运行的程序文件。
- `<子命令>`：你想干的事（env / scan / watch / send / monitor 五选一）。
- `[各种参数]`：给这个事的额外设定（可选，不写就用默认值）。

> 如果你已经先输入过 `.venv\Scripts\activate` 激活了环境，那就可以把前面的 `.venv\Scripts\python.exe` 直接简化成 `python`。本说明为了保险，全程都写完整的 `.venv\Scripts\python.exe`。

### 1.3 举个例子（把命令跑起来看看有没有反应）

```
.venv\Scripts\python.exe mqtt_debug.py
```

不写任何子命令，会弹出一个**交互菜单**，让你用数字选择要干啥。新手不熟悉参数时可以用菜单。

**菜单里选环境**：按 `e` 可以随时切换测试/预发布/正式环境，之后所有操作都用选中的环境：

```
  e) 选择环境（当前: test）
  ...
  选择环境（编号或名字，回车保持 test）:
    1) prod   mqtt.boorgeelcloud.com:1883　⚠ 生产环境，指令下发需谨慎
    2) stag   stag.boorgeelcloud.com:1883
    3) test   47.92.101.33:1883　←默认
```

- 输入编号（1-3）或环境名（`prod`/`stag`/`test`）都行，直接回车保持不变；
- 选 `prod`（正式环境）会有红色⚠提醒：下发指令会影响真实设备，需谨慎；
- 环境列表自动从 `config/env.yaml` 读取，以后加环境菜单会自动更新。

---

## 2. 三个你必须知道的概念

### 2.1 子命令（你想干哪件事）

| 子命令 | 干啥用 | 什么时候用 |
|---|---|---|
| `env` | 测网络/服务器连通性 | 怀疑连不上、收不到数据时先测这个 |
| `scan` | 扫描某个频道下哪些设备在发数据 | 想知道"有没有设备在线" |
| `watch` | 盯着一台设备，实时显示它上报的数据 | 想看某台设备现在传了什么 |
| `send` | 给设备发一条指令，并验证是否生效 | 想远程改设备设置（限速、改 WiFi 等） |
| `monitor` | 长时间盯着流量数据，发现异常并导出 Excel | 排查流量暴涨/清零问题 |

### 2.2 Topic 族（`--group`，可以理解为"频道分类"）

设备上报数据走不同的"频道"。不同厂商/芯片用的频道名不一样。常用的有：

| `--group` 值 | 通常用于 |
|---|---|
| `dl_yc` | 云卡/达诺/启瑞 + 中兴微（规范默认） |
| `dl_sn` | 达诺 030E 在 **test 测试环境**实测用的就是这个（重点！） |
| `tc_yc` | 拓昌 + 云卡 |
| `tc` | 拓昌 + 展锐 |
| `dt` | 大塔/达诺 + ASR |
| `hs` | 黑石/几米 + ASR（用 IMEI 定位） |
| `hs_yc` | 几米**云卡**（用 SN 定位，指令走展锐/ASR） |
| `zxw` | 中兴微（非云卡直连，用 IMEI 定位，topic 为 `zxw/out|result|in/#`） |
| `zxw1` | 中兴微（直连，用 IMEI 定位，topic 为 `zxw/device/out|result|in/#`） |

> 不确定的话，先用 `scan` 或 `sniffer.py` 探一下到底设备在哪个频道。你这台达诺 030E 在测试环境一般用 `dl_sn`。

### 2.3 设备号（`--sn`，设备的身份证）

`--sn` 就是设备的序列号（也可能是 IMEI 号）。比如：

```
--sn 910260703002024
```

不写或写错，就收不到这台设备的数据。

---

## 3. 公共参数（每个子命令都能用）

| 参数 | 必填 | 默认值 | 代表什么 | 举例 |
|---|---|---|---|---|
| `--env` | 否 | `test` | 选哪套服务器环境：`test` 测试 / `stag` 预发布 / `prod` 生产 | `--env prod` |
| `--group` | 看子命令 | `dl_yc`（部分子命令必填） | Topic 族/频道分类，见上面 2.2 | `--group dl_sn` |
| `--sn` | 看子命令 | 无 | 设备序列号/IMEI | `--sn 910260703002024` |

> `--env` 写在子命令前面后面都行，例如 `python mqtt_debug.py --env test monitor ...` 和 `python mqtt_debug.py monitor --env test ...` 都合法。

---

## 4. 子命令逐个详解

下面每个子命令都列出**它自己的参数**，包含：必填/默认值/意思/例子。

---

### 4.1 `env` —— 测试连通性

**作用**：检查你的电脑能不能连上 MQTT 服务器（DNS、TCP、登录、收发包、订阅是否成功）。排查"收不到数据"的第一步。

**完整参数表：**

| 参数 | 必填 | 默认值 | 代表什么 | 举例 |
|---|---|---|---|---|
| `--env` | 否 | `test` | 选环境 | `--env test` |
| `--group` | 否 | 无 | 顺便订阅这个频道，确认能收到 | `--group dl_sn` |
| `--sn` | 否 | 无 | 顺便指定设备号 | `--sn 910260703002024` |
| `--check-command` | 否 | 不开启 | 加上它 = 额外订阅"下发通道"，能收到平台发给设备的指令副本（**生产环境慎用**） | `--check-command` |

> 这是一个"开关型参数"：写了就开启，不写就不开，后面**不用跟值**。

**例子：**

```
.venv\Scripts\python.exe mqtt_debug.py env --group dl_sn
```

```
.venv\Scripts\python.exe mqtt_debug.py env --env test --group dl_sn --sn 910260703002024
```

---

### 4.2 `scan` —— 扫描在线设备

**作用**：盯着某个频道，看有哪些设备在往里发数据。用来确认"设备到底在不在线上、在哪个频道"。

**完整参数表：**

| 参数 | 必填 | 默认值 | 代表什么 | 举例 |
|---|---|---|---|---|
| `--env` | 否 | `test` | 选环境 | `--env test` |
| `--group` | 否 | `dl_yc` | 要扫描的频道（多个用逗号分隔） | `--group dl_sn` 或 `--group dl_sn,dl_yc` |
| `--duration` | 否 | `0` | 扫描多少秒。`0` = 不限时，一直扫到按 `Ctrl+C` 才停并出结果；写正数（如 `300`）则到时间自动停 | `--duration 120` |
| `--qos` | 否 | `1` | 订阅的服务质量等级（0/1/2），一般不用改 | `--qos 1` |
| `--top` | 否 | `30` | 结果里最多列出多少台设备 | `--top 50` |

**例子：**

```
.venv\Scripts\python.exe mqtt_debug.py scan --group dl_sn
```

```
.venv\Scripts\python.exe mqtt_debug.py scan --group dl_sn --duration 120
```

> 一直扫的时候，按 `Ctrl+C`（或 IDE 里的"停止"按钮）就会停下来并汇总"扫到了哪些设备"。

---

### 4.3 `watch` —— 实时观察一台设备

**作用**：订阅某台设备的上报频道，把它每次上报的数据实时打印出来。最简单直观的"看设备在传什么"。**它还会自动看护身份/时间字段**：一旦发现 IMEI 变化、ICCID 变化（非切卡时）、设备时间回退/停滞，立刻打印 `⚠ [字段/流量异常]` 提示。超过 **100 秒**没收到任何上报时，还会打印 `⚠ 已 100s 没有收到设备上报，请检查设备是否在线`（每满 100s 提醒一次，收到上报后自动重新计时）。

**完整参数表：**

| 参数 | 必填 | 默认值 | 代表什么 | 举例 |
|---|---|---|---|---|
| `--env` | 否 | `test` | 选环境 | `--env test` |
| `--group` | 否 | `dl_yc` | 频道 | `--group dl_sn` |
| `--sn` | **是** | 无 | 设备号（必填，不填会报错） | `--sn 910260703002024` |
| `--duration` | 否 | `0` | 观察多少秒。`0`=不限时，按 `Ctrl+C` 停并出汇总 | `--duration 300` |
| `--with-result` | 否 | 不开启 | 加上它 = 同时订阅"回执频道"，能看到设备对指令的应答 | `--with-result` |
| `--raw` | 否 | 不开启 | 加上它 = 只做打印、**跳过字段/流量看护和 Excel 收集**。展示格式不变：只要上报是 JSON，仍然缩进 JSON 展示（见下方说明） | `--raw` |
| `--dup-window` | 否 | `5.0` | 判定"重复消息"的时间窗口（秒）：同一份数据在这个时间内又来一次，算重复 | `--dup-window 10` |
| `--vendor` | 否 | 空 | 厂商名（如 `拓昌`/`达诺`/`启瑞`）。**仅用于多 IMEI 判定**（拓昌类双 IMEI）；**流量上报方式请用 `--flow-mode` 或 `devices.yaml` 指定**，不再按厂商名推断 | `--vendor 拓昌` |
| `--multi-imei` | 否 | 不开启 | 设备上报**两个 IMEI**（如拓昌类）时加上；不加以单 IMEI 看护 | `--multi-imei` |
| `--daily-max-gb` | 否 | `3000` | absolute（累计上报）模式：日累计流量上限（GB），超过报 `MAX_DAILY` | `--daily-max-gb 3000` |
| `--monthly-max-gb` | 否 | `3000` | absolute（累计上报）模式：月累计流量上限（GB），超过报 `MAX_MONTHLY` | `--monthly-max-gb 3000` |
| `--time-gap` | 否 | `90` | currentTime 上报间隔异常阈值（秒）。正常约 60s 一报，超过就报 `上报间隔异常`。**客户端自动重连造成的空档不算设备异常**（见 9. 自动重连） | `--time-gap 90` |
| `--reconnect-interval` | 否 | 跟随 env.yaml（默认 1200） | MQTT 自动重连间隔（秒）。`0` = 只保留掉线自愈、不做定时重连（见 9. 自动重连） | `--reconnect-interval 0` |
| `--reset-on-reconnect` | 否 | 不开启 | 每次自动重连把 delta 累计计数器清零、从 0 重新累计（**默认不清零**，见 9.4） | `--reset-on-reconnect` |
| `--flow-mode` | 否 | `auto` | 流量上报方式（见 4.5.1） | `--flow-mode delta` |
| `--flow-fields` | 否 | 动态发现 | 只盯指定的流量字段，逗号分隔 | `--flow-fields card1_daily_flow,card1_monthly_flow` |
| `--window` | 否 | `60` | 流量统计窗口秒数（差值模式用来算窗口内增量；累计模式仅做信息展示，不判阈值） | `--window 60` |
| `--max-delta` | 否 | `800MB` | **差值(delta)模式**专用：相邻两条上报最大允许增量，超过报 `SPIKE` | `--max-delta 838860800` |
| `--window-max` | 否 | `50MB` | **差值(delta)模式**专用：一个窗口(--window 秒)内最大允许总增量，超过报 `WINDOW_SPIKE` | `--window-max 52428800` |

**例子：**

```
.venv\Scripts\python.exe mqtt_debug.py watch --group dl_sn --sn 910260703002024
```

```
.venv\Scripts\python.exe mqtt_debug.py watch --group dl_sn --sn 910260703002024 --with-result
```

```
.venv\Scripts\python.exe mqtt_debug.py watch --group dl_sn --sn 910260703002024 --duration 300
```

```
.venv\Scripts\python.exe mqtt_debug.py watch --group hs --sn 866977079989309 --env prod --vendor 拓昌 --multi-imei
```

> 提示：`--with-result`、`--raw`、`--multi-imei` 这些"开关型参数"都不用跟值，写了就是开。
> 拓昌类设备上报两个 IMEI，记得加 `--vendor 拓昌 --multi-imei`，否则两个 IMEI 会误报"IMEI 变化"。

**上报展示格式（所有 Topic 类型统一）：**

无论哪个频道（`dl_sn` / `dt` / `hs` / `hs_yc` …）、无论加不加 `--raw`，只要设备上报的是 JSON，工具都会按 **MQTTX 风格的缩进 JSON** 打印——第一行 `topic:...  Qos: n`，空一行后逐字段缩进展示（终端下还带配色）。设备发的"一行挤在一起"的紧凑 JSON，工具会自动展开成这种格式：

```
topic:dt/device/864742055920460  Qos: 2

{
  "api_version": "1.0",
  "func_version": "1.0",
  "sim_info": [
    {
      "sim_id": 0,
      "iccid": "89860126802090210828"
    }
  ],
  ...
}
```

- 只有**非 JSON** 的报文（纯文本 / 十六进制等）才会原样打印，并标注 `[非 JSON 对象]`。
- 字段名是**设备固件自己定的**（如大塔用 `func_version`、达诺用 `config_version`），工具如实展示、不改写字段名。

**停止后自动导出 Excel：**

`watch` 停止（Ctrl+C）后，除了打印汇总，还会自动导出一份 Excel 到 `reports/flow_monitor_<时间>.xlsx`，**列会按设备实际上报的字段自动适配**——固定列（序号/上报设备时间/本地接收时间/SN/IMEI/ICCID）之后，依次列出设备上报的**所有字段**（流量字段 + rsrp、version 等非流量字段），数组/对象字段（如 `sim_info`、`hotspot_connected_clients`）会转成 JSON 字符串完整保留，命中异常的整行标黄。**注意：加了 `--raw` 就不会导出 Excel**（因为它跳过了数据收集）。

> 小贴士：停止采集后正在保存 Excel 的那一两秒，工具会**临时屏蔽 Ctrl+C**，避免你习惯性再按一次键把 Excel 文件写坏。保存完成后会打印 `[Excel] 上报明细已导出：...`。

---

### 4.4 `send` —— 给设备下发指令并验证生效

**作用**：给设备发一条控制指令（比如限速、改 WiFi），然后等设备的回执，再等下一次上报，确认指令真的生效了。

**完整参数表：**

| 参数 | 必填 | 默认值 | 代表什么 | 举例 |
|---|---|---|---|---|
| `--env` | 否 | `test` | 选环境 | `--env test` |
| `--group` | 否 | `dl_yc` | 频道 | `--group dl_sn` |
| `--sn` | **是** | 无 | 设备号（必填） | `--sn 910260703002024` |
| `--cmd` | **是** | 无 | 指令名称（想执行哪条指令） | `--cmd uplink_speed` |
| `--args` | 否 | 空 | 传给指令的参数，多个参数用空格分开 | `--args 1024` |
| `--dry-run` | 否 | 不开启 | 只生成指令内容、**不下发**，用来预览 | `--dry-run` |
| `--yes` | 否 | 不开启 | 高危指令（reboot/reset 等）必须加这个才真的执行 | `--yes` |
| `--no-verify` | 否 | 不开启（即默认会验证） | 加上它 = 跳过"等下次上报验证生效"这一步，只下发+等回执 | `--no-verify` |
| `--verify-field` | 否 | 无 | 手动指定"看哪个字段来判断生效" | `--verify-field wifi_channel` |
| `--expect` | 否 | 无 | 手动指定"期望变成什么值" | `--expect 6` |
| `--ack-timeout` | 否 | `30` | 等多久算"回执超时"（秒） | `--ack-timeout 60` |
| `--report-timeout` | 否 | `120` | 等下次上报验证的超时（秒），设备上报慢就调大 | `--report-timeout 150` |

**常用指令举例：**

| 想做的事 | 命令 |
|---|---|
| 上行限速 1024 | `--cmd uplink_speed --args 1024` |
| 改 WiFi 2.4G 账号密码 | `--cmd wifi_2g --args "QA_2G:REPLACE_ME_123"` |
| 切卡到第 2 张 | `--cmd sim_switch --args 2` |
| 重启（高危） | `--cmd reboot --yes` |
| 只看看 reboot 会发什么、不下发 | `--cmd reboot --dry-run` |

**完整例子：**

```
.venv\Scripts\python.exe mqtt_debug.py send --group dl_sn --sn 910260703002024 --cmd uplink_speed --args 1024
```

```
.venv\Scripts\python.exe mqtt_debug.py send --group dl_sn --sn 910260703002024 --cmd reboot --dry-run
```

```
.venv\Scripts\python.exe mqtt_debug.py send --group dl_sn --sn 910260703002024 --cmd wifi_channel --args 6 --verify-field wifi_channel --expect 6
```

> ⚠️ `reboot` / `reset` / `power_off` / `ota_upgrade` 是**高危指令**，不加 `--yes` 会被拦下来不执行。确认要操作真机时再加上 `--yes`。

---

### 4.5 `monitor` —— 长时间监测流量并导出 Excel（重点）

**作用**：一直连着设备，盯着 `card1_daily_flow` 等流量字段，发现异常（暴涨、异常清零、负增量等），停止后自动导出 Excel 方便分析。

**重要特性：**
- **长连接**：`monitor` 不会自己断开。你按 `Ctrl+C` 它才停。适合挂机几小时/几天看流量趋势。
- **离线提醒**：超过 **100 秒**没收到任何上报，会打印 `⚠ 已 100s 没有收到设备上报，请检查设备是否在线`（每满 100s 提醒一次；一旦收到上报就自动重新计时）。正常设备约 60~100s 报一次，看到这个提醒基本就是设备掉线/没网了。
- **上报间隔异常**：相邻两条上报的**设备时间**间隔超过阈值（默认 `--time-gap 90` 秒）会标记「上报间隔异常」，并写进 Excel 的「异常标记」列（整行标黄）。正常设备约 60~100s 一报，90s 能覆盖常见节奏、又能抓住「漏一条（约 200s）」的情况；如果某台设备上报频率确实更慢，用 `--time-gap <秒>` 调大阈值即可。
- **有上报但流量一直为 0 也会提醒**：设备虽然在报，但流量值持续 **100 秒以上都是 0** 时，窗口统计里会实时打印 `⚠ 流量值已持续 Xs 为 0，请检查设备是否真正上报数据`；停止后的最终判定也会显示这条提醒，而不是「✅ 未发现流量异常」。一条上报都没收到时，最终判定显示 `⚠ 整个监测期间未收到任何上报，请检查设备是否在线`。
- **输入有范围校验**：交互菜单里数字输入（统计窗口秒、阈值等）超出合理范围会被拒收重问；SN/IMEI 少于 6 位（疑似串位输错）也会被拒收重问。
- **输出是格式化 JSON（MQTTX 风格）**：每收到一条上报，按下面这个版式打印——第一行是 `topic:...  Qos: n`，空一行后整个 payload 按**缩进 JSON** 逐字段打印（终端下还带 MQTTX 同款配色：键名红、字符串绿、数字黄）：

  ```
  topic:tc/device/out/601141000633  Qos: 0

  {
    "api_version": "1.0",
    "sim_info": [
      {
        "sim_id": 1,
        "sim_iccid": "89860860152590126275"
      }
    ]
  }
  ```

  JSON 下方：delta 模式附一行「—— [#序号] 设备时间 sn=... 累计(KB): ...」计数器值；本条命中异常时集中列出 `⚠` 异常说明。

  > **为什么控制台不再刷 `等待消息`/`等待消息超时`/长串 JSON 日志了？**
  > 这些是底层运行日志，之前会和上报打印混在一起，把 MQTTX 风格的输出淹没。现在已降级：只在 `logs/run_*.log` 日志文件里记录（DEBUG 级），控制台只保留上报的 MQTTX 风格打印和异常提示。排查连接层问题时去翻日志文件即可。
- **停止后自动导出 Excel**：文件在 `reports/flow_monitor_<时间>.xlsx`。**列按设备实际上报的字段自动适配**——固定列（序号/上报设备时间/本地接收时间/SN/IMEI/ICCID）之后，依次列出设备上报的**所有字段**；流量字段在差值(delta)模式拆「原始(KB)/累计(KB)」两列、累计(absolute)模式单列，其余非流量字段（rsrp、version、temperature 等）各占一列；数组/对象字段（`sim_info`、`hotspot_connected_clients` 等）会转成 JSON 字符串完整保留；命中异常的整行标黄。保存 Excel 的那一两秒会**临时屏蔽 Ctrl+C**，避免把文件写坏。

**完整参数表：**

| 参数 | 必填 | 默认值 | 代表什么 | 举例 |
|---|---|---|---|---|
| `--env` | 否 | `test` | 选环境 | `--env test` |
| `--group` | 否 | `dl_yc` | 频道 | `--group dl_sn` |
| `--sn` | **是** | 无 | 设备号（必填） | `--sn 910260703002024` |
| `--duration` | 否 | `0` | **monitor 忽略此参数**：无论如何都长连接，按 `Ctrl+C` 才停 | （不用写） |
| `--window` | 否 | `60` | 统计窗口（秒）：差值模式下每这么多秒做一次"窗口内增量"统计 | `--window 120` |
| `--max-delta` | 否 | `800MB` | **差值(delta)模式**专用：单条相邻上报的**最大允许增量**，超过报 `SPIKE`。（累计模式不判此项） | `--max-delta 838860800` |
| `--window-max` | 否 | `50MB` | **差值(delta)模式**专用：一个窗口(--window 秒)内最大允许总增量，超过报 `WINDOW_SPIKE`。（累计模式不判此项） | `--window-max 52428800` |
| `--flow-mode` | 否 | `auto` | 流量上报方式，见下方 4.5.1 | `--flow-mode delta` |
| `--flow-fields` | 否 | 无（自动发现） | 只盯着哪几个字段，逗号分隔。不写就按设备实际上报的字段自动判断 | `--flow-fields card1_daily_flow,card1_monthly_flow` |
| `--vendor` | 否 | 空 | 设备厂家。**仅用于多 IMEI 判定**（如 `拓昌`→双 IMEI）。流量上报方式请用 `--flow-mode` 或 `devices.yaml` 的 `flow_mode` 指定，不再按厂商名推断 | `--vendor 拓昌` |
| `--multi-imei` | 否 | 关 | 强制开启"双/多 IMEI 看护"（最多 2 个）。一般不用手动写，`--vendor 拓昌` 会自动开；其他需要双 IMEI 的设备可手动加 | `--multi-imei` |
| `--daily-max-gb` | 否 | `3000` | absolute（累计上报）模式：日累计流量上限（GB），超过报 `MAX_DAILY` | `--daily-max-gb 3000` |
| `--monthly-max-gb` | 否 | `3000` | absolute（累计上报）模式：月累计流量上限（GB），超过报 `MAX_MONTHLY` | `--monthly-max-gb 3000` |
| `--time-gap` | 否 | `90` | currentTime 上报间隔异常阈值（秒）。正常约 60s 一报，超过就报 `上报间隔异常`。**客户端自动重连造成的空档不算设备异常**（见 9. 自动重连） | `--time-gap 90` |
| `--reconnect-interval` | 否 | 跟随 env.yaml（默认 1200） | MQTT 自动重连间隔（秒）。`0` = 只保留掉线自愈、不做定时重连（见 9. 自动重连） | `--reconnect-interval 0` |
| `--reset-on-reconnect` | 否 | 关 | 每次自动重连把 delta 累计计数器清零、从 0 重新累计（**默认不清零**，见 9.4） | `--reset-on-reconnect` |

#### 4.5.1 `--flow-mode` 三种模式（达诺云卡关键）

| 模式 | 意思是 | 什么时候用 |
|---|---|---|
| `auto`（默认） | 自动判定，优先级：① 显式 `--flow-mode`；② `devices.yaml` 里该设备写的 `flow_mode`（累计=absolute / 差值=delta）；③ 都没有 → **观察上报值序列自动判定**（见下） | 大多数情况用这个 |
| `delta` | 设备每分钟上报的是"这一分钟用了多少 KB"，工具帮你**累加起来**算日/月总量；跨日 0 点日清零、跨月 1 号月清零 | 达诺云卡等"差值上报"厂家（你的多数设备） |
| `absolute` | 设备上报的值本身就是"当日/当月累计值"，工具按**累计规则**判定，除此之外不做任何阈值判定：① 当天/当月累计应**递增，不能减少**（减少=异常，**必须过 24:00 才允许日清零、必须次月 1 号才允许月清零**，同日/同月内的下降一律算异常）；② 日累计不超过 `--daily-max-gb`（默认 **3000GB**）、月累计不超过 `--monthly-max-gb`；③ **不**做"单条增量超阈值"的 SPIKE 判定，也**不**做"窗口暴涨" WINDOW_SPIKE 判定（累计上报的增量大小不代表异常） | 所有"累计上报"的厂家（不限于启瑞，只要设备确认是累计上报，就在 `devices.yaml` 把该设备 `flow_mode` 设为 `absolute`） |

**auto 的"观察值序列"自动判定规则（2026-10-08 新增，对所有厂家通用）**：
设备无配置时，工具观察前几条上报的流量值序列，命中特征即自动按对应逻辑处理：

| 观察到的特征 | 判定结果 | 依据 |
|---|---|---|
| 任一字段出现**下降** | 差值上报（delta） | 累计上报的日/月流量当天/当月内不能减少 |
| 任一字段**非零后归零** | 差值上报（delta） | 累计日流量当天不会归零；差值的"本分钟增量"经常为 0 |
| 连续 **4 条**全部字段**单调不减**且大于 0 | 累计上报（absolute） | 符合"当日/当月累计"特征 |
| 观察 4 条流量**全为 0** | 差值上报（delta，兜底） | 全 0 时两种模式判定行为等价，不误报 |

判定过程中每条上报会显示 `⏳ 正在自动判定流量上报模式（n/4）`；判定完成后打印
`✅ 自动判定完成：该设备为【差值上报(delta)/累计上报(absolute)】` 及依据，
之后的上报即按对应模式的规则判定异常（判定窗口内的几条不做流量异常判定）。
监测（选项 5）和观察上报（选项 3）都已支持；交互里也可手动选
`1=累计 / 2=差值 / 回车=自动`。若自动判定与实际不符，用 `--flow-mode` 强制指定即可。

> 流量上报方式两种，按"设备怎么上报"分（对所有厂家通用，与厂商名无关）：
> - **累计上报（absolute）**：设备上报的就是"当日/当月累计值"。判定：当天/当月累计**只能递增不能减少**（必须过 24:00 才允许日清零、必须次月 1 号才允许月清零，同日/同月内的下降算异常），且**日/月累计最大不能超过 3000GB**（可用 `--daily-max-gb` / `--monthly-max-gb` 改）。累计模式**不做**任何窗口/增量暴涨阈值判定。
> - **差值上报（delta）**：设备每**一分钟差值上报一次**（本分钟用了多少 KB），工具在本地累加计数器算总量，跨日 0 点日清零、跨月 1 号月清零（达诺云卡等多数厂家属此类）。差值模式保留 SPIKE / WINDOW_SPIKE 阈值判定。
>
> 怎么告诉工具用哪种？三选一（优先级从高到低）：① 运行命令时加 `--flow-mode absolute` 或 `--flow-mode delta`；② 在 `devices.yaml` 该设备的 `flow_mode` 字段写明（`absolute` / `delta`）；③ 都不写 → `auto` **观察上报值序列自动判定**（规则见上表，判定完成前每条显示 ⏳ 进度，完成后打印 ✅ 结论与依据）。**不再按厂商名自动推断**。

#### 4.5.2 currentTime 时间判定（所有设备）

对所有设备生效，不管什么厂家：

| 情况 | 判定 |
|---|---|
| 设备时间比上一条小 | `⚠ 时间回退`（currentTime 必须单调递增） |
| 设备时间和上一条一样 | `⚠ 时间未递增`（应每分钟 +1） |
| 距上一条的间隔超过 **90 秒** | `⚠ 上报间隔异常`（正常约 60s 一报，留 30s 抖动容差；可用 `--time-gap` 改） |
| 时间早于 2020 年（如 2000 年）或超前本机 2 天以上 | `⚠ 时间值离谱`（设备时钟异常） |

#### 4.5.3 `--flow-fields` 用途

设备可能上报很多字段（`card1_daily_flow`、`card2_daily_flow`……甚至 `dayFlow`/`monthFlow`/`flow` 等别名）。如果你**只想看某几个**，用这个参数过滤，比如：

```
--flow-fields card1_daily_flow,card1_monthly_flow
```

不写的话，工具会自动只显示设备**实际有上报**的字段（没上报的不会显示成空的 null）。

#### 4.5.4 拓昌（tc 族）network_* 流量字段

拓昌设备上报的流量字段是 **带单位字符串**（如 `"3KB"`、`"1.5MB"`），工具会自动换算成 KB 再累加，共支持 10 个：

| 字段 | 归类 | 说明 |
|---|---|---|
| `network_upload_dataflow` | 日 | 日上传（差值累加） |
| `network_download_dataflow` | 日 | **日下载（重点）**：差值累加，**单次上报不能超过 600MB**，超过报 `SINGLE_MAX` |
| `network_daily_upload_dataflow` / `network_daily_download_dataflow` / `network_daily_updown_dataflow` | 日 | 日汇总口径，同样差值累加 |
| `network_monthly_upload_dataflow` / `network_monthly_download_dataflow` / `network_monthly_updown_dataflow` | 月 | 月口径，累加进月计数器，次月清零 |
| `network_total_dataflow_current_card` / `network_total_dataflow` | 绝对值 | 设备直接给总量，不累加，只比对递增/回退 |

这些字段和 `card*` 字段一样会出现在：每条上报的「累计(KB)」行、窗口统计表、汇总的「各字段峰值」表和导出 Excel 里。跨日 0 点日计数器清零、跨月月计数器清零，自动重连累计值续接，规则与其它差值字段完全一致。

#### 4.5.5 大塔（dt 族）上行/下行流量字段

大塔设备上报的流量字段**没有 `network_` 前缀**，只有两个：

| 字段 | 归类 | 说明 |
|---|---|---|
| `upload_dataflow` | 日 | 上行流量，差值累加（本分钟增量，KB 数字或 `"3KB"` 带单位字符串） |
| `download_dataflow` | 日 | 下行流量，差值累加 |

这两个字段同样会：
- 出现在导出 Excel 里，各带「原始(KB)」「累计(KB)」两列；
- 累加值**纳入「流量总和累计(KB)」列**（上行 + 下行的累计之和），即总流量一览无余；
- 参与差值上报的异常判定（单次增量超上限、计数器异常回退等），跨日 0 点清零、重连续接，规则与其它 daily 字段完全一致。

**完整例子：**

```
.venv\Scripts\python.exe mqtt_debug.py monitor --group dl_sn --sn 910260703002024
```

```
.venv\Scripts\python.exe mqtt_debug.py monitor --group dl_sn --sn 910260703002024 --flow-fields card1_daily_flow,card1_monthly_flow
```

```
.venv\Scripts\python.exe mqtt_debug.py monitor --group dl_sn --sn 910260703002024 --flow-mode delta --window 60
```

```
# 拓昌设备（双 IMEI）：用 --vendor 拓昌 自动开启双 IMEI 看护 + 流量按差值上报
.venv\Scripts\python.exe mqtt_debug.py monitor --group dl_sn --sn <拓昌设备SN> --vendor 拓昌
```

```
# 累计上报设备：用 --flow-mode absolute 指定（或在 devices.yaml 把该设备 flow_mode 设为 absolute）
.venv\Scripts\python.exe mqtt_debug.py monitor --group dl_sn --sn <设备SN> --flow-mode absolute
```

> 跑起来后按 `Ctrl+C` 停止，会先打印汇总结论，再生成 Excel 文件。Excel 里：
> - **流量明细**表：每行一条上报，含时间/SN/IMEI/ICCID、各流量字段的"原始值"和"累计值"、异常整行标黄。delta 模式下每个字段是「**原始(KB)** 后紧跟 **累计(KB)**」交替排列——`原始`=该条上报的本分钟增量，`累计`=从第一条起逐条累加的值（例：23:47 上报 1000KB、23:48 上报 100KB，则 23:48 那行的累计是 1100KB）。`network_download_dataflow`（下载）、`network_upload_dataflow`（上传）排最前，其余 8 个 `network_*` 字段跟在后面。**如果表格没有数据行，说明监测期间一条上报都没收到**（看终端/日志里"上报总条数"），先解决收报问题再看 Excel。
> - **异常明细**表：列出所有被判定为异常的上报。
>
> **拓昌嵌套字段已支持（2026-09-28 晚）**：拓昌设备的上报是分组的——流量在 `network_info`、身份在 `device_info`、卡在 `sim_info`、时间在 `system_info`，工具会自动**拍平**后再监控/导出，所以 Excel 能正常填上 SN（dev_sn）、IMEI（dev_imei1/2）、ICCID（当前卡的 sim_iccid）、设备时间（sys_current_time），以及全部 10 个 `network_*` 流量字段的"原始/累计"两列；`network_download_dataflow`（下载）和 `network_upload_dataflow`（上传）排最前。每条上报的值就是"本分钟增量"，`_累计(KB)` 列就是逐分钟累加的结果；单次突增超上限（下载 600MB、其它按 --max-delta）会写进"异常标记"列并把整行标黄。
>
> **所有上报字段完整进 Excel（2026-11-13）**：除了流量字段，设备上报的**每一个字段都会原样收录进 Excel**，不会因为字段嵌套在子对象里就漏掉。具体覆盖：
> - **顶层标量**：`api_version`、`config_version`、`upload_data_type`、`cur_sim_id`、`cur_sim_cato`、`esim_first` 等，直接以原名作为表头；
> - **一层子对象**（`system_info` / `hotspot_info` / `network_info` / `device_info` / `rndis_info`）：内部键全部拍平进顶层，如 `sys_bat_level`、`sys_board_temperature`、`hotspot_name`、`hotspot_password`、`network_ip_addr`、`dev_mac`、`dev_sw_version`、`rndis_whether_enable` 等；
> - **`sim_info` 卡信息数组（本次重点修复）**：每张卡的所有字段都完整收录——`sim_dbm`（信号强度 dBm）、`sim_signal_level`、`sim_operator`（运营商）、`sim_band`（频段）、`sim_imsi`、`sim_iccid`、`sim_tac`、`sim_lac`、`sim_cell_id`（小区）、`sim_earfcn`、`sim_snr`、`sim_mcc`、`sim_mnc`、`sim_network_status` 等。单卡时表头与原字段名一致（如 `sim_dbm`）；多卡时加 `sim{卡号}_` 前缀区分（如 `sim1_dbm` / `sim2_dbm`）；
> - **数组/对象字段**（如 `hotspot_connected_clients`、`hotspot_black_clients`）：序列化成 JSON 字符串写入单元格，完整保留内容。
>
> 也就是说，设备实际发了什么，Excel 里就能看到什么——不会再出现"表格里 sim_dbm 这些关键字段没有"的情况。

---

## 5. 怎么停止程序（很重要）

`scan` / `watch` / `monitor` 默认都是"一直跑"。

- 在命令行窗口里按 **`Ctrl + C`**。
- 在 IDE（如 VS Code / WorkBuddy）里点"停止 / 终止程序"按钮。

停止后程序会把**汇总结果**打印出来，不会直接退出什么都不留。

---

## 6. 输出文件都去哪了

| 内容 | 位置 |
|---|---|
| 运行日志（全量） | `logs/` 文件夹，文件名带时间戳 |
| 结论快照（可贴给同事） | `reports/debug_<子命令>_<时间>.txt` |
| 流量监测 Excel | `reports/<族名><SN或IMEI>_<时间>.xlsx`（如 `dl_yc910206703002011_20261116_102257.xlsx`） |

> Excel 文件名现在按「**厂家型号（Topic 族名） + 设备 SN/IMEI + 时间**」命名，一眼就能看出是哪台设备的监测结果。族名就是运行命令里的 `--group`（如 `dl_yc`、`dt`、`hs_yc`、`tc`），设备标识是 `--sn` 传入的 SN 或 IMEI，时间是导出时刻（`年月日_时分秒`）。

---

## 7. 新手最常见的几个场景（直接抄）

**场景 A：想确认设备有没有在发数据**
```
.venv\Scripts\python.exe mqtt_debug.py scan --group dl_sn --duration 120
```

**场景 B：想实时看某台设备上报了啥**
```
.venv\Scripts\python.exe mqtt_debug.py watch --group dl_sn --sn 910260703002024
```
（停止后会打印汇总，并自动导出一份 Excel 到 `reports/`）

**场景 C：长时间监测流量、最后要 Excel**
```
.venv\Scripts\python.exe mqtt_debug.py monitor --group dl_sn --sn 910260703002024
```
（跑着，去干别的；回来按 `Ctrl+C`，去 `reports/` 找 `<族名><SN>_*.xlsx`）

**场景 D：观察几米云卡设备（用 SN，指令走展锐/ASR）**
```
.venv\Scripts\python.exe mqtt_debug.py watch --group hs_yc --sn <几米云卡的SN>
```

**场景 E：观察大塔 ASR 设备（用 IMEI）**
```
.venv\Scripts\python.exe mqtt_debug.py watch --group dt --sn <IMEI> --flow-mode absolute
```

---

## 8. 参数速查（一页纸）

```
通用：
  --env        环境 test/stag/prod        默认 test
  --group      频道（见 2.2）             默认 dl_yc
  --sn         设备号（必填于 watch/send/monitor）

env：    [--group] [--sn] [--check-command]
scan：   [--group] [--duration 秒] [--qos 0/1/2] [--top 数量]
watch：  --sn 必填 [--group] [--duration 秒] [--with-result] [--raw] [--dup-window 秒]
             [--flow-mode auto/delta/absolute] [--flow-fields 字段,字段]
             [--reconnect-interval 秒] [--reset-on-reconnect]
send：   --sn 必填 --cmd 必填 [--args 参数...] [--dry-run] [--yes] [--no-verify]
             [--verify-field 字段] [--expect 值] [--ack-timeout 秒] [--report-timeout 秒]
monitor：--sn 必填 [--group] [--window 秒] [--max-delta 字节] [--window-max 字节]
             [--flow-mode auto/delta/absolute] [--flow-fields 字段,字段]
             [--reconnect-interval 秒] [--reset-on-reconnect]
```

> 中括号 `[ ]` 表示"可选"。`必填` 的必须写。`--duration` 在 monitor 里被忽略（一直跑）。
> 开关型参数（`--with-result` / `--raw` / `--dry-run` / `--yes` / `--no-verify` / `--check-command` / `--multi-imei` / `--reset-on-reconnect`）**只写名字、不跟值**。

---

## 9. 自动重连（解决"跑着跑着收不到数据了"）

### 9.1 为什么要这个

实测：`monitor` / `watch` 这类**长连接**跑大约 **20 分钟**就会被 broker 踢下线一次。
掉线后如果没人重新连，终端就会一直卡在"暂未收到上报"，看起来像设备离线，其实是**工具这边断了**。

现在客户端内置了两条自愈路径，`watch` / `monitor` 默认都开着：

| 路径 | 什么时候触发 | 做什么 |
|---|---|---|
| **定时主动重连** | 每 **20 分钟**（默认） | 自己断掉再连上，把"被动掉线"变成可控动作。终端会打印一行 `[MQTT] 已重新连接（每 20 分钟定时重连），订阅已恢复 1/1` |
| **掉线自愈** | 检测到连接被断（broker 踢、网络抖动） | 立刻自动重连；失败按 5s→10s→…→30s 退避重试，终端打印 `[MQTT] 重连失败：…（稍后自动重试）` |

重连时会**按原来的 topic（含 `$share/groupN` 共享订阅组号）重新订阅**，所以不会出现重复计数或漏投递。

### 9.2 想改怎么办

| 你想要 | 做法 |
|---|---|
| 改间隔（比如 30 分钟） | 加 `--reconnect-interval 1800` |
| **只要掉线自愈**，不要定时重连 | 加 `--reconnect-interval 0` |
| 改所有命令的默认值 | 编辑 `config/env.yaml`，改对应环境的 `reconnect_interval: 1200`（单位秒） |

### 9.3 一个重要细节：重连空档**不会**被误判成设备异常

重连那几秒，设备其实还在正常上报，只是**工具这边漏收了 1~2 条**。
如果不做处理，恢复后第一条的 `currentTime` 间隔会突然变大，被判成 `上报间隔异常`（看起来像设备隔了 9 分钟才报一次）。

工具已经处理了：重连成功后会打印一行提示，并**豁免紧接着那一条的间隔判定**。
豁免只生效**一次**，且**不影响**其它判定 —— 时间回退、时间值离谱（如 2000 年）、IMEI/ICCID 变化照常告警。

> 验证过的对照结果（同样的一次重连、同样漏 15 条上报）：
> 有补偿 → 误报 **0** 条；无补偿 → 误报 **2** 条 `上报间隔异常：距上一条 540s`。

### 9.4 累计流量统计：重连**不清零**，会从原值继续往上加

这是差值上报（delta，如达诺云卡）的关键规则：

> **工具自己发起的重连（定时重连 / 掉线自愈）不等于重新开始统计。**
> 之前累计下来的流量会**保留**，重连后收到的每条增量在**原有累计值上继续累加**；
> 只有你**手动停止**（Ctrl+C）进程，计数才清零。

举例（`card1_daily_flow` 单位 KB）：

```
10:00  设备上报 +400KB   -> 累计   400 KB
10:01  设备上报 +300KB   -> 累计   700 KB
10:02  设备上报 +300KB   -> 累计  1000 KB
        ↓ 客户端自动重连（这中间几条被漏收，但累计值保留）
10:05  设备上报 +200KB   -> 累计  1200 KB   ← 不是 200，是在 1000 上继续加
10:06  设备上报 +150KB   -> 累计  1350 KB
```

每次自动重连成功，终端都会明确告诉你这个值不会被丢：

```
    [流量续接] 第 1 次重连（每 20 分钟定时重连）：累计流量不清零，
               新上报在原值上继续累加 —— card1_daily_flow=36,000KB
```

另外做了一层**兜底判定**：如果哪次重连后累计值反而变小了（说明某处错误清零了），
会报 `CARRY_BREAK` 异常 —— `重连后累计值 xxx KB 低于重连前的 yyy KB，累计统计未续接`。
（跨日 0:00 / 跨月 1 号的正常清零不算，属于业务规则。）

| 你想要 | 做法 |
|---|---|
| 默认：**重连不清零，继续累加**（推荐） | 什么都不加 |
| 每次重连都从 0 重新累计（要对账到"本次连接"粒度时用） | 加 `--reset-on-reconnect` |

最终汇总里也会写明：`工具自动重连    : 3 次（累计值续接：每次在原值上继续累加，只有手动停止才清零）`。

### 9.5 其它三点

- **累计(absolute)流量判定不受影响**：比的是设备上报的累计值本身（如启瑞），漏一两条不改变结论，也不需要"续接"处理。
- delta 模式下，**重连窗口那几十秒里设备发出的增量，工具确实没收到**，这部分是补不回来的。所以累计总量会比设备真实值略小一点，这是自动重连换"不断线"的必要代价。若某个测试对总量精度要求极高，用 `--reconnect-interval 0` 关掉定时重连再跑。
- **共享订阅双斜杠已修复（2026-09-28）**：`tc`、`hs` 这类 topic 带**前导斜杠**的族（如 `/tc/device/out/xxx`），之前拼共享订阅会得到 `$share/groupN//tc/...`（双斜杠），在 broker 上**永远匹配不到设备上报**（表现为一直"等待消息超时"）。现在拼接时自动剥掉前导斜杠，实际订阅变成 `$share/groupN/tc/device/out/xxx`。此前"几米 hs 收不到上报"也是这个原因。
  **还有第二处坑（同样已修）**：日志里能看到消息其实已经收到（`mqtt_received`），但本地消息队列仍按带斜杠的 filter 匹配，消息被**静默丢弃**。现在本地匹配同样做了斜杠归一化——设备发布 `tc/...` 或 `/tc/...` 都能投递。排查口诀：先看日志有没有 `mqtt_received`——有 = 本地匹配问题；没有 = 订阅/broker 问题。
  **第三处坑（2026-09-28 晚已修）**：前两处都修好后还有一道门——`wait_for_message(topic=/tc/...)` 内部匹配仍拿**带斜杠的等待参数**去比对**不带斜杠的实际上报 topic**，消息被塞进暂存区永远等不到。现象是「MQTTX 里明明有上报、日志里也有 `mqtt_received`，但 monitor 界面一直显示未收到」。现在三处（订阅拼接、队列投递、等待匹配）全部做了斜杠归一化。**改完代码后必须 Ctrl+C 重新运行才生效**，旧窗口里跑着的还是老代码。
