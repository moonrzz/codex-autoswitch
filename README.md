# Codex AutoSwitch — Codex Desktop 自动切号、离线降智检测与 Cockpit API 号池联动助手

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows)](https://github.com/moonrzz/codex-autoswitch/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/badge/License-MIT-10B981)](LICENSE)

面向 **Windows + Codex Desktop + Cockpit Tools** 的多账号自动化运维助手：提供 **现代桌面应用（Edge WebView2 + 系统托盘）** 与纯标准库 CLI 守护器。

- **单账号直连模式**：零本地代理、零流量劫持。当当前账号 5 小时额度耗尽时，按风控节奏冷却、避开疑似降智账号并优先选用带重置额的高余量候选号，通过 Codex 原生队列与深链自动续跑所有被中断对话。
- **本地离线降智指纹检测**：顶部集成只读 [ModelDial Live Status](https://modeldial.com/status) 全网 Codex 满血率曲线图（支持 24 小时 / 30 天切换与基线对比，零额度），支持通过官方 `codex.exe --ephemeral` 无痕数字探针 + 本机离线 MIT 指纹核（默认对照 `gpt-6.3-astra`，内置 83 个参考模型）一键检测单号、未测账号或全池账号是否降智。
- **Cockpit 本地 API 网关模式自动联动 & 无干扰在线抽检**：自动识别 Cockpit Tools 当前是「单账号切换模式」还是「本地 API 网关代理模式」；处于 API 网关模式时，自动将所有 **已勾选且不降智** 的账号同步至 Cockpit API 号池；支持在 API 任务运行时通过本地网关发起 **零中断在线抽检**，只读解析 Cockpit 请求日志精准归因到实际响应账号，一旦测出疑似降智**立即自动移出 API 号池**。

### 界面预览

| 深色模式 | 浅色模式 |
| :---: | :---: |
| ![Dark Overview](docs/images/overview-dark.png) | ![Light Overview](docs/images/overview-light.png) |

---

## 快速开始（桌面应用）

### 方式 A：直接下载免安装 EXE（推荐）
1. 前往 [GitHub Releases](https://github.com/moonrzz/codex-autoswitch/releases) 下载 `CodexAutoSwitch-v0.2.1-win64.zip`（或单独下载 `CodexAutoSwitch.exe`）。
2. 解压后直接双击 `CodexAutoSwitch.exe` 即可启动（首次运行会自动在同目录生成 `config.json` 与 `data/`）。
3. 确保 **Cockpit Tools** 已在后台运行，应用会自动同步账号与额度；勾选想要参与轮换的账号后，点击右上角 **「启动自动守护」** 即可。

### 方式 B：从源码运行
```powershell
git clone https://github.com/moonrzz/codex-autoswitch.git
cd codex-autoswitch

# 仅需桌面端时安装 GUI 依赖（CLI 核心 100% 仅用 Python 标准库，零外部依赖）
pip install -r requirements.txt

# 方式 1：双击根目录「启动桌面应用.vbs」（无黑窗）
# 方式 2：PowerShell 启动或创建带图标的桌面快捷方式
.\launch-app.ps1
.\launch-app.ps1 -CreateDesktopShortcut

# 方式 3：命令行直接启动
python -m codex_autoswitch gui
```

### 自行打包独立 Windows EXE
```powershell
pip install -r requirements.txt pyinstaller
.\build-exe.ps1 -Version "0.2.1" -Clean
# 产物输出至 dist\CodexAutoSwitch.exe 与 dist\CodexAutoSwitch-v0.2.1-win64.zip
```

### 桌面端核心功能

1. **号池自动同步与智能选号**：每 30 秒自动同步 Cockpit Tools 本地缓存（零额外 OpenAI API 请求），支持自由勾选参与轮换的账号（`手动勾选` / `自动纳入新号`），实时展示 5h / 7d 剩余额度、重置倒计时与 `+N 重置额`；切号选号时自动**避开疑似降智账号**并**优先选择带重置额的达标账号**。
2. **一键启停自动守护**：顶部控制栏支持演练模式（Dry-Run）切换与一键启停后台守护，实时显示熔断器健康状态与近 1 小时切号次数。
3. **会话监控与多并发原生续跑**：只读展示 `~/.codex` 近期主用户线程状态（自动过滤 subagent），切号完成后自动为所有因限额或重启被中断的主用户对话执行原生 `codex queue` + `codex://threads/wake` 续聊唤醒。
4. **MSIX 自动升级热恢复**：即使 Windows Store 在后台静默升级了 Codex Desktop 并清理了旧版本目录，切号续跑时也会自动重新发现新版 `codex.exe`，不会中断续聊。
5. **运行日志与可视化风控设置**：内置脱敏实时日志终端、切号历史记录表，以及冷却时间、随机抖动、每小时切号上限、最低额度阈值、指纹检测与 API 号池策略等热更新配置。
6. **本地离线降智指纹检测与全网实况**：集成只读 [ModelDial Live Status](https://modeldial.com/status) 全网 Codex 实况条（零额度消耗），通过官方 `codex.exe exec --ephemeral --ignore-user-config` 发送参考库对齐的 **标准 3 轮 218/233/247 无痕数字探针**（可选 `quick128` 极速档位），在本机离线运行 MIT 开源指纹核（`Ikaleio/lm-detector` WASM 精排 + `xqy2006/ModelTrace` 同回复参考，默认对照 `gpt-6.3-astra`）。账号卡片直观标注 `满血` / `相近` / `边界待复核` / `疑似降智`（点击可查看 Top-3 分数、闭集概率及非指纹辅助遥测），提供 **「测当前号」**、**「一键测未测」**、**「一键测全部」** 与切号后自动首检（多号测试仅在任务空闲时静默执行，测完或停止后安全恢复真实原账号，自动拦截 `__api_service__` 等伪占位 ID）。
7. **Cockpit 运行模式自动识别、API 号池联动与防雪崩保护**：自动只读判断当前处于「单账号切换模式」还是「本地 API 网关代理模式」（绝不读取明文密钥）。处于 API 网关模式时，通过官方 `cockpit-cli-bundled.exe api-service` 自动将所有 **已勾选且未确认降智** 的账号加入 API 号池（`边界待复核` 账号不误踢池，且内置 **API 号池防雪崩保护**：若所有已勾选账号均疑似降智，拒绝将活跃池清空为 0）；界面测试按钮自动切换为 **「网关抽检」 / 「抽检未测池号」 / 「API 池抽检」**，在不切号、不中断正在进行的 API 任务的前提下发探针走本地网关，通过只读 SQLite (`codex_local_access_logs.sqlite`) 精确归因到实际响应的 `account_id`，一旦经 3 轮精排确认疑似降智**立即自动移出 API 池**。
8. **置顶「一键流式复制 + 实时 2FA」录入助手（纯内存 · 不落盘）**：号池工具栏与系统托盘均支持一键唤起独立置顶小窗，支持单条或批量粘贴 `邮箱----密码----TOTP密钥`（兼容 `|` / `Tab` / `otpauth://`），纯 Python 标准库离线计算 RFC 6238 6 位动态验证码与 30 秒倒计时（临过期自动预览下一码），提供 `Space` / 一键顺序复制邮箱 → 密码 → 实时 2FA 并一键同步 Cockpit 新号。密码与 TOTP 种子仅驻留内存、解析后立即清空输入框、关窗自动销毁并清除敏感剪贴板，配合 Cockpit Tools 原生无痕 OAuth 零风控安全入库。

---

## 降智指纹检测与 API 号池联动说明

### 1. 离线降智指纹检测（适配每天手动体检）
- **标准 3 轮 218/233/247 参考库对齐探针**：利用 LLM 在禁止使用代码/工具时凭直觉生成 1–355 随机整数序列的稳定统计偏置（边际频数 Hellinger 特征、分段顺序漂移、位置核、多滞后自相关及 WASM 跨回答精排），默认使用与参考库严格对齐的 `review` 3 轮序列长度（`218 / 233 / 247`，也可在设置中切换 `quick128` 省额档）。仅在 2 轮已达高置信度 `match` 时早停，其余自动补跑第 3 轮以触发真正的 Node WASM 跨回答精排。
- **WASM 精排三档置信度护栏（防误踢池）**：结果细分为 `满血 (match)`、`相近 (near, Top 3)`、`边界待复核 (uncertain)` 与 `疑似降智 (mismatch)`。仅当 **完整 3 轮 WASM 精排完成 + 目标排名跌出 #5 + 分差/闭集概率分离度达标** 时才确认为 `mismatch` 并执行自动降权/移出 API 池；未满 3 轮或排名/分差处于边界的账号标为 **`边界待复核`**，**不会**被自动降权或踢出号池。弹窗同时清晰标注 ModelTrace 辅检为“同回复参考”，避免误读为独立复核。
- **非指纹正交遥测**：除数字序列行为指纹外，同步采集并展示 **单轮平均推理 Token、单轮平均耗时及输出格式异常**（非 ASCII 乱码、字母/单词混入、1–355 越界数字、长度不足）；当辅助遥测偏高或出现格式异常时在指纹详情弹窗内高亮预警，辅助识别静默路由或异常输出。
- **零污染、永久生效与防风控**：单账号模式下每次探测使用官方 `codex.exe exec --ephemeral --ignore-user-config --ignore-rules -s read-only -c model_reasoning_effort="low"`，不写会话记录、不污染桌面端对话列表；默认结果 **永久生效**（`degradation_cache_ttl_min = 0`），只要你不手动重新检测或清空缓存，检测结果一直生效，绝不会因 1 小时过期而把曾降智账号重新放回 API 池。批量测试多号时号间自动叠加随机间隔（默认 `8~13s`）。
- **前置要求**：首次检测会自动下载并 SHA-256 校验 MIT 开源指纹参考库（约 13 MB）到 `data/fingerprint/`，本机需有 Node.js（或 Codex 自带 Node 运行时）运行离线打分脚本。

### 2. Cockpit 运行模式判定、API 号池同步与防雪崩保护
- **单账号切换模式**：`~/.codex/config.toml` 为 `model_provider = "openai"` 且 `auth.json` 为 `chatgpt` OAuth 模式（即使 Cockpit 后台开启了本地 API 监听也不会误判）。此时由守护器按限额自动切号并避开确认疑似降智的账号。
- **本地 API 网关代理模式**：检测到 `~/.codex/config.toml` 指向 Cockpit 本地网关（如 `localhost:8989/v1`）或 `auth.json` 切换为 `apikey` 且 Cockpit 本地网关启用。此时在同步、勾选号池或完成降智测试后，自动把 **已勾选且未确认降智** 的账号维护到 Cockpit API 服务号池中；并可在任务运行期间直接点击 **「网关抽检」 / 「API 池抽检」** 无干扰在线探测池内账号，利用只读 SQLite 日志（`request_diagnostics.client_thread_id`）精准归因到实际响应账号，确认疑似降智立刻移出 API 池。
- **API 号池防雪崩保护**：若因降智过滤导致所有已勾选入池账号都将被移出、活跃 API 号池面临清零为 0 时，系统自动触发 **防雪崩保护**：仅移出用户主动取消勾选/排除的非池内号，保留现有池内成员并在状态栏提示警告，避免整个 API 网关彻底瘫痪或触发单号雪崩（当用户在手动模式下主动取消勾选全部账号时，仍正常允许清空）。

---

## 为什么选择无代理架构？

1. **零代理、零流量劫持（防风控优先）**
   - 不搭建任何本地网关或反向代理，Codex Desktop 所有请求仍直接由官方客户端发往 OpenAI。
   - 不做高频全账号额度轮询：平时完全**被动监听**本地 `~/.codex/` 的 SQLite（只读 URI 模式 `mode=ro`）与会话 rollout 日志尾部，仅在**真正触发切号前**通过 Cockpit CLI 按需刷新排名前列的候选账号。
2. **100% 原生自动提交「继续」（无 UI 点击 / 无 SendKeys 黑魔法）**
   - 通过官方 `codex.exe queue --thread <UUID> --message "继续"` 将续聊指令写入 Codex 原生队列数据库 `~/.codex/queue_1.sqlite`。
   - 再调用已注册的系统原生深链 `codex://threads/wake/<UUID>` 唤醒 Codex Desktop 的私有 `app-server` 自动 `resumeThread` 并消费队列、发起新回合；开启聚焦时自动打开 `codex://threads/<UUID>` 跳转到未完成会话。
3. **CLI 核心纯 Python 3 标准库**
   - 仅运行命令行守护模式时零第三方 pip 依赖，直接运行。

---

## 工作流程

```text
被动监听 ~/.codex/state_5.sqlite + rollout-*.jsonl（只读）
        │
        ▼  检测到守护启动后的新 usage_limit_exceeded（已过滤 subagent）
风控闸门检查（最小切换间隔 / 每小时次数上限 / 连续失败熔断器）
        │
        ▼
读取 Cockpit 缓存额度 → 避开有效期内疑似降智号、优先重置额 → 仅对 Top N 候选按需 --refresh 确认真实余量
        │
        ▼
随机防风控冷却等待（cooldown_before_switch_sec + random jitter）
        │
        ▼
调用 cockpit-cli-bundled.exe account switch codex <target_id> --launch
        │
        ▼
等待新账号绑定成功且新的 codex app-server PID 启动并稳定（post_switch_settle_sec）
        │
        ▼
对所有被限额/重启中断的主用户会话执行 codex.exe queue + codex://threads/wake/<UUID>
  +（可选）切号后对新账号自动执行一次无痕降智首检
```

---

## 命令行（CLI）使用

在项目根目录下使用 PowerShell：

### 1. 环境自检（100% 只读，推荐先跑）

```powershell
.\start-watcher.ps1 -Doctor
```

会检查：
- Cockpit Tools 是否在线（`cockpit-cli-bundled.exe doctor --json`）
- 当前绑定账号与账号池缓存的 5h / 7d 额度（邮箱自动脱敏）
- `codex.exe` 路径与 `codex://` 协议注册状态
- `~/.codex/` 核心只读数据库与最近用户会话线程

### 2. 查看当前状态（100% 只读）

```powershell
.\start-watcher.ps1 -Status
```

### 3. 演练模式（Dry-Run，不真切号、不写入队列）

```powershell
.\start-watcher.ps1 -DryRun
```

### 4. 启动后台静默守护

```powershell
.\start-watcher.ps1 -Background
```

### 5. 查看日志 / 停止守护

```powershell
.\start-watcher.ps1 -Logs
.\start-watcher.ps1 -Stop
```

---

## CLI 子命令（`python -m codex_autoswitch`）

所有功能也可直接通过 Python CLI 调用：

| 命令 | 说明 | 是否修改状态 |
|---|---|---|
| `python -m codex_autoswitch doctor` | 全量环境自检（支持 `--json`） | 否（只读） |
| `python -m codex_autoswitch status` | 查看账号缓存额度、最近线程与守护历史（支持 `--json`） | 否（只读） |
| `python -m codex_autoswitch watch [--dry-run] [--once]` | 启动被动监听守护器（`--once` 仅扫描一轮） | 仅在触发切号时 |
| `python -m codex_autoswitch switch [--thread <UUID>] [--to <account_id>] [--dry-run] [--no-continue]` | 手动单次切号并（可选）原生续聊 | 是（`--dry-run` 除外） |
| `python -m codex_autoswitch wake --thread <UUID> [--message "继续"] [--focus] [--dry-run]` | 单独测试原生 `codex queue` + `codex://threads/wake/<UUID>`（不切号） | 仅写入队列（`--dry-run` 除外） |
| `python -m codex_autoswitch probe [--model gpt-6.3-astra] [--via-gateway] [--sweep] [--json]` | 本地离线降智指纹检测（自动兼容单账号直连模式与 API 网关只读日志归因模式） | 仅更新 `state.json` 健康记录，API 模式下发现降智自动移出池（`--no-save` 除外） |

> 任意子命令均支持 `--config <路径>` 指定自定义配置文件。

---

## 配置说明（`config.json`）

可参考 [config.example.json](config.example.json) 按需调整：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `poll_interval_sec` | `5.0` | 被动监听轮询间隔（秒），仅读本地文件，不发起网络请求 |
| `cooldown_before_switch_sec` | `15.0` | 触发切号前的防风控基础等待时间（秒） |
| `cooldown_jitter_sec` | `10.0` | 附加随机抖动上限（秒），避免固定节拍 |
| `min_switch_interval_sec` | `180.0` | 两次自动切号的最小冷却间隔（秒） |
| `max_switches_per_hour` | `3` | 每小时最大自动切号次数上限 |
| `min_candidate_hourly_percent` | `15` | 目标账号 5 小时剩余额度最低阈值（%） |
| `min_candidate_weekly_percent` | `10` | 目标账号 7 天剩余额度最低阈值（%） |
| `prefer_reset_credits` | `true` | 满足最低额度阈值时，优先选择带可用重置额（`+N 重置额`）的账号 |
| `refresh_top_candidates` | `2` | 切号前仅对缓存排名前 N 的候选按需刷新真实额度 |
| `continue_prompt` | `"继续"` | 自动提交到原生队列的续聊提示词 |
| `proactive_switch_only_percent` | `null` | 可选：空闲主动静默切号阈值。例如设为 `5` 时，若当前无运行中线程且最近完成线程显示 5h 剩余 `<= 5%`，自动静默切号且**不**发送“继续” |
| `allowed_account_ids` | `[]` | 账号白名单（为空表示允许全部账号） |
| `excluded_account_ids` | `[]` | 账号黑名单（跳过指定 `codex_...` 账号） |
| `launch_desktop_on_switch` | `true` | 切号时是否通知 Cockpit 自动重启 Codex Desktop |
| `post_switch_settle_sec` | `5.0` | 检测到新 `app-server` PID 后额外稳定等待时间（秒） |
| `desktop_ready_timeout_sec` | `45.0` | 等待 Codex Desktop 重启就绪超时时间（秒） |
| `wake_retries` | `3` | 触发 `codex://threads/wake/<UUID>` 最大重试次数 |
| `wake_retry_interval_sec` | `6.0` | 每次唤醒后等待队列清空或新回合启动的检查窗口（秒） |
| `focus_thread_window` | `true` | 唤醒时是否同时打开 `codex://threads/<UUID>` 将窗口切到该线程 |
| `continue_all_interrupted_threads` | `true` | 并行运行多个对话时，切号后同时续跑所有被限额或重启中断的主用户对话 |
| `codex_home` | `""` | 自定义 `~/.codex` 路径（留空自动发现） |
| `cockpit_cli_path` | `""` | 自定义 `cockpit-cli-bundled.exe` 路径（留空自动发现） |
| `codex_cli_path` | `""` | 自定义 `codex.exe` 路径（留空自动发现，兼容 MSIX 升级） |
| `state_path` | `"data/state.json"` | 守护状态与切号历史持久化路径 |
| `log_path` | `"data/autoswitch.log"` | 轮转日志路径（永不记录明文 token 或完整邮箱） |
| `degradation_target_model` | `"gpt-6.3-astra"` | 降智指纹检测的对照目标模型 slug |
| `degradation_probe_profile` | `"review"` | 指纹探针长度档位（`"review"`：参考库对齐 3 轮 218/233/247 推荐档；`"quick128"`：极速 128 整数省额档） |
| `degradation_cache_ttl_min` | `0` | 指纹检测结果有效期（分钟，默认 `0` 表示永久有效直至手动重测，不会自动过期回流 API 池） |
| `degradation_avoid_degraded` | `true` | 自动选号时自动降权/避开有效期内判定为疑似降智的账号 |
| `degradation_check_after_switch` | `true` | 切号完成后若新账号无有效指纹缓存，自动无痕首检一次 |
| `degradation_scan_delay_sec` | `8.0` | 一键批量测试多号时的号间基础间隔（秒，自动叠加 0~5s 随机抖动防风控） |
| `modeldial_status_enabled` | `true` | 顶部展示只读 [ModelDial Live Status](https://modeldial.com/status) 全网 Codex 实况条（零额度） |
| `api_pool_auto_sync` | `true` | 自动识别 Cockpit 处于本地 API 网关代理模式时，将勾选且不降智的账号自动同步至 API 号池 |
| `api_pool_remove_excluded` | `true` | 同步 API 号池时自动移出被取消勾选或新测出疑似降智的账号 |
| `api_pool_require_verified` | `false` | 严格模式：仅将已通过指纹实测满血/相近的账号同步至 API 号池 |

---

## 防风控与安全设计

- **历史限额免疫**：守护器启动时记录 `started_at`，只响应启动**之后**新发生的 `usage_limit_exceeded`，绝不会因历史失败记录误切号。
- **过滤 Subagent**：自动跳过子代理线程，仅响应主用户线程（`thread_source = 'user' AND archived = 0`）。
- **单实例锁**：通过锁文件防止误启动多个守护进程争抢切号。
- **去重入队**：调用 `codex queue` 前先检查 `queue_1.sqlite` 是否已有相同续聊消息，避免重复排队。
- **连续失败熔断**：如果连续切号/续聊失败达到阈值，熔断器自动暂停自动切换，需排查原因后再继续。
- **日志脱敏**：所有邮箱均以 `u***@domain` 格式输出，绝不读取或打印 OAuth Token。

---

## 常见问题排查

1. **`doctor` 提示 Cockpit Tools 未连接**
   - 请先启动 **Cockpit Tools** 桌面应用，确认其处于运行状态后重新运行 `.\start-watcher.ps1 -Doctor`。
2. **`codex://` URI 未注册**
   - 请先正常启动一次官方 **Codex Desktop**（Windows Store / MSIX 版本），让其自动注册 `HKCU\Software\Classes\codex`。
3. **切号后同一线程如果报 `encrypted_content` 校验错误怎么办？**
   - OpenAI Responses API 的加密推理块可能与原账号绑定。若遇到特定旧线程跨账号无法续聊，可在新账号下开启新线程继续，或结合 `proactive_switch_only_percent` 在任务空闲间隙提前静默切号，避免在单回合中途触发限额。
4. **如何单独测试原生续聊是否生效（不切号）？**
   - 找一个测试线程 UUID，先用 `--dry-run` 验证：
     ```powershell
     python -m codex_autoswitch wake --thread <UUID> --dry-run
     ```
   - 确认无误后再去掉 `--dry-run` 执行一次真实唤醒。
5. **在 Cockpit 本地 API 网关模式下如何测账号是否降智？**
   - 直接点击号池右上角 **「网关抽检」** 或 **「API 池抽检」** 即可：探针会通过正在运行的本地 API 网关无痕发出（**零切号、不中断正在进行的 API 任务**），助手以只读模式查询 `~/.antigravity_cockpit/codex_local_access_logs.sqlite` 精准归因出实际响应账号并离线打分，测出疑似降智后立即自动移出 API 池。若想点名测试池外或之前被踢出的特定账号，等任务空闲时切回单账号模式测完再切回 API 模式即可。

---

## 致谢与许可说明

- 本项目源码以 **MIT License** 开源（见 [LICENSE](LICENSE)）。
- 本地离线模型指纹打分核及参考库来自 MIT 开源项目 [Ikaleio/lm-detector](https://github.com/Ikaleio/lm-detector) 与 [xqy2006/ModelTrace](https://github.com/xqy2006/ModelTrace)。
- 顶部全网 Codex 实况条数据来自只读公开接口 [ModelDial Live Status](https://modeldial.com/status)（独立第三方观测信号，与本机实测结果相互隔离）。
