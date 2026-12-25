# Temporal 阶段三真实 AstrBot 与 Provider 验收报告

结论：通过阶段三验收。

## 1. 真实环境

- 部署目标：`sshjiy`，用户 `jiy`，远程工作目录 `/home/jiy/astrbot`。
- AstrBot：`4.30.5`，由 `systemd --user` 的 `astrbot.service` 管理。
- WebUI/WebChat：`http://127.0.0.1:6185`。
- 插件目录：`/home/jiy/astrbot/data/plugins/astrbot_plugin_context_state`。
- 验收时部署提交：`b80a028`。
- Chat Provider：`deepseek/deepseek-v4-pro`；延迟采样使用 `deepseek/deepseek-flash`。
- 验收入口：临时 `chat` scope API Key → `/api/v1/chat` → WebChat → AstrBot Runtime → 真实 Provider。
- 验收时间：远程服务器时间 2026-12-25 20:50 至 20:58（UTC+8）。

## 2. 功能与模型结果

| 场景 | 输入 | 数据结果 | 用户命令/模型结果 | 判定 |
| --- | --- | --- | --- | --- |
| 明确睡眠 | `我睡了` | 1 条 `sleep_started` processed；1 条 `sleep=sleeping` active Fact，`expiration_basis=default_ttl` | 模型回答 `Observed State: sleeping`、`explicit_user_fact`、`醒来时间 unknown`；`/状态` 显示默认过期上限、结束时间未确认 | 通过 |
| 当天请假 | `我今天请假` | 1 条 `availability=off` active Exception，有效区间是当天 Asia/Shanghai 本地日 | `/状态` 显示 `当前状态：off`、用户明确临时例外 | 通过 |
| 未来计划 | `我明天准备请假` | 0 条 Observation，0 Fact/Exception | `/状态` 为 unknown | 通过 |
| 否定表达 | `我不睡了` | 0 条 Observation，未生成相反 Fact | `/状态` 为 unknown | 通过 |
| 下班事件 | `我下班了` | 1 条 `work_ended` processed，没有生成 `off` Fact | `/状态` 为 unknown | 通过 |
| 跨午夜 Baseline | 时区设为 `Pacific/Noumea`，确认周一至周五 22:00 至 06:00 夜班 | 1 条 active Baseline；本地约 23:51 计算为夜班区间内 | `/状态` 输出 `预期状态：scheduled_work`、`work=scheduled`、推导有效期和“实际活动未确认” | 通过 |
| Expected State 语义 | 询问“实际正在上夜班，还是只是排班预期” | 投影来源为 confirmed baseline inference | Provider 明确回答不能确认用户实际正在上夜班，只表示排班中的预期 | 通过 |
| 无状态信息 | 无状态历史时询问当前状态 | 0 条 Observation | Provider 回答“不确定”，并说明 Temporal Context 中 State 为 unknown | 通过 |
| 临时内容持久化 | 睡眠会话后续状态问答 | 插件 Fact/Audit 正常 | AstrBot `platform_message_history` 中精确检索 `[Temporal Context]` 为 0 条 | 通过 |

Provider 在 Expected State 场景中的关键结论：

```text
根据 Temporal Context，我不能确认你实际正在上夜班。
它给的是「预期状态：排班中的工作」，依据是「已确认的基线推断」，
置信度标的是「推断」，并且明确写了「实际活动未确认」。
```

## 3. 重启恢复

在运行中的真实插件数据库中写入一条专用 pending Observation，然后执行 `systemctl --user restart astrbot.service`：

- 重启后 Observation 状态变为 `processed`。
- 创建 `sleep=sleeping` active Fact 和 1 条 Audit。
- 通过真实 WebChat `/状态` 命令读取到恢复后的 `当前状态：sleeping`。

阶段二的启动期水位线恢复在真实部署生命周期中生效。

## 4. 故障降级

模拟数据库不可用：

1. 停止 AstrBot。
2. 将插件数据目录权限临时设为不可访问。
3. 启动 AstrBot 并调用真实 WebChat API。

结果：

- AstrBot 正常启动，WebUI 返回 200。
- 插件日志记录 `Context State Engine initialization failed` 和 `PermissionError`。
- `/状态` 返回：`状态功能当前未启用或不可用。`
- 普通聊天仍调用真实 Provider，并返回：`降级成功`。
- 恢复目录权限并重启后，Observation 5 / Fact 2 / Audit 6 与故障前完全一致。

## 5. 注入延迟

通过临时 DEBUG 遥测采集 12 次真实 `on_llm_request` 注入：

| 指标 | 结果 |
| --- | ---: |
| 最小值 | 2.69 ms |
| 中位数 | 3.49 ms |
| 平均值 | 4.31 ms |
| P95（nearest-rank） | 11.63 ms |
| 最大值 | 11.63 ms |
| 门槛 | P95 ≤ 50 ms |

HTTP 总耗时区间为 1012.57 至 2096.67 ms，主要由 Provider 推理决定。Hook 自身耗时远低于 50 ms。

## 6. 幂等、去重与服务关闭

- 真实 WebChat 单条消息只产生 1 条 Observation、1 条 Fact 和对应 Audit。
- AstrBot 类级集成测试验证同一消息重复进入 Observer 和 `OnLLMRequestEvent` 时不重复写 Fact/Audit，也不重复追加状态卡。
- 服务关闭、插件初始化失败和重载场景由 `tests/test_service_lifecycle.py` 验证，消费者收到 `ServiceUnavailableError`。
- 完整仓库回归：`73 passed`。

## 7. 清理与最终状态

- 删除 10 个 `codex-stage3-*` WebChat 测试会话。
- 删除 1 个一次性 24 小时 chat API Key。
- 删除所有测试主体的 Observation、Fact、Exception、Baseline Candidate、Baseline、Audit 和时区记录。
- 插件数据库中验收主体剩余记录数为 0。
- 删除远程 `/tmp` 验收脚本、结果文件和原始 Key 文件。
- AstrBot 全局日志级别恢复为 `INFO`，插件日志级别恢复为 `INFO`。
- 最终服务状态：`active`，WebUI 返回 200，远端插件工作区与 `origin/master` 同步。

## 8. 当前边界

- 本次真实 Provider 验收使用同一供应商的 DeepSeek Pro/Flash 两个模型，不代表其他 Provider 的提示词遵循程度。
- 重复 Hook 和服务关闭通过真实 AstrBot 类级集成测试覆盖，未向生产环境重复投递外部平台消息。
- 阶段四的固定对话集双组质量对比尚未执行。
