# ActivityWatch AI Coach

**Language:** English | [简体中文](README.zh-CN.md)

ActivityWatch AI Coach is a local AI work memory for technical knowledge workers. It
reconstructs real work, produces traceable daily and weekly reports, and adds coaching
only when useful.

## What It Does

- Reads local ActivityWatch window, AFK, and optional browser events.
- Classifies work activity with rule-only, hybrid, or OpenAI-compatible backends.
- Generates fact-backed status, daily, and weekly reports with editing and revisions.
- Runs an optional background daemon and web dashboard.
- Tracks semantic context, process context, Git context, task signals, and optional screenshots.
- Provides proactive assistance through an inbox and policy gate.

## Requirements

- Python 3.9 or newer.
- ActivityWatch running locally.
- Optional: an OpenAI-compatible API key for hybrid or LLM-backed features.
- Optional on Windows: Git and PowerShell for context capture and notifications.

## Install For Development

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev,ai,screenshot,web]"
```

On Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev,ai,screenshot,web]"
```

## Quick Start

```bash
aw-coach doctor
aw-coach health
aw-coach status
aw-coach state
aw-coach report
aw-coach report --ai
aw-coach weekly --start 2026-07-14
aw-coach privacy review
aw-coach insights today
aw-coach inbox list
aw-coach messages list
aw-coach task list
aw-coach task timeline today
aw-coach task explain today
aw-coach task content today --json
aw-coach task rebuild yesterday
aw-coach debug-day yesterday
aw-coach serve           # Unified visual workbench (http://127.0.0.1:5601)
```

If `aw-coach` is not on `PATH`, run with `PYTHONPATH=src`:

```bash
PYTHONPATH=src python -m aw_coach.cli doctor
```

## Background Service

Run the daemon directly:

```bash
aw-coach-daemon
```

When running from a development checkout, point the service or wrapper at the
project virtualenv:

```bash
PYTHONPATH=src .venv/bin/python -m aw_coach.daemon
```

On Linux or Windows, install and inspect per-user autostart:

```powershell
aw-coach service install
aw-coach service start
aw-coach service status
aw-coach service logs --lines 50
aw-coach service stop
aw-coach service uninstall
```

Linux uses `systemd --user`. The Windows installer first tries Task Scheduler and falls
back to the current-user Run key when registration is denied.

## Configuration

Default path:

```text
~/.config/activitywatch/aw-watcher-ai-coach.toml
```

Example:

```toml
[ai]
backend = "hybrid"   # rule_only | hybrid | openai
max_remote_classifications_per_hour = 8  # 0 disables remote hourly refinement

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
background_ai_summary = false
daily_report_time = "21:00"          # provisional report, delivered once
daily_report_finalize_time = "09:00" # next-morning silent finalization
morning_brief_time = "09:00"
notification_budget_exempt_kinds = ["summary", "daily_report", "morning_brief"]
hourly_backfill_hours = 168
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

# Summaries, morning briefs, and daily reports are always kept in the 30-day
# message feed when enabled. For those informational kinds, `inbox` means
# feed-only; `notify` and `both` also send a desktop notification. Actionable
# signals continue to use the inbox with semantic deduplication.

[context_capture]
enabled = true
interval_seconds = 60
command_args_mode = "summary"  # off | summary | full
capture_cwd = true
capture_git = true

[screenshot]
enabled = true
consent_version = 0 # use `aw-coach privacy review` to accept the current disclosure
interval_minutes = 10
max_per_hour = 6
max_per_day = 72
min_diff_ratio = 0.02

[screenshot.environment]
# `auto` uses the daemon environment first, then the systemd user manager.
# Use `explicit` with the two overrides only for unusual multi-seat setups.
source = "auto" # auto | process | systemd | explicit
display = ""
xauthority = ""
refresh_seconds = 30

[vision]
enabled = false
provider = "openai_compatible"
api_key = "${KIMI_API_KEY}"
base_url = "https://api.moonshot.cn/v1"
model = "kimi-k2.7-code"
timeout_seconds = 90
max_tokens = 4096
temperature = 0.1
min_confidence = 0.55
# Conservative preflight estimate for image/prompt input.
estimated_input_tokens = 8192
# Keep false unless you intentionally accept incomplete USD budget accounting.
allow_unpriced = false
```

The interval is enforced against the latest persisted attempt, so daemon restarts
do not trigger an early request. `aw-coach health` and the visual workbench report
attempt counts, latency, request IDs, and safe error categories without storing
the source screenshot. Remote vision is blocked before HTTP when its model has no
configured price or the monthly budget cannot cover the conservative estimate.
Setting `vision.allow_unpriced = true` is an explicit exception: token usage remains
visible, but the USD total is marked partial. After three remote failures, a
persistent 15/30/60-minute circuit breaker prevents repeated requests while local
OCR continues. On Linux, the user service is tied to
`graphical-session.target`; `source = "auto"` also repairs a missing or stale X11
environment from the systemd user manager without hard-coding a display number.
Configure the provider's current input/output rates under
`cost.model_pricing.<model>`; do not copy stale example prices.

With the default `hybrid` backend, the classifier stays local-only until
`ai.openai.api_key` is configured. Without an API key it falls back to rule-only
classification instead of making external calls.

## CLI Reference

| Command | Purpose |
| --- | --- |
| `aw-coach inbox list/dismiss/accept/archive-all` | Actionable assistance inbox |
| `aw-coach messages list/read/read-all` | Informational message feed |
| `aw-coach insights DATE [--rebuild --json]` | End-of-day background observations |
| `aw-coach task list/timeline/explain/content/rebuild/confirm/set/clear/review` | Task timeline, concrete work content, replay, and calibration |
| `aw-coach debug-day DATE` | Replay diagnostics for raw slices, rules, and task sessions |
| `aw-coach repair-history --from DATE [--to DATE] [--apply]` | Dry-run/apply Focus v2 and task-ledger repair |
| `aw-coach serve` | Unified visual timeline, evidence, corrections, action center, and reports |
| `aw-coach cost` | LLM cost statistics |
| `aw-coach health` | Daemon, delivery, and schedule health |
| `aw-coach config show/set/path` | Configuration management |
| `aw-coach privacy status/review/revoke` | Review, record, or revoke local sampling consent |
| `aw-coach service install/start/stop/status/logs/uninstall` | Linux/Windows user service management |

`aw-coach serve` is the canonical interactive entry point and listens on
`127.0.0.1:5601` by default. It uses fused work stages as its primary timeline,
lazily paginates raw ActivityWatch events, and includes visual evidence, key markers,
corrections, undo, the action center, and an editable report with conflict-safe automatic
revisions, generated candidates, restore, and Markdown download. `legacy.html` remains
available in the same authenticated session as a rollback view.

The daemon keeps its background report server for notification details. At startup,
it writes a mode-`0600` one-time launch URL to
`~/.local/share/activitywatch/aw-watcher-ai-coach/reports/.dashboard-url`.

## Privacy Notes

This tool is local-first, but it can still process sensitive local activity metadata.

- ActivityWatch event data stays in your local ActivityWatch database.
- AI calls are controlled by the configured backend. Hybrid mode can send uncertain
  activity metadata when an API key is configured; rule-only stays local.
- Tesseract is used opportunistically and retains at most three bounded OCR fragments.
  Static duplicate frames are rejected before OCR or remote vision.
- Reports start from a local fact skeleton. AI polish may only cite supplied fact IDs;
  unknown facts and novel numbers are rejected with deterministic fallback.
- Local report servers use a one-time bootstrap URL and a localhost session cookie.
- Local coach state is stored under
  `~/.local/share/activitywatch/aw-watcher-ai-coach/` with user-only permissions.
  On Windows the app applies current-user ACLs; if that operation fails, the app continues
  and reports a `permissions: warning` through logs, `doctor`, and `health`.
  Before a schema upgrade, the SQLite database is copied to a timestamped
  `aw-coach.db.bak-vN-*` backup in the same directory.
- Legacy processed AI queue rows are removed, unprocessed rows expire after 7 days,
  semantic-state snapshots expire after 30 days, and delivery logs after 90 days.
  Standalone OCR fields persisted by older releases are redacted.
- Context capture stores local cwd, Git repo/branch, and a command summary only;
  it does not read file contents.
- Local screenshot sampling stays inactive until every new or upgraded user accepts the
  current versioned disclosure. Consent can be revoked at any time.
- Remote vision remains disabled by default as a separate opt-in. When both consented
  local capture and remote vision are explicitly enabled, the
  screenshot is sent in memory to the configured vision endpoint. Raw images are
  not written to disk or SQLite. For evidence review, the endpoint's original
  `message.content` JSON and its normalized fields are stored in local SQLite and
  may contain screen text recognized by the model.
- Vision credentials are independent from `ai.openai.api_key` and never fall back to
  the DeepSeek/OpenAI text-model credential.
- Built-in rules can mark sensitive contexts as `skip_screenshot`.
- Do not commit local databases, reports, screenshots, logs, or secrets.

## Local activity coverage and trends

`aw-coach evidence quality YYYY-MM-DD --json` shows AFK gaps, session matches,
project and task coverage, and visual evidence quality. Missing AFK evidence
retains the observed window time and marks presence as unknown. Daily replay
uses only confirmations matching the original session. The first writable
open backs up older databases before upgrading to schema 23.

`aw-coach evidence trends --days 7 --as-of YYYY-MM-DD --json` compares two
equal periods. Use 30 for longer periods or add `--project NAME` to restrict
activity to attributed sessions. Missing days stay separate. The authenticated
dashboard loads this comparison on demand. These queries use loopback reads
and do not generate summaries. `aw-coach cost` separates settled charges from
pending requests and estimates held for uncertain outcomes.

## Development Checks

```bash
./scripts/verify.sh
```

## GitHub Workflow

- `main` is the stable default branch.
- Feature work should happen on topic branches.
- Use draft pull requests for large changes.

See `AGENT.md` and the design documents in `doc/` for deeper implementation notes.
