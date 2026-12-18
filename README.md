# Codex AutoSwitch — Codex Desktop 无代理自动切号与原生续聊助手

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows)](https://github.com/moonrzz/codex-autoswitch/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/badge/License-MIT-10B981)](LICENSE)

面向 **Windows + Codex Desktop + Cockpit Tools** 的无代理多账号自动切号与原生续跑工具：提供 **现代桌面应用（Edge WebView2 + 系统托盘）** 与纯标准库 CLI 守护器。  
当当前账号 5 小时额度耗尽时，自动按风控节奏冷却、调用 Cockpit Tools 切换至高余量候选号，并通过 Codex 原生队列与深链自动跳转并继续未完成对话——**全程零本地 API 代理网关、100% 官方直连 OpenAI**。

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

1. **号池自动同步与手动勾选**：每 30 秒自动同步 Cockpit Tools 本地缓存（零额外 OpenAI API 请求），支持通过复选框自由勾选参与自动切号的账号（`手动勾选` / `自动纳入新号`），实时展示 5h / 7d 剩余额度与重置倒计时，支持单号 / 池内按需刷新与一键手动切号。
2. **一键启停自动守护**：顶部控制栏支持演练模式（Dry-Run）切换与一键启停后台守护，实时显示熔断器健康状态与近 1 小时切号次数。
3. **会话监控与原生唤醒**：只读展示 `~/.codex` 近期主用户线程状态（自动过滤 subagent），支持直接发起原生 `codex queue` + `codex://threads/wake` 续聊唤醒。
4. **MSIX 自动升级热恢复**：即使 Windows Store 在后台静默升级了 Codex Desktop 并清理了旧版本目录，切号续跑时也会自动重新发现新版 `codex.exe`，不会中断续聊。
5. **运行日志与可视化风控设置**：内置脱敏实时日志终端、切号历史记录表，以及冷却时间、随机抖动、每小时切号上限、最低额度阈值、托盘行为等热更新配置。
6. **账号降智指纹检测与选号避让**：集成只读 [ModelDial Live Status](https://modeldial.com/status) 全网 Codex 实况条（零额度消耗），支持通过官方 `codex.exe exec --ephemeral --ignore-user-config` 发送无痕数字探针，并在本机离线运行 MIT 开源指纹核（`Ikaleio/lm-detector` + `xqy2006/ModelTrace`）比对目标模型（默认 `gpt-6.3-astra`）。账号卡片直观标注 `满血` / `相近` / `疑似降智`，自动切号时优先避开疑似降智号；支持 **「测当前号」**、**「一键测未测」**、**「一键测全部」** 与切号后自动首检（多号测试仅在任务空闲时静默执行，测完自动恢复原账号）。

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
读取 Cockpit 缓存额度 → 仅对 Top N 候选按需 --refresh 确认真实余量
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
codex.exe queue --thread <UUID> --message "继续"
  + 打开 codex://threads/wake/<UUID>（重试直至队列清空或新 turn 启动）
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
| `python -m codex_autoswitch probe [--model gpt-6.3-astra] [--effort low] [--json]` | 对当前绑定账号运行无痕数字探针并在本机离线进行降智指纹打分 | 仅更新 `state.json` 健康记录（`--no-save` 除外） |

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
| `focus_thread_window` | `false` | 唤醒时是否同时打开 `codex://threads/<UUID>` 将窗口切到该线程 |
| `codex_home` | `""` | 自定义 `~/.codex` 路径（留空自动发现） |
| `cockpit_cli_path` | `""` | 自定义 `cockpit-cli-bundled.exe` 路径（留空自动发现） |
| `codex_cli_path` | `""` | 自定义 `codex.exe` 路径（留空自动发现，兼容 MSIX 升级） |
| `state_path` | `"data/state.json"` | 守护状态与切号历史持久化路径 |
| `log_path` | `"data/autoswitch.log"` | 轮转日志路径（永不记录明文 token 或完整邮箱） |
| `degradation_target_model` | `"gpt-6.3-astra"` | 降智指纹检测的对照目标模型 slug |
| `degradation_cache_ttl_min` | `1440` | 单账号指纹检测结果缓存有效期（分钟，默认 24 小时，适配每天手动测试） |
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
