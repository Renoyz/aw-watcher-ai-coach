# AW Coach 工作记忆 · 飞书项目通知

接续[第二、三阶段](MEMORY_PHASE23.md)，在隔离开发副本根目录运行 `./aw-coach`。通知同步只读取飞书项目机器人会话和已配置的群。可另行运行[项目页面采集](MEMORY_WEB.md#飞书项目页面采集)核对已收录 Bug 的项目状态。结果反映可见通知，不保证覆盖整个项目。没有开启官方 Meegle 工作项接口、远程 AI、定时采集或正式日报写入。

## 日常使用

```bash
./aw-coach memory resume --project demo --refresh
./aw-coach memory lark bugs --project demo --today
./aw-coach memory lark review --project demo --days 7
./aw-coach memory lark show ITEM_ID --as-of 2026-12-15
./aw-coach memory search OTA --project demo
./aw-coach memory weekly --project demo --from 2026-12-13
```

- `resume` 默认离线。加 `--refresh` 时先增量读取通知，部分失败时仍显示本地任务、来源错误和上次成功时间。各查询支持 `--json`。
- 本地前三条的顺序不受外部证据影响。待确认区统计含今天在内的七天，要求创建通知中有本人，排除已确认、明确移交给他人或关闭的 Bug。按优先级和创建时间最多展示五条。另列已关联且通知状态为待验证等的工作项。
- `bugs --today` 仅统计今天的明确创建通知，含已确认记录。按时间查询默认匹配最后活动，按创建时间加 `--created`。`items --type gnxq` 查看需求，另支持 `issue` 和 `version`。省略日期时列出全部可见缓存。
- 日期按本机时区计算，结束日计入范围。只传 `--from` 查询当天，`--days 7` 默认到昨天。`--as-of` 按通知发生和编辑时间回看，观察时间另存。缺少旧版的已编辑消息在旧截止日可能看不到。历史查询始终遵守目前的来源限制。
- `show` 支持完整 ITEM_ID 或唯一数字编号。无项目快照时，状态来自机器人卡片中的明确流转。缺陷还支持从可信创建、状态或流转卡片的“状态”“当前状态”“缺陷状态”字段读取单一状态。没有状态字段的后续通知保留先前状态。新规则从下次同步生效，旧卡片需按原日期重新同步才能补解析。节点变动、标题、评论、群里提及或有关联版本都不能证明修复、复测通过或关闭。重开后清空上一次提测、复测和修复版本的当前值，历史事件保留。任务测试与工作项复测分别展示。

## 复核关联

```bash
./aw-coach memory lark confirm ITEM_ID
./aw-coach memory lark link ITEM_ID TASK_ID
./aw-coach memory lark reject ITEM_ID TASK_ID
./aw-coach memory lark undo CHANGE_NO
```

把占位符换成查询结果的工作项 ID、本地任务 ID 和变更号。确认只更新外部记录的本地标记，不新建任务。关联可多对多，排除会覆盖对应的自动关联或候选。撤销针对同一工作项和任务的最近操作，使用独立于 `memory undo` 的编号。所有操作仅写试点数据库。

同空间详情链接或带类型的明确编号（如 `Bug #12345`）可关联已归属的本地证据。仅凭文档相同、标题有少见片段、临近时间有多个共同关键词时，列为待核对线索。共同文档允许多个轮次引用。任何通知均不会直接改变本地交付版本、测试结论和工时。人工确认、创建时负责、参与、未确认分别标注，当前项目处理人仍需从项目核实。

## 配置和恢复

使用已登记在 projects.json 且完成本地索引的项目。在私有目录 `AW_COACH_MEMORY_DIR` 下创建仅本人可读写的 `lark.json`。试点启动器默认目录为 `~/.local/state/aw-coach-memory-p1`。以下只示意字段，实际值保留在本机。

```json
{
  "demo": {
    "bot_chat": "<机器人会话 ID>",
    "bot_sender": "<机器人发送方 ID>",
    "groups": ["<已核对的群 ID>"],
    "space": "<项目链接中的空间别名>",
    "user": "<当前飞书用户的 open ID>",
    "key": "<本机独立生成的随机密钥，建议 32 字节转十六进制>"
  }
}
```

机器人会话同时校验会话和发送方。群仅允许明确登记的会话，普通用户消息不能生成权威流转。使用本机已登录的 lark-cli 用户身份。密钥用于生成稳定的消息、文档及人员引用，不是飞书登录凭据。分开保管各账号的目录，妥善备份密钥，换密钥会使旧引用失配。索引保存通知标题、部分结构化字段、时间、关键词和引用，可能包含内部信息。不要提交数据库、配置和输出文件。

```bash
./aw-coach memory lark doctor --project demo
./aw-coach memory lark sync --project demo --dry-run
./aw-coach memory lark sync --project demo
./aw-coach memory lark sync --project demo --from 2026-12-13 --to 2026-12-20
./aw-coach memory lark rebuild --project demo --from 2026-12-13 --to 2026-12-19 --with-wiki
```

- doctor 检查用户身份和权限范围，实际可见性以各来源的同步结果为准。dry-run 会联网，不写本地缓存。首次无日期同步从六天前零点到当前，之后各来源从上次成功截止前 24 小时回读。更早的补发或编辑需要显式指定原消息日期。
- 以来源为单位提交。分页中断不推进对应游标，检查 JSON 的 `partial` 和 `sources[].error`。明确拒绝访问后隐藏该来源，成功重试后恢复。离线读取无法即时感知权限变化。移除来源配置会隐藏相应记录，移走整个配置文件会停用接入，已有缓存仍在本地。
- 配置后，日常 index 和 codex 导入会提取引用。历史数据使用 rebuild 扫描已有索引对应的本地提交说明和会话。只有显式加 `--with-wiki` 才查询已引用 Wiki 的节点元数据，不搜索云盘或下载正文。
- 升级前用 SQLite 备份保存试点库，并备份私有配置。需要完全回退时先停用试点入口，保留当前库，再恢复同一版本的备份和配置。仅停用飞书时不必回滚整个数据库。
