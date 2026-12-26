# AW Coach 工作记忆 · 第一阶段

在开发副本根目录运行 `./aw-coach`。这个入口只开放 memory 命令。PATH 中原有的 aw-coach 和已启动的守护进程仍然使用原代码。这里的提醒修复不会改变正在运行的服务。

## 快速使用

```bash
./aw-coach memory status
./aw-coach memory evidence --project demo --from 2026-12-13 --to 2026-12-19 --grouped
./aw-coach memory evidence --project demo --days 7 --author self --json
./aw-coach memory index --project demo --days 7 --dry-run
./aw-coach memory index --project demo --days 7
./aw-coach memory audit --from 2026-11-20 --to 2026-12-19 --json
```

日期按机器本地时区计算，两端均包含。默认最近 7 个完整自然日，排除今天。仅传 --from 时查看一天。可用 --to 和 --days 指定以某日结束的区间。每个命令均支持 --json。

## 数据和权限

- 启动脚本默认使用 `~/.local/state/aw-coach-memory-p1`。可用 AW_COACH_MEMORY_DIR 覆盖。解释器取 PYTHON、项目 .venv 或该目录的 interpreter 文件。直接调用 Python 包时请显式设置 AW_COACH_MEMORY_DIR，否则采用 Coach 数据目录下的 memory 子目录。
- 在试点数据目录创建 `projects.json`，内容为项目名到 Git 工作树绝对路径的映射，例如 `{"demo":"/path/to/repo"}`。只索引显式指定的项目。Git 需支持 --since-as-filter。没有仓库或配置时查看 status 仍然可用。
- memory.sqlite 独立于 Coach 主数据库。index 只读取 HEAD 和本地分支，按提交时间过滤。每次重新枚举时间窗，按 Git 公共目录与完整提交 ID 去重，仅对新提交读取路径。合并提交与第一父提交比较。保存路径总数与前 30 个路径，不保存补丁和文件内容。游标的日期是已成功扫描的最晚结束日，不能说明此前所有日期均已覆盖。只追加历史证据，不因分支被删除而清除已有提交。
- self 表示作者邮箱与导入时的 Git user.email 匹配。other 代表其他作者，unknown 代表信息不足。使用摘要标识作者。更改本人邮箱后应对相关日期重新运行 index。相同作者和标题只在 --grouped 视图中折叠，JSON 中 commits 可展开核对各版本。提交数量不能推算工时、完成度或真机验证结果。
- 标题与路径经过常用网址、邮箱、IPv4 和部分密钥格式过滤，仍可能含内部信息。仅限本机使用，保留私有目录权限。不要提交本地配置、备份、索引和真实回放数据。

## 解读审计

审计对本机 127.0.0.1:5600 的 ActivityWatch 执行只读查询，用现有规则和日快照逻辑重放。若存在 baseline 子目录，读取其中的 aw-coach.db 与配置副本，否则只读本机 Coach 数据库和配置。试点备份是固定时点，之后的日期可能只有 ActivityWatch 数据。自定义分类规则沿用现有规则加载器。命令不生成报告、不调用远程模型、不补写会话。自动化读取 JSON 时要检查每一天的 reasons 和 failed_sources。

| 标记 | 含义 |
|---|---|
| no_activity / no_eligible_activity | 没有活动切片，或全部因离开、规则和活动类别被排除 |
| no_trusted_identity | 可用切片中没有达到置信度标准的明确任务 |
| live_identity_not_reconstructed | 实时快照曾有高置信度标识，原始切片重放没有对应可信标识 |
| segments_below_120s | 有可信切片，但连续会话未达到保留阈值 |
| missing_ledger_cause_unconfirmed | 实时或重放有记录但账本为空，历史写入原因待查 |
| empty_replay_would_erase_records / ledger_differs | 空结果覆盖风险，或重放条数、时长与账本不一致 |
| source_unavailable / incomplete_source / replay_failed | 数据源不可用、部分来源读取失败或重放失败，应结合当日错误标记核对 |

## 变更与回退

长期未知模式仅产生调试诊断。明确的调试循环、测试和截图检测仍沿用原逻辑。明日卡最多展示三条来自可靠工作片段的明确下一步。只展示五项主要成果的限制不再截断其他片段的待办。重放无可靠会话时保留原账本与汇总，活动会话保护仍有效。已生成或人工编辑的日报不会被自动重写。

回退仅需停用副本入口。试点没有安装定时任务或替换原服务。增量导入发生错误后修复原因并重试相同时间段，可通过 status 查看上次导入状态。重新生成索引前保留原数据库备份。
