"""Short clauses with explicit gaps and action annotations for the external timeline processor.

Never concatenate the two sides of a removed span. Even short indexed excerpts can
contain names, branch names, command fragments and machine identifiers.
"""

from __future__ import annotations

import re
import unicodedata

from .semantic import Data, clean

# Ordered excerpts retain negation and intent. Unknown words become gaps.
_WORDS = """
连续 步进 点动 移动速度 方向 按钮 拦截 误拦截 结束 等待 额外 空闲 实测 法兰 到位
回滚 撤回 撤销 回退 回退到 退回 撤除 取消 拒绝 放弃 终止 禁止 切勿 勿 暂缓 暂停 不要 不再
尚未 无法 没有 未曾 不得 暂时 尚 勿需 避免 不必 无须 不应 不允许 未通过 已通过
只有 才 才能 如果 若 当 一旦 受理 新 录包 领取 升级槽 防止 允许 限制 除非 仅当
否则 即使 前提 暂不 只要 还没 并非 并未 继续 完成后 已经 已于 务必 才会 最后 然后
本轮 本次 这个 那个 上次 之前 做 了 一下 是否 应 怎么 应当 需要 因为 所以
是 就 有 也 吗 吧 呢 该 能 将 应 只读 现在 先 前提 之前 的 之后 等 约 秒 次
给 里 上 下 当前 目前 发现 存在 可能 仍需 尚需 还需 后续 待办 建议 下一步 部分
全部 初次 重来 原因 如何 怎么样 为什么 缺少 还在 同一 方案 一致 实时 工作内容
整理 设计 计划 查询 打开 跳转 结构化 优先 关联 归属 智能 记忆 任务 研发 修订
阶段 优化 能力 工具 改进 第 一 二 三 四 五 六 七 阶段 现有 参考 方面 自动化
可靠 可信 准确性 连续性 语义准确性 完整 输入 概括 评估 效果 建立 识别 建议 主要
未取得 本轮结果 需求单 开发 技术 修复 错误 状态 重复 结束 处理完 变基 分支 切换
状态机 判定 显示 未配置 无效 可选 服务器 扫描 校验 卡顿 清除 没 配置 提交记录
内存池 复用 打点 文件系统 增量 增加 超出 静止 预期 手动 照片 图像 深度 文件包
PID Push push release develop revert doc docs chore style ci fix tests build
Ethernet Linux PID TCP UI IP Web AW Coach review LLM task timeline memory dayflow

分析 修改 修复 完成 远端 文件 分支 优化 本地 已经 基于 确认 显示 逻辑 直接
配置 上传 失败 日志 前端 推送 是否 建议 目录 代码 删除 需要 任务 数据 成功
记录包 版本 保留 验证 应该 实现 进行 升级 没有 使用 方案 通过 开始 双板 解决
导致 恢复 原因 机器人 一致 后端 仓库 阶段 状态 测试 实际 存储 工作 存在 独立
启动 系统 改动 具体 目前 写入 执行 打点 重启 记录 打包 补充 路径 设备 重新
内存 域控 研发 全部 运行 功能 异常 完整 文档 打开 覆盖 服务 页面 监控 更新
列表 查询 脚本 核对 处理 临时 网络 进程 循环 检查 采集 接口 命令 只读 复现
默认 端口 挂载 可能 出现 历史 继续 内容 发布 诊断 时间 中断 保存 损坏 归属
读取 展示 浏览器 制定 业务 镜像 初始化 校验 位姿 兼容 构建 容量 链接 无法 遍历
下载 地址 计划 网口 回归 根因 自动 现场 权限 统一 发现 最新 筛选 导出 单域
首启 定位 已有 避免 固定 内核 电脑 退出 依赖 合并 包含 最小 飞书 改为 本机
影响 空间 同步 模块 下一步 项目 分配 描述 保持 停止 增加 对齐 模拟 平台 错误
端到端 对接 新增 变化 用户 理解 参数 目标 对比 回收 调用 隔离 故障 结果 报告
连接 仍然 可用 快照 冲突 过程 访问 完善 周期 轻量 运维 优先 管理 最终 操作
正常 模式 触发 选择 请求 全量 报错 索引 移除 窗口 返回 采样 日期 双域 替换
最近 同时 待验证 范围 生效 设置 暂停 进入 分配器 事件 唤醒 构造 发送 创建 条件
修正 对照 重复 暂存 说明 外部 引用 整体 回执 入口 减少 扫描 要求 信息 复制
输出 截断 残缺 识别 可读性不足 拔出 插入 盘 上线 错误码 传输 监测 注入 证实
未知 核心 拆解 降级 撤销 撤回 回复 调整 重试 预期 进度 速度 移动 限制 超时
日报 周报 需求 聊天 消息 沟通 工单 缺陷 关闭 关联 汇总 客户端 工具 提示词 智能
总结 语义 时间线 工作台 专题 助手 分类 记忆 检索 可读性 无头 可视化 网页 授权
登录 结构化 提取 开源 计费 预算 提醒 导入 采集器 解析 取证 拷贝 有线 无线 网卡
管道 特权 执行器 提示 丢失 丢弃 数据包 下拉框 类型 数值 默认值 缓存 刷新 打印
绑定 空值 断开 清空 断连 通信 通讯 电机 急停 使能 关节 笛卡尔 运动 末端 控制
板卡 主板 从板 单板 主控 从控 硬件 电池 电源 充电 相机 传感器 固件 下发 持久化
校准 标定 指令 响应 回调 启停 安装 架构 公共 组件 重构 封装 兼容性 交付 流程
降低 小时 分钟 耗时 性能 占用 增长 泄漏 线程 并发 资源 释放 池 调度 队列 协议
消费 消除 磁盘 清理 回滚 卸载 备份 取值 生命周期 过期 压缩 安全 模板 单元 用例
编译 设备端 服务端 发布包 升级包 锁定 卡住 崩溃 统计 提交 复测 已确认 开放
待处理 处理中 已解决 已关闭 评审 审查 合入 反馈 合理 拆分 部署 评估 排查 问题
原理 验收 复核 修订 讨论 变更 结论 启用 禁用 证据 排除 怀疑 初步 调试 探针
复用 局部 规则 丢包 延迟 断电 重置 时区 北京时间 清单 配置项 可执行 启动项
软链接 名称 源码 实机 读写 反复 接收 合并请求 远程 详情 标题 异步 沙箱 导航
播放 录制 开关 交互 成本 费用 上限 账号 密钥 证书 本地化 增量 截图 未 不 无
待 已 仅 仍 先 再 暂未 不能 不会 不是 还未 未能 无需 部分 只 请 能否 为何
如何 可以 还是 本次 之前 之后 当前 和 与 的 上述 到 并 在 为 后 前 时 中
从 被 要 但是 但 AW Coach USB U ActivityWatch
DeepSeek LLM API Codex ChatGPT Linux Firefox
Chrome Dayflow Review larkcli lark AI Web UI
HMI CLI Git Bug GitHub GitLab HTTP HTTPS IP
IPv4 IPv6 TCP UDP DNS JSON YAML Qt ROS ROS2
DDS CAN WBC HAL BSP OTA CPU IO ZIP
U盘 WiFi Ethernet NetworkManager
robot recorder diagnostics
storage Cartesian pose Jog motion
configuration external stop startup runtime
tool log control parameters shutdown history
systemd restore joint state verify ownership
network service restart navigation upgrade
firmware camera selection validation
maintenance battery ntp console feedback
sqlite frontend WebSocket MAIN SUB Protobuf
CMake Python C++ test fix feat perf refactor
improve optimize remove add update support
handle prevent cover recovery failure retry
operation upload event cleanup file error
process memory management build release merge
revert rebase deploy docs import export
invalid_json journalctl database
administration task status display report
tests timeout config cache sync version
packaging monitor event_loop device backend
foundation grpc mqtt
""".split()
_WORD = re.compile("|".join(map(re.escape, sorted(set(_WORDS), key=lambda w: (-len(w), w)))))
_LATIN = {w.lower(): w for w in _WORDS if w.isascii()}
_TOKEN = re.compile(r"[a-zA-Z0-9_+.-]+|[一-龥]+|[,。?!、;]|…")
_PRIVATE = re.compile(
    r"(?i)姓名|用户名|账号|帐号|账户|联系人|负责人|作者|工号|用户.?ID|登录名|密码|口令|密钥|"
    r"token|secret|bearer|api.?key|password|sk-|工程师|@|(?:^|\s)(?:sudo|curl|ssh|bash|"
    r"export|SELECT |#include|\$ |Traceback|ERROR\b|remote:|diff |git |npm |pip |python )|"
    r"[:/\\]{2}|[{}<>`]|\w+\s*\([^)]*\)\s*[;=]|(?:\d+\.){3}\d+|\d{5,}"
)
NEG = re.compile(r"禁止|不要|不再|勿|不得|暂缓|不应|不允许|无需|不能|避免|不必|无须")
UNDO = re.compile(r"回退|回滚|撤销|撤回|取消|revert", re.I)
UNCERTAIN = re.compile(r"没有|尚未|并未|还没|未能|无法|暂未|失败|未完成|未执行|未成功")
REPORT = re.compile(
    r"已(?:经)?(?:在.{0,20})?(?:修改|修复|实现|完成|提交|更新|调整|推送|恢复|重启|回退|回滚|撤销|取消)|推送成功"
)
PROTECTED = re.compile(
    r"禁止|取消|切勿|勿|拒绝|暂缓|暂停|回退|回滚|撤销|不要|未|不|没有|只有|一旦|除非|否则|失败"
)


def project_text(text: str) -> str:
    """Project recognised phrases in order. Never splice across an unknown token."""
    text = unicodedata.normalize("NFKC", text)
    if re.search(
        r"(?im)^\s*(?:●|Hint:|Loaded:|Active:|Traceback|\[[A-Z]+\]|#include|[+$] |[-+]{3} |"
        r"\x60{3})|\b(?:function|void|return|const|import)\s+[\w:]+[;(]",
        text,
    ):
        return ""
    result = []
    for clause in re.split(r"[。\n；;]", text):
        if _PRIVATE.search(clause) or not clean(clause):
            if PROTECTED.search(clause):
                return ""
            continue
        parts = []
        for token in _TOKEN.findall(clause):
            if token.isascii() and token not in ",?!":
                parts.append(_LATIN.get(token.lower().strip("."), "…"))
            elif token[0] in ",?!、…":
                parts.append(token)
            else:
                out = []
                pos = 0
                for match in _WORD.finditer(token):
                    if match.start() != pos:
                        out.append("…")
                    out.append(match.group())
                    pos = match.end()
                if pos != len(token):
                    out.append("…")
                parts.append("".join(out))
        sentence = re.sub(r"(?:\s*…\s*)+", "…", " ".join(parts)).strip(" ,?!、…")
        if any(w not in sentence for w in PROTECTED.findall(clause)):
            return ""
        if len(re.sub(r"[ ,?!、…]", "", sentence)) >= 2:
            result.append(sentence)
    value = "。".join(result)
    if len(value) > 180 or any(w not in value for w in PROTECTED.findall(text)):
        return ""
    return value


def actions(question: str, answer: str) -> list[str]:
    marks = []
    for source, text in (("提问", question), ("回复", answer)):
        for label, pattern in (
            ("禁止或限制", NEG),
            ("回退或取消", UNDO),
            ("否定或失败", UNCERTAIN),
        ):
            if pattern.search(text):
                marks.append(source + label)
    if "本轮中断" in answer:
        marks.append("中断")
    elif REPORT.search(answer):
        marks.append("会话陈述")
    elif re.search("建议|计划|方案|讨论|分析", question + answer):
        marks.append("方案讨论")
    return marks


def project_event(e: Data, items: Data, modules: Data) -> Data:
    kind = e["kind"]
    if kind == "codex":
        question = project_text(e.get("prompt", ""))
        answer = project_text(e["text"])
        if e.get("prompt") and e.get("prompt") == e["text"]:
            answer = ""
        for raw, cleaned in (
            (e.get("prompt", ""), question),
            (e["text"], answer or question if e.get("prompt") == e["text"] else answer),
        ):
            if PROTECTED.search(raw) and not cleaned:
                return {}
        if not (question or answer):
            return {}
        marks = actions(question, answer)
        return {
            k: v for k, v in {"问": question, "答": answer, "动作": "、".join(marks)}.items() if v
        }
    if kind == "git":
        title = project_text(e["text"])
        module = project_text(modules.get(e["id"], ""))
        if not title or title == module:
            return {}
        return {"提交": title, **({"模块": module} if module else {})}
    if e["source"] == "lark" and e["target"] in items:
        item = items[e["target"]]
        if (
            item.get("closed")
            or item.get("deleted")
            or item["title"] in ("未提供标题", "标题已隐藏")
        ):
            return {}
        title = project_text(item["title"])
        status = project_text(e["text"] or item["status"])
        return {"工单": title, **({"状态": status} if status else {})} if title else {}
    if kind == "junit" and re.fullmatch(
        r"(?:build|unit|device|motion|mock) · (?:pass|fail|passed|failed|unknown)", e["text"]
    ):
        return {"验证": e["text"]}
    return {}
