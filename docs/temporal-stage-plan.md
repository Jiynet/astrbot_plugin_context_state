# Temporal Context State 上线阶段实施方案

状态：阶段一至阶段三已完成，阶段四、阶段五待执行。

本方案只规划上线前剩余工作，不改变当前已完成的 Observation、Fact、Exception、Baseline、Projection、ContextSnapshot 和 Delivery Policy 分层。

## 已确认决策

1. `pending Observation` 恢复采用时间水位线：只恢复晚于同主体/领域最新 processed Observation 的 pending；更早记录不重放，标记为 rejected。
2. `state_version` 和 `context_version` 在 MVP 中保持未实现，文档和消费者契约不得暗示其具备版本追踪能力；`schema_version` 继续表示 DTO 结构版本。
3. 对外部真实用户开放试运行前，增加最小化数据删除能力。
4. 采用本方案中的真实 Provider 延迟、固定对话质量和无依据断言门槛。
5. LLM Disambiguator 延后；只有独立测试集证明规则无法解决的 ambiguous 达到明确规模，且模型能在不提高 FPR 的前提下改善 Recall，才作为独立变更启用。

## 阶段一：Observe 上线验收与边界收口（已完成）

预计 2 至 3 天。

目标：验证现有规则没有对开发控制集过拟合，不继续扩展新的状态类型。

工作内容：

- 新建 100 至 150 条此前未用于调试的真实风格中文 holdout 集。
- 重点覆盖“今天在家办公”“临时有事晚上不加班”“可能要忙到很晚”、他人转述、玩笑、反讽、多动作句和条件句。
- 分别统计 matched、ignored、ambiguous、unmatched，以及 ambiguous 原因分布。
- 保持 LLM 关闭；无法可靠判断的表达继续不生成 Observation。
- 不把“在家办公”强行映射为请假；现有状态模型无法表达时保留为 ambiguous。

验收标准：

- holdout Precision 不低于 98%。
- holdout Recall 不低于 90%。
- holdout False Positive Rate 不高于 2%。
- 计划、疑问、假设、否定、过去和未来表达不生成当前事实。

交付物：独立评估报告、误识别与漏识别样本清单、是否需要 LLM 消歧的数据依据。

完成结果：新增 120 条独立上线验收集；最终 Precision 100%、Recall 100%、FPR 0%，LLM 继续保持关闭。详见 `docs/temporal-observe-acceptance-report.md`。

## 阶段二：运行可靠性改造（已完成）

预计 3 至 5 天。

目标：消除 pending Observation 永久停留和重复恢复导致状态乱序的风险。

工作内容：

- 增加启动时 pending 扫描，按主体/领域和 `observed_at` 排序。
- 以同主体/领域最新 processed Observation 的 `observed_at` 作为水位线。
- 早于或等于水位线的 pending 不重放，通过现有拒绝路径标记为 rejected。
- 仅恢复水位线之后的 pending，并在现有主体锁内按时间顺序处理。
- 恢复失败时保留 pending 并记录隐私安全原因码；每个插件生命周期最多尝试一次，不建立后台轮询任务。
- 恢复在插件初始化阶段、消息 Handler 开始接收前完成，不在 SQLite 事务中执行领域处理。
- 审计幂等键能否区分平台实例、机器人账号和消息 ID；只有宿主稳定暴露机器人身份时才补充，不做猜测性修改。
- 验证 Engine 服务查询和上下文注入的总超时，不以多个内部步骤各自计时替代总预算。

验收标准：

- 故障注入后可恢复水位线之后的新 pending。
- 旧 pending 不会覆盖后续已处理状态。
- 重复启动不会重复创建 Fact、Exception、Baseline Candidate 或 Audit。
- 恢复失败不阻塞插件初始化后的正常聊天。
- 不同主体之间隔离，不发生跨主体恢复或去重。

交付物：恢复机制、幂等与并发边界测试、总超时测试和故障降级说明。

完成结果：已实现启动期水位线恢复、机器人账号幂等键和查询总超时；完整插件回归 `73 passed`。详见 `docs/temporal-reliability-report.md`。

## 阶段三：真实 AstrBot 与 Provider 端到端验收（已完成）

预计 3 至 5 天。

目标：验证完整链路在真实宿主和 Provider 中成立，而不仅是单元测试通过。

工作内容：

- 使用真实私聊链路和测试 Provider 覆盖：
  - “我睡了”。
  - “我今天请假”。
  - “我明天准备请假”。
  - “我不睡了”。
  - “我下班了”。
  - 跨午夜和时区边界。
  - 插件重启后的状态恢复。
  - 重复 Hook 去重。
  - 数据库暂时不可用。
  - 插件关闭后消费者识别服务不可用。
- 每项记录输入、Observation、数据库状态、`/状态`、注入文本和模型回复。
- 确认不修改 `system_prompt`、原始用户消息和持久对话历史。
- 确认 Expected State 不会被模型说成已确认事实，unknown 不会被模型补成相反状态。

验收标准：

- 上述主场景全部通过。
- 注入 Hook 额外耗时 P95 不高于 50ms。
- 最坏情况在 2 秒总预算内跳过注入。
- 任何内部故障都不阻断普通聊天。

交付物：真实环境验收表与失败降级记录。

完成结果：已在现有远端 AstrBot 4.30.5 部署插件，并通过真实 WebChat → Runtime → DeepSeek Provider 完成功能、重启恢复、故障降级和延迟验收。注入 P95 为 11.63ms；验收后测试数据已全部清理。详见 `docs/temporal-e2e-acceptance-report.md`。

## 阶段四：固定对话集效果评估

预计 3 至 5 天。

目标：证明状态卡确实改善模型回答，并避免模型过度依赖推导信息。

工作内容：

- 建立 8 类场景、20 至 30 个固定多轮对话 Case。
- 覆盖明确睡眠、明确起床、临时请假、正常工作日、临时工作变更、否定、无状态信息和矛盾信息。
- 每个 Case 对比无插件与有插件两种运行。
- 评估状态正确性、状态使用正确性、过期状态使用、无依据断言、延迟和调用成本。
- 真实 Provider 评估使用人工或显式 opt-in 脚本，不进入默认 CI。

验收标准：

- Expected State 和 unknown 场景的严重无依据断言为 0。
- 模型正确使用状态的比例不低于 90%。
- 过期状态不被继续表述为当前事实。

交付物：固定对话集、双组对照结果、人工评分规则和质量结论。

## 阶段五：小范围试运行

预计 5 至 7 天。

目标：在有限范围内观察真实识别质量、运行稳定性和模型使用效果。

工作内容：

- 仅开放私聊，仅启用 Temporal Domain，仅邀请少量可信用户，LLM 保持关闭。
- 增加 `/状态 统计`，展示 Observation、Parser、恢复、Projection 和 Delivery 的聚合计数。
- 统计信息只包含事件名、原因码、耗时和聚合数量，不记录原始聊天、状态卡或完整主体标识。
- 试运行前增加最小化数据删除能力，删除指定主体的 Observation、Fact、Exception、Baseline、Candidate、Audit 和时区设置，并保留删除审计或操作记录。
- 每日检查错误状态、pending 残留、模型误用状态和正常聊天受影响的记录。

扩大范围门槛：

- 连续 7 天或累计 200 条消息无状态污染事故。
- 没有持续存在的错误状态。
- pending 全部可解释或成功恢复。
- 没有阻断普通聊天的事故。
- 无严重无依据断言。

交付物：试运行统计、问题清单、修复记录和是否扩大的评审结论。

## LLM Disambiguator 启用门槛

LLM 消歧不属于上述试运行的默认依赖，必须独立评审。

启用前必须同时满足：

- 独立 holdout 显示规则无法可靠处理、且值得消歧的 ambiguous 达到实际比例。
- 固定候选样本上模型输出能提高 Recall。
- 不提高 False Positive Rate。
- 模型只输出固定 intent、scope、纠正目标和置信度，不控制 Observation payload。
- 每条消息最多一次调用、1 秒超时、最低置信度 0.8。
- 模型不能创建或修改 Baseline、Fact、Exception 或 Audit。

不满足门槛时继续保留规则结果和 ambiguous，不为了覆盖率强行调用模型。
