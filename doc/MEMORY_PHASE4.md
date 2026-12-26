# AW Coach 研发专题与交付追踪

在隔离副本根目录运行 `./aw-coach memory`。数据沿用[本地任务](MEMORY_PHASE23.md)和[飞书通知](MEMORY_PHASE35.md)。查询默认离线，不启动模型、后台任务或飞书同步。AI 专题是一种可撤销的阅读视图，正式归属、测试和工时另行维护。

## 日常使用

用当前 Codex 会话调用 `$aw-work-memory`。例如「恢复 demo 昨天的工作」「分析最近七天参数管理的会话和提交，更新研发专题」「追踪这张 Bug 还缺哪些验证」。新 Skill 安装后，已有会话如果尚未发现它，可在新会话调用，或直接使用 CLI。

```bash
./aw-coach memory resume --project demo
./aw-coach memory topics --project demo
./aw-coach memory pending --project demo
./aw-coach memory trace TOPIC_ID --project demo --as-of 2026-12-19
./aw-coach memory review --project demo
```

- `resume` 保留原有本地任务和飞书待确认区，另列最多三个未完成专题。每个专题选一个稳定的本地任务作为中心。共用一份文档、多个会话或一个模块都不会导致连锁合并。
- `trace` 接受专题 ID 或只属于一个专题的成员 ID。使用 `--json` 取得完整 SHA、证据 ID、时间线、验证来源和判定理由。文本中的候选提交使用短 SHA。任务的正式版本由原有归属逻辑给出，专题不会把候选提交升级为正式版本。
- 任务状态根据已关联的本地任务确定。任一验证失败时优先提示受阻，所有本地任务已明确完成才显示本地已完成。项目关闭、提测、复测和修复版本各自取自可见通知。正式测试沿用 JUnit 对版本和范围的检查，建议范围为 build、unit、mock、device、motion。未记录的范围显示 unknown。新提交使旧版测试失效。AI 概括和建议具有分析日期，不代替后到的人工备注。
- 历史视图按证据时间与分析窗口截止日回放。之后补做的分析可以用于回顾旧窗口，人工专题纠正和撤销在回看时也生效。来源隐藏、依赖消息被替换、证据被移走时，相关专题会暂时隐藏。新增证据会提示刷新。离线查询无法发现尚未同步的权限变更。

## 只读恢复和交付核对

```bash
./aw-coach memory resume --project demo --json
./aw-coach memory daily --project demo --date 2026-12-19 --json
./aw-coach memory validation --project demo --as-of 2026-12-19 --json
```

- 普通查询与归属分析默认只读。resume 的 recovery 包含近期恢复建议、阻塞、待验证分组与当日概览。recovery_status 不可用时仍可回看本地任务。前三条建议不代表全部任务。检查 local_sources、lark_sources、unavailable 与 needs_refresh。
- daily 只列目标日的任务事件、提交和相关工作项。版本、验证、关联专题、工单状态和下一步是截至当日的背景。任务事件和提交按证据 ID 去重。只有用户明确要求时，才由每日分析 Skill 读取这份脱敏 JSON。以 production AW 的时间为准，试点不读取正式日报用于抽取事实，不修改正式报告。
- validation 包含本地已完成任务。checks 按范围列结果、测试版本及来源。recheck 列失败和旧版结果，unknown 表示没有可确认的结果，不代表这个任务必须执行该范围。work_items 的 waiting、retest、closed 与本地状态独立。未关联的待复测工单也保留。只依据可见通知和项目快照，不保证项目全部覆盖。
- coverage 展示本机各来源最后一次成功时间、飞书可见性及读取错误。未记录同步时间不能证明数据最新。明确要求刷新本地资料时才用 [memory refresh](MEMORY_WEB.md#数据更新与工作时间线)，飞书通知和项目页单独按需同步。resume --refresh 只同步通知。

## 当前会话分析

```bash
./aw-coach memory match --project demo --from 2026-12-13 --to 2026-12-19 --json
./aw-coach memory match --project demo --days 7 --focus TASK_ID --json
./aw-coach memory understand --project demo --days 7 --changed-only --json
./aw-coach memory understand --project demo --days 7 --only TASK_ID --only TARGET_ID --expand --json
./aw-coach memory understand --project demo --days 7 --complete TASK_ID --only NEW_ID --json
./aw-coach memory import-analysis analysis.json --project demo --dry-run --json
./aw-coach memory import-analysis analysis.json --project demo --expect TOKEN --json
```

日期采用本地自然日，单独给起始日只查当天。`--days 7` 取截至昨天的七天，包含今天时显式指定结束日。日期筛选节点的最后活动，保留入选任务已有的历史背景。匹配窗口内两端相距一般不超过七天，明确引用不受相邻天数限制。需要跨周关联时扩大输入窗口。

1. `match` 利用已有关键词、术语、FTS5、变更文件名、共同文档和明确引用生成配对，默认每页 25 个，支持 `--offset` 和 `--limit`。候选数量只代表检索结果。用 `--focus` 查看涉及某节点的候选，`--only` 限定输入集合。相同标题的多条提交各自保留。
2. `understand` 输出 header 与 nodes。按页读取，`--changed-only` 跳过已有分析覆盖且本地索引指纹未变的证据。若原会话文件变化但索引未更新，请显式重导。项目私有目录的 terms.json 可按项目维护别名，例如 `{"demo":{"设备升级":["OTA","固件升级"]}}`。
3. `--expand` 会补读已索引的同项目轮次提问和最终回答，以及本地提交说明。仅输出过滤后的短片段、模块和文件名。禁止把原文、工具输出、源码、个人身份或凭据写进分析。脱敏是启发式过滤，材料仍视为内部数据。
4. 当前 Codex 会话逐对判断。复制 header 各字段到分析文件顶层，加入 topics 数组。下面是一个数组元素的结构，替换 ref 为同批导出的完整值。字段最多 160 字，reason 至少 4 字。progress 和 next_step 无依据时留空。导入命令也接受标准输入 `-`。

```json
{
  "anchor": "本地任务的完整 ref",
  "title": "参数管理接口与操作历史",
  "module": "parameters",
  "kind": "需求开发",
  "goal": "提供参数管理接口并保留近期变更记录",
  "progress": "设计和实现轮次引用同一份接口文档",
  "next_step": "核对操作记录上限及当前版本的测试范围",
  "members": [
    {"ref":"另一节点的完整 ref","relation":"direct","reason":"同一接口的操作历史设计与实现","conflict":""}
  ]
}
```

直接相关 direct 进入专题，间接相关 indirect 作为背景。无关 unrelated 和证据不足 insufficient 留在复核列表。涉及矛盾的候选不能用 direct。每一对都要独立核对目标、现象与解决方案，不按主题相似度替代证据。导入时检查项目、日期、版本、内容指纹、当前来源可见性和字段合法性。语义正确性仍需人工核对。单批最多 100 个专题，每个最多 100 个成员，文件上限 2 MB。任一错误使整批失败。重放同批不会重复写入。相同 anchor 取截止日最近的完整版本，同日以后入库的为准。

### 防止不完整替换

match 和 understand 返回 total、next_offset。按 next_offset 传 --offset，直到返回 null。显式指定 --only 时 understand 默认取齐，给 --limit 时仍分页。--changed-only 只用于发现变化。更新已有专题时用 --complete TASK_ID 并重复 --only 指定新增证据，自动扩展开始日，保留原有直接、间接、无关和证据不足的关系。使用扩展后的时间窗口重新核对候选。

明确要求保存专题时，先用 --dry-run 对完整包做只读预览。核对 changes 和人工 overrides，将 token 作为 --expect 的值提交同一份包。原批次、相关人工反馈或证据变化后重新导出。为兼容原命令，首次和无删除导入仍可不传 --expect，Skill 始终使用预览。默认拒绝缺少原成员的替换，只有明确要求删除并核对过预览时才传 --allow-remove 和 --expect。回读 topics 与 trace 核对最终生效的成员。

## 纠正、评估和回退

```bash
./aw-coach memory review --project demo --pair TASK_ID TARGET_ID --label unrelated
./aw-coach memory review --project demo --metrics --json
./aw-coach memory review --project demo --undo CHANGE_NO
./aw-coach memory review --project demo --rollback BATCH_NO
```

人工标注用四种关系之一，适用于同一对证据，重新分析后保留。未被 AI 提名的漏召回也能标注，标注本身不创建专题。使用真正的人工判断，避免把 AI 预测回填为标签。已有飞书人工排除优先。正式绑定仍使用原来的 memory link 或 memory lark link。

metrics 对当前可见配对去重。准确率取已获明确人工判断的直接预测中被确认直接相关的比例。召回率取人工判为直接相关的全部配对中被预测为直接相关的比例。分母为零时返回 null，人工标注为证据不足时不参与评分。至少 50 条已标注的直接预测才达到精度样本量门槛，独立性和漏召回覆盖仍须另行检查。

反馈编号和批次号相互独立。撤销批次后回用上一有效版本，不删除原任务、人工标注或工时。停用完整试点前备份私有库和配置。完全恢复旧库会舍弃备份之后的新记录，应优先按批次回退。

precision_status 在 scored 不足 50 时返回 insufficient_samples，达到样本量后按 95% 目标报告。recall_sample 列出人工直接关系数，缺少样本不判定结果。召回率目标为 90%，仍需独立抽样核实漏召回，不能用同批模型判断自评。离线回归入口为 tests/test_memory_integrity.py。

## 跨日变化与专题重建

`./aw-coach memory changes --project demo --from 2026-01-03 --to 2026-01-04 --json` 按稳定 ID 比较两个自然日末的任务状态、版本、分范围验证、复测和关联。省略日期时比较昨日与今日。缺失的证据不代表已完成。读取工作项时复查当前权限与删除状态。

`./aw-coach memory trends --project demo --as-of 2026-01-06 --days 7 --json` 对比前后两个等长区间，也可选 30 天。仅计明确的工单重开和同一任务同一验证范围从通过变为失败。结果必须与事件时的已关联版本一致。连续失败只记一次。按证据 ID 回查日期及版本。无样本的计数为 null，blocked_seconds 统计各任务已知失败状态持续的日历秒数，可重叠。日报与恢复查询在单次只读事务内复用索引，跨请求重新检查可见性。

人工反馈改变有效关系时，旧进展和下一步隐藏，needs_refresh 为真。证据修订后先用 understand --complete 取全成员重新分析。仅在明确重建时运行下面的两步，提交使用同一份新材料和预览返回的令牌。

```bash
./aw-coach memory import-analysis revised.json --project demo --rebuild-stale --dry-run --json
./aw-coach memory import-analysis revised.json --project demo --rebuild-stale --expect TOKEN --json
```

重建不能删除成员。授权丢失、原始证据缺失或预览后来源和反馈变化时停止。成功后新增批次，沿用 review --rollback 回退。回归入口为 tests/test_memory_continuity.py。
