# AW Coach 工作记忆 · 第二、三阶段

在[第一阶段](MEMORY_PHASE1.md)的隔离副本根目录执行。这里用 demo 举例。所有命令支持 `--json`。功能按需运行，没有定时采集、远程模型调用、正式日报写入或设备操作。

## 常用操作

已导入资料时可直接查询。使用机器本地时间，截止日含当天。

```bash
./aw-coach memory resume --project demo --limit 3
./aw-coach memory search 录包 --project demo --as-of 2026-12-19
./aw-coach memory show TASK_ID --as-of 2026-12-19
./aw-coach memory weekly --project demo --from 2026-12-13
```

- 把 TASK_ID 换成检索结果中的 `t-…`。resume 优先列出有下一步或失败记录的未完成候选，其他位置按更新时间排列。助手摘要只表示会话中的说法。时间线会显示原始事件 ID，JSON 还提供本地会话与轮次标识。
- search 支持中文短词、工程标识、任务 ID、提交哈希、模块名与手工决策。SQLite 支持时使用 FTS5 trigram，短词与不支持的环境走子串匹配。提交单列，包括尚未归属的提交。用 `--json` 查看完整的 commits[].id 和 tasks[].refs。
- weekly 从指定日开始，最多七天，截到今天。按任务 ID 汇总窗口内变化，展示截至周末的状态。文本优先显示有决定、验证或下一步的 12 项，JSON 包含所有候选及本周变化 ID。正式周报和人工修订不受影响。

## 更新数据

在私有数据目录的 projects.json 中登记项目和准确的工作树根目录。先更新 Git，再导入相同时间段的 Codex 摘要，最后刷新活动时间。下例使用七个完整自然日，也可指定 `--from YYYY-MM-DD --to YYYY-MM-DD`。只给起始日时，除 weekly 外均只处理当天。

```bash
./aw-coach memory index --project demo --days 7
./aw-coach memory codex --project demo --days 7 --dry-run
./aw-coach memory codex --project demo --days 7
./aw-coach memory hours --project demo --days 7 --refresh
./aw-coach memory hours --project demo --days 7
```

只有显式运行 codex 才读取本机 ~/.codex/sessions 的 JSONL。先检查会话头，再核对轮次的工作目录，排除带 forked_from_id 的会话。以轮次结束日归档。根据日期和文件修改时间筛选，重读候选文件，以仓库、会话和轮次组成稳定键去重。末行不完整时等待下次导入。重复导入保留已有摘要和纠正，不会自动重写历史摘要或补上迟到的提交关联。status 反映 Git 导入情况。

按项目内显式工单号或同一会话内明确的继续指令合并。其他轮次先保留为候选。只把明确提交语句中能唯一定位的本人提交作为自动版本依据，其他提交引用列在 context_refs。当前目录只能说明会话的启动上下文，工作内容可能涉及别的工作树。工具不读取完整 Git 补丁，不保存完整对话或工具输出。摘要有长度限制和常见敏感字段过滤，仍可能含内部信息。仅在本机私有目录保管索引、备份和预览。

## 确认和纠正

以下是独立示例，使用实际 ID 替换占位符。更改会写入试点库。

```bash
./aw-coach memory note TASK_ID decision "选择保留旧格式，兼容存量设备"
./aw-coach memory note TASK_ID next "核对目标板上的异常恢复记录"
./aw-coach memory note TASK_ID done "已人工确认完成"
./aw-coach memory link EVIDENCE_ID TASK_ID
./aw-coach memory unlink EVIDENCE_ID TASK_ID
./aw-coach memory split EVENT_ID TASK_ID
./aw-coach memory undo CHANGE_NUMBER
```

- link 把一条证据移到目标任务。unlink 解除归属。split 把任务内的一条会话、备注或测试事件移到新任务。undo 使用输出中的 change 数字撤销该证据最近一次修改。修正可追溯到证据和目标任务均已存在的日期，按日期回看采用更正后的归属。事件按发生时间过滤，无法重现某一时刻尚未收录的资料缺口。
- 人工下一步优先于助手建议。手工完成不生成测试结论。新进展可以重开，未解决的验证失败仍可见。若归属发生变化，重新刷新相应日期的活动时间。

## 按版本验证

```bash
./aw-coach memory junit TASK_ID /absolute/path/junit.xml --scope unit \
  --commit COMMIT_SHA --clean --at 2026-12-19T15:30:00
```

使用本机 CTest 的 JUnit XML 和实际运行时间。仅当能确认测试输入与该提交一致时传入 `--clean`，该参数由操作者声明。先通过 link 或明确提交记录关联本人版本。提交需能在运行时已存在的索引中唯一定位。缺少版本依据、零用例、跳过、用例数不符或执行状态未知均不能给出通过结论。失败细节保留在事件中。按范围和版本取最近结果，旧版结果显示 stale。单项通过不代表已部署、设备验收或任务完成。

## 时间核对

```bash
./aw-coach memory assign TASK_ID --start 2026-12-18T10:00:00 --stop 2026-12-18T10:20:00
./aw-coach memory unassign ASSIGNMENT_NUMBER
```

hours 展示整机有效活动，试点按单项目使用。刷新只读本机 ActivityWatch，按日裁剪合并切片，扣除离开及排除项。只在前台 Codex、工作目录和唯一任务时间窗均匹配时自动归属。并行冲突、缺失上下文都留在未归属。手工区间左闭右开，只覆盖有效活动，与已有手工区间重叠时需先撤销。刷新保留手工修正。每天各任务秒数加未归属秒数等于有效总秒数。available 为 false 表示没有该日的缓存。

## 验证与回退

回归入口为 `tests/test_work_memory.py` 和 `tests/test_memory.py`。停止使用副本即可退出试点。替换索引前先备份当前 memory.sqlite，保留人工记录。退回早期副本后，新产生的备注和纠正只存在于备份中。此阶段尚未接入 Web、日报 Skill 或后台调度。
