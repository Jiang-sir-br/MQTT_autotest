# run.py 使用说明（小白版）

> 这份文档是给**完全不懂 Python 的人**看的。
> 目标：你照着抄命令就能跑测试，不用理解 pytest 是什么、不用改任何代码。
> 配套文档：`mqtt_debug_使用说明（小白版）.md`（讲手动调试工具）。

---

## 1. 这个 run.py 是干什么的？

一句话：**它是「一键跑全部自动化测试」的入口。**

你项目里有一堆自动化测试（测设备能不能正常上报、指令能不能下发成功、回执对不对等）。
这些测试原本要用一条很长的命令才能跑起来：

```
.venv\Scripts\python.exe -m pytest tests --html=reports/report.html --self-contained-html
```

`run.py` 就是把这条长命令**包了一层**，帮你做了两件麻烦事：

1. **自动建文件夹**：帮你创建 `logs/`（日志）和 `reports/`（测试报告）目录，不会因为没有目录而报错。
2. **自动处理 HTML 报告**：如果你装了生成网页报告的插件，它就自动生成一份网页报告；没装也不报错，只是不出网页报告。

你平时**只用 `run.py`，永远不需要手敲那条 pytest 长命令。**

---

## 2. 怎么运行？

所有命令都在 **项目根目录**（`MQTT自动化测试` 文件夹）下执行。
打开终端（Git Bash / PowerShell 都行），先 `cd` 到这个目录：

```
cd C:\Users\bj\WorkBuddy\MQTT自动化测试
```

### 最简单的跑法（跑全部测试）

```
.venv\Scripts\python.exe run.py
```

> 注意：这里用的是项目自带的 `.venv\Scripts\python.exe`，**不要**用你电脑上自己装的 python，否则会缺包报错。

### 怎么停下来？

测试跑起来后，按 **`Ctrl + C`** 就能中断。

### 跑完之后返回什么？

命令最后会显示一个数字（退出码）：
- **0** = 全部测试通过 ✅
- **非 0**（比如 1）= 有测试失败 ❌

你在终端最后一行能看到，例如：`[report] reports/report_20260914_xxxxxx.html` 表示报告生成成功了。

---

## 3. 必须先懂的 3 个概念

### 概念 A：`run.py` 后面的参数会「原样传给 pytest」

你写在 `run.py` 后面所有的东西，它都会原封不动交给 pytest 去处理。
所以下面所有参数，**都是加在 `run.py` 后面**的，例如：

```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test
```

### 概念 B：环境（`--env`）

设备有「测试环境」「预发布环境」「生产环境」之分。
你跑测试前必须告诉它跑哪个环境，否则会用默认环境（来自 `config/env.yaml` 的 `default_env`，或系统变量 `MQTT_ENV`）。

可选值：
- `test`  —— 测试环境（你平时调试用这个，比如 SN `910260703002024` 那台达诺）
- `stag`  —— 预发布环境
- `prod`  —— 生产环境（**高危！** 跑重启/关机/恢复出厂这类指令要加 `--allow-dangerous`，见后文）

### 概念 C：测试分 5 类（标记 / marker）

测试按类型分成 5 类，用「标记」区分。你可以用 `-m` 参数只跑某一类：

| 标记 | 含义 | 需不需要连真实设备？ | 举例 |
|------|------|----------------------|------|
| `offline` | 纯本地单元测试，不连 MQTT | ❌ 不需要 | 测格式、测工具函数 |
| `report`  | 上报数据检测 | ✅ 需要 | 测设备上报的字段对不对 |
| `command` | 指令下发与回执验证 | ✅ 需要 | 下发指令、查回执 |
| `e2e`     | 端到端场景 | ✅ 需要 | 改了配置看设备是否真生效 |
| `slow`    | 耗时用例（如观测上报间隔） | ✅ 需要 | 默认**不跑**，要加 `--run-slow` |

> 文件对应关系（你不用记，知道就行）：
> - `tests/test_offline.py`、`test_mqtt_client_buffer.py`、`test_flow_monitor.py` → `offline`
> - `tests/test_report.py` → `report`
> - `tests/test_command.py` → `command`
> - `tests/test_e2e.py` → `e2e`

---

## 4. 每个参数怎么用（逐个讲，附举例）

下面所有参数都接在 `run.py` 后面。

### 4.1 `--env`（指定环境）【常用】

| 项目 | 说明 |
|------|------|
| 必填 | 否（不填用默认环境） |
| 取值 | `test` / `stag` / `prod` |
| 作用 | 决定连哪个 MQTT 服务器、用哪批设备 |

**举例：在测试环境跑**
```
.venv\Scripts\python.exe run.py --env test
```

### 4.2 `--device`（只跑指定设备）【常用】

| 项目 | 说明 |
|------|------|
| 必填 | 否 |
| 取值 | 设备 id，**多个用逗号隔开**，不空格 |
| 作用 | 只在 `config/devices.yaml` 里挑这些设备跑，其余跳过 |

**可用设备 id（已启用）：** `danuo_030e_001`、`danuo_030e_test`
（其它设备默认 `enabled: false`，不会被收集，不用管）

**举例：只跑测试环境那台达诺**
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test
```

**举例：同时跑两台（逗号分隔，无空格）**
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_001,danuo_030e_test
```

### 4.3 `--vendor`（只跑指定厂商）

| 项目 | 说明 |
|------|------|
| 必填 | 否 |
| 取值 | 厂商名，**多个用逗号隔开** |
| 作用 | 只跑某几个厂商的设备 |

**举例：只跑「达诺」厂商**
```
.venv\Scripts\python.exe run.py --env test --vendor 达诺
```

### 4.4 `--protocol`（只跑指定协议）

| 项目 | 说明 |
|------|------|
| 必填 | 否 |
| 取值 | `zte` / `unisoc`，多个逗号隔开 |
| 作用 | 只跑中兴微(zte)或展锐(unisoc)协议的测试 |

**举例：只跑中兴微协议**
```
.venv\Scripts\python.exe run.py --env test --protocol zte
```

### 4.5 `--report-timeout`（覆盖上报超时）

| 项目 | 说明 |
|------|------|
| 必填 | 否 |
| 取值 | 秒数，比如 `90` |
| 作用 | 等着设备上报的最长等待时间，覆盖 devices.yaml 里的 `report_timeout` |

**举例：等上报最多等 90 秒**
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test --report-timeout 90
```

### 4.6 `--ack-timeout`（覆盖回执超时）

| 项目 | 说明 |
|------|------|
| 必填 | 否 |
| 取值 | 秒数，比如 `30` |
| 作用 | 下发指令后等回执的最长等待时间，覆盖 devices.yaml 里的 `ack_timeout` |

**举例：等回执最多等 30 秒**
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test --ack-timeout 30
```

### 4.7 `--allow-dangerous`（允许高危指令）【危险】

| 项目 | 说明 |
|------|------|
| 必填 | 否（**不加就不跑高危指令**） |
| 取值 | 这是一个「开关」，不填值，加上就有 |
| 作用 | 允许在生产环境执行**重启 / 恢复出厂 / 关机 / OTA** 这类会弄坏设备的指令 |

⚠️ **警告**：正常情况下高危指令在 `prod` 环境会被自动跳过（安全保护）。只有你明确要在生产环境真做这些危险操作时才加这个参数。

**举例：在生产环境强制跑高危指令（慎用！）**
```
.venv\Scripts\python.exe run.py --env prod --allow-dangerous
```

### 4.8 `--run-slow`（跑耗时用例）

| 项目 | 说明 |
|------|------|
| 必填 | 否 |
| 取值 | 开关，加上就跑 `slow` 标记的用例 |
| 作用 | 默认不跑耗时测试（比如观测上报间隔要等很久），加上才跑 |

**举例：把耗时用例也一起跑**
```
.venv\Scripts\python.exe run.py --env test --run-slow
```

---

## 5. pytest 自带常用参数（也直接加在 run.py 后面）

这些不是 run.py 专属，是 pytest 通用参数，同样直接写在 `run.py` 后面即可。

### 5.1 `-m`（按标记筛选，最常用）

| 作用 | 写法 | 举例 |
|------|------|------|
| 只跑某类 | `-m 标记名` | `-m offline` |
| 排除某类 | `-m "not 标记名"` | `-m "not e2e"` |
| 跑多类 | `-m "a or b"` | `-m "report or command"` |
| 既要又要 | `-m "a and b"` | `-m "command and not slow"` |

**举例：只跑本地单元测试（不用连设备，最快）**
```
.venv\Scripts\python.exe run.py -m offline
```

**举例：跑上报+指令，但不跑端到端**
```
.venv\Scripts\python.exe run.py --env test -m "report or command"
```

**举例：除了端到端，其它都跑**
```
.venv\Scripts\python.exe run.py --env test -m "not e2e"
```

### 5.2 `-k`（按测试名字关键字筛选）

作用：只跑名字里包含某关键字的测试。

**举例：只跑名字带 reboot（重启）的测试**
```
.venv\Scripts\python.exe run.py --env test -k reboot
```

**举例：跑名字带 wifi 的测试**
```
.venv\Scripts\python.exe run.py --env test -k wifi
```

### 5.3 `-x`（第一个失败就停）

作用：一旦有测试失败，立刻停止，不再往下跑。适合你只想快速看第一个错。

**举例：**
```
.venv\Scripts\python.exe run.py --env test -x
```

### 5.4 `--maxfail=N`（失败 N 次就停）

作用：失败到第 N 次就停。比如 `--maxfail=3` 表示连错 3 个就收手。

**举例：**
```
.venv\Scripts\python.exe run.py --env test --maxfail=3
```

### 5.5 `-q`（安静模式）

作用：少打印一些信息，只给结论。默认是 `-v`（详细），你已经不用加 `-v`。

**举例：**
```
.venv\Scripts\python.exe run.py --env test -q
```

### 5.6 `-s`（显示 print 输出）

作用：测试里 `print(...)` 的内容平时不显示，加 `-s` 才显示出来。调试时用。

**举例：**
```
.venv\Scripts\python.exe run.py --env test -s
```

---

## 6. 直接抄就能用的常见场景

### 场景 1：我不连设备，只想快速验证代码没改坏（最快，几秒）
```
.venv\Scripts\python.exe run.py -m offline
```

### 场景 2：在测试环境，只盯那台达诺，跑上报+指令验证
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test -m "report or command"
```

### 场景 3：在测试环境，跑全部需要连设备的测试（不含耗时）
```
.venv\Scripts\python.exe run.py --env test -m "not slow"
```

### 场景 4：端到端验证（改了 Wi-Fi/限速后看设备是否真生效）
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test -m e2e
```

### 场景 5：生产环境只读探测（不碰危险指令）
```
.venv\Scripts\python.exe run.py --env prod -m "report or command"
```
> 生产环境**不要**随便加 `--allow-dangerous`，除非你清楚在做什么。

### 场景 6：加上网页报告 + 失败就停，方便事后看报告
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test -m "report or command" -x
```

---

## 7. 跑完之后，结果去哪了？

### 网页报告（HTML）
- 位置：`reports/report_YYYYMMDD_HHMMSS.html`
- 用浏览器打开就能看每条测试的通过/失败、耗时、附件。
- **前提**：装了 `pytest-html` 插件。没装的话终端会提示：
  `[warn] 未检测到 pytest-html，本次不生成 HTML 报告`，不影响测试本身。
- 安装方法（需要联网，只需装一次）：
  ```
  .venv\Scripts\python.exe -m pip install pytest-html
  ```

### 日志
- 位置：`logs/` 目录（由 `core/logger.py` 管理）。
- 一般排错看这里。

### 终端输出
- 跑的过程中终端实时打印每条测试结果（`.` 通过、`F` 失败、`s` 跳过、`E` 错误）。

---

## 8. 一页纸速查表

| 你想做的事 | 命令片段（加在 `run.py` 后） |
|------------|------------------------------|
| 指定环境 | `--env test` / `--env stag` / `--env prod` |
| 只跑某设备 | `--device danuo_030e_test` |
| 只跑某厂商 | `--vendor 达诺` |
| 只跑某协议 | `--protocol zte` |
| 改上报等待秒数 | `--report-timeout 90` |
| 改回执等待秒数 | `--ack-timeout 30` |
| 跑高危指令(生产) | `--allow-dangerous` |
| 跑耗时用例 | `--run-slow` |
| 只跑某类测试 | `-m offline` / `-m report` / `-m command` / `-m e2e` |
| 排除某类 | `-m "not e2e"` |
| 按名字筛 | `-k reboot` |
| 失败就停 | `-x` |
| 失败 N 次停 | `--maxfail=3` |
| 安静模式 | `-q` |
| 显示 print | `-s` |

**最常用的一条（测试环境 + 那台达诺 + 上报和指令）：**
```
.venv\Scripts\python.exe run.py --env test --device danuo_030e_test -m "report or command"
```

---

## 9. 常见问题

**Q：报错 `No module named pytest` 或各种缺包？**
A：你八成用了电脑自带的 python。请务必用 `.venv\Scripts\python.exe` 前缀，不要直接打 `python run.py`。

**Q：跑 `offline` 也要连设备吗？**
A：不需要。`offline` 是纯本地逻辑测试，断网也能跑，而且最快。建议每次改完代码先跑 `-m offline` 自测。

**Q：为什么 e2e 测试我没加 `--run-slow` 也被跳过了？**
A：`e2e` 里有些用例本身就是 `slow`，默认不跑；要一起跑就加 `--run-slow`。

**Q：生产环境跑 command 提示「高危指令被拦截」？**
A：正常保护机制。确认要在生产真做重启/关机等，才加 `--allow-dangerous`，且务必只针对 `--device` 指定设备，避免误伤。

**Q：我想只看某一条测试的输出？**
A：用 `-k 关键字` 缩小范围，再加 `-s` 看 print，例如：
```
.venv\Scripts\python.exe run.py --env test -k reboot -s
```
