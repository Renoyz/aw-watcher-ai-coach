# ActivityWatch AI Coach

**语言：** [English](README.md) | 简体中文

ActivityWatch AI Coach 是一个本地优先的 ActivityWatch 工作教练：规则 + 可选 LLM 分类、模式分析、主动检测、后台摘要与任务感知。

## 功能概览

- 读取本地 ActivityWatch 的窗口、AFK 和可选浏览器事件。
- 使用纯规则、混合 AI 或 OpenAI 兼容后端进行活动分类。
- 生成今日状态、日报和周报。
- 支持可选后台 daemon 和交互式 Web 仪表盘。
- 跟踪语义上下文、进程上下文、Git 上下文、任务信号和可选截图。
- 通过 inbox 与 policy gate 提供主动辅助。

## 环境要求

- Python 3.9 或更新版本。
- 本地已运行 ActivityWatch（`aw-server`、`aw-watcher-window`、`aw-watcher-afk`）。
- 可选：OpenAI 兼容 API key，用于 hybrid 或 LLM 功能。
- Windows 下可选：Git 和 PowerShell，用于上下文采集和通知。

## 开发安装

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev,ai,screenshot,web]"
```

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev,ai,screenshot,web]"
```

## 快速开始

```bash
aw-coach doctor          # 环境诊断
aw-coach health          # daemon / 推送 / 调度健康概览
aw-coach status          # 今日概览
aw-coach state           # 实时语义状态（需 daemon）
aw-coach report          # 日报
aw-coach report --full   # 含 AI 建议
aw-coach insights today  # 日终额外观察
aw-coach inbox list      # 查看待处理行动项
aw-coach messages list   # 查看晨报、摘要和日报消息
aw-coach task list       # 今日任务分布
aw-coach task timeline today
aw-coach task explain today
aw-coach task content today --json
aw-coach task rebuild yesterday
aw-coach debug-day yesterday
aw-coach serve           # 统一视觉工作台（默认 http://127.0.0.1:5601）
```

如果 `aw-coach` 不在 `PATH` 中：

```bash
PYTHONPATH=src python -m aw_coach.cli doctor
```

## 后台服务

直接运行 daemon：

```bash
aw-coach-daemon
```

开发目录运行时，建议让启动脚本或 service 使用项目 venv：

```bash
PYTHONPATH=src .venv/bin/python -m aw_coach.daemon
```

Windows 自启动：

```powershell
aw-coach service install
aw-coach service start
aw-coach service status
aw-coach service logs --lines 50
aw-coach service stop
aw-coach service uninstall
```

安装器会先尝试 Windows Task Scheduler。如果普通用户权限无法注册计划任务，会回退到当前用户的 Run key。

## 配置

默认路径：

```text
~/.config/activitywatch/aw-watcher-ai-coach.toml
```

示例：

```toml
[ai]
backend = "hybrid"   # rule_only | hybrid | openai
max_remote_classifications_per_hour = 8  # 设为 0 可关闭小时远程细化

[ai.openai]
api_key = "${DEEPSEEK_API_KEY}"
model = "deepseek-v4-flash"
base_url = "https://api.deepseek.com/v1"

[analysis]
live_activity_freshness_seconds = 120
heartbeat_gap_tolerance_seconds = 10

[policy]
quiet_hours_enabled = true
quiet_hours_start = "22:00"
quiet_hours_end = "08:00"

[report]
instant_summary_interval_hours = 2
background_ai_summary = false   # 灰度开启后台 LLM 叙事摘要
daily_report_time = "21:00"          # 投递一次暂定日报
daily_report_finalize_time = "09:00" # 次日上午静默封版
morning_brief_time = "09:00"
notification_budget_exempt_kinds = ["summary", "daily_report", "morning_brief"]
hourly_backfill_hours = 168      # daemon 重启后最多回填最近 7 天完整小时
llm_timeout_seconds = 90

[report.delivery]
instant_summary = "notify"   # notify | inbox | both | off
daily_report = "notify"
morning_brief = "inbox"
medium_signal = "inbox"
high_severity_signal = "notify"
task_confirm = "inbox"
task_confirm_min_minutes = 10
task_confirm_daily_limit = 3

[tasks]
enabled = true
project_roots = ["~/projects", "~/下载/activitywatch"]

# 摘要、晨报和日报启用后始终保存在 30 天消息流中。对这些信息型消息，
# `inbox` 表示仅写消息流，`notify`/`both` 还会发送桌面通知；行动型信号
# 继续进入 inbox，并按任务和内容进行语义去重。

[context_capture]
enabled = true
interval_seconds = 60
command_args_mode = "summary"  # off | summary | full
capture_cwd = true
capture_git = true

[screenshot]
enabled = false    # 默认关闭，保护隐私

[vision]
enabled = false
provider = "openai_compatible"
api_key = "${KIMI_API_KEY}"
base_url = "https://api.moonshot.cn/v1"
model = "kimi-k2.7-code"
timeout_seconds = 90
max_tokens = 4096
temperature = 0.1
interval_minutes = 10
max_per_hour = 6
max_per_day = 72
min_confidence = 0.55
```

调度间隔会以 SQLite 中最后一次实际尝试为基准，daemon 重启不会触发提前调用。
`aw-coach health` 和视觉工作台会展示调用数、耗时、Request ID 与脱敏错误分类，
但仍不保存原始截图。

默认 `hybrid` 后端在未配置 `ai.openai.api_key` 时仍保持本地优先：不会发起外部 AI 调用，而是回退到纯规则分类。

## CLI 速查

| 命令 | 说明 |
| --- | --- |
| `aw-coach inbox list/dismiss/accept/archive-all` | 待处理行动项 |
| `aw-coach messages list/read/read-all` | 晨报、摘要和日报消息流 |
| `aw-coach insights DATE [--rebuild --json]` | 日终后台额外观察 |
| `aw-coach task list/timeline/explain/content/rebuild/confirm/set/clear/review` | 任务时间轴、主要工作内容、回放与校准 |
| `aw-coach debug-day DATE` | 原始切片、规则和任务会话的回放诊断 |
| `aw-coach repair-history --from DATE [--to DATE] [--apply]` | 预览/执行 Focus v2 与任务账本历史修复 |
| `aw-coach serve` | 统一视觉工作台、视觉证据、纠错、行动中心与日报入口 |
| `aw-coach cost` | LLM 成本统计 |
| `aw-coach health` | daemon、推送与调度健康概览 |
| `aw-coach config show/set/path` | 配置管理 |
| `aw-coach service install/start/stop/status/logs/uninstall` | Windows 服务管理 |

`aw-coach serve` 是统一的交互入口，默认在 `127.0.0.1:5601` 启动。首页以融合工作阶段为
主时间线，ActivityWatch 原始记录按需分页加载；阶段详情会区分窗口、任务和结构化视觉证据，
并支持关键标记、分类纠正、撤销、行动中心和文件日报。同一认证会话可访问
`legacy.html` 回退到旧仪表盘。

常驻 daemon 仍为通知详情提供后台报告服务；启动后会把权限为 `0600` 的一次性访问地址写入
`~/.local/share/activitywatch/aw-watcher-ai-coach/reports/.dashboard-url`。

## 隐私说明

这个工具优先使用本地数据，但仍然会处理敏感的本机活动元数据。

- ActivityWatch 事件数据保留在本地 ActivityWatch 数据库中。
- AI 调用由配置中的后端决定。配置 API key 后，hybrid 可能发送低置信度活动元数据；rule-only 始终留在本地。
- 工作内容增强最多向所配置的远程 LLM 发送 3 条、每条 120 字的 OCR 片段；不会发送原始截图、图片路径或完整 OCR 文本。
- 本地报告服务使用一次性引导地址和仅限 localhost 的会话 Cookie。
- 教练本地状态保存在 `~/.local/share/activitywatch/aw-watcher-ai-coach/`，权限仅限当前用户。
  Windows 下应用会设置当前用户 ACL；若设置失败，应用继续运行，并在日志、`doctor` 和 `health` 中显示 `permissions: warning`。
  数据库 schema 升级前，会在同目录生成带时间戳的 `aw-coach.db.bak-vN-*` 一致性备份。
- 旧 AI 队列中已处理记录会清理，未处理记录保留 7 天，语义状态快照保留 30 天，投递日志保留 90 天；旧版本单独持久化的 OCR 字段会被脱敏清除。
- 上下文采集只保存本地 cwd、Git repo/branch 和命令摘要，不读取文件内容。
- 截图分析是可选功能，默认关闭。
- 只有显式开启截图和远程视觉后，截图才会在内存中发送到配置的视觉端点。
  原始图片不写入磁盘或 SQLite；为了在证据详情中可追溯识别结果，系统会把视觉端点返回的原始
  `message.content` JSON 及其结构化字段保存在本机 SQLite。这些字段可能包含模型识别到的屏幕文字。
- 视觉密钥与 `ai.openai.api_key` 完全独立，不会回退使用 DeepSeek/OpenAI 文本模型密钥。
- 内置规则可以把敏感上下文标记为 `skip_screenshot`。
- 不要提交本地数据库、报告、截图、日志或密钥。

## 开发检查

```bash
./scripts/verify.sh
```

## GitHub 工作流

- `main` 是稳定默认分支。
- 功能开发放在 topic branch。
- 大改动使用 Draft PR。

详见 `AGENT.md` 与 `doc/` 中的设计文档。
