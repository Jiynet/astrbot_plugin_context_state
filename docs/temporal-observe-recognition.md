# Temporal Observe 识别规则与评估

本文说明 Temporal Domain 如何把用户自然语言转成候选 Observation。规则链路不直接创建 Fact、Exception、Baseline 或 Audit，最终状态仍由 `ContextStateEngine` 校验并经 Temporal Processor 的现有事务生成。

## 1. 三级流水线

```text
用户消息
  -> CandidateDetector
  -> DeterministicTemporalParser
  -> TemporalExtractor
  -> Observation
  -> ContextStateEngine.observe()
```

### CandidateDetector

职责是提高召回，不决定文本是否为事实。它组合关键词、否定词、时间词和短语模式，返回主题集合与命中词：

- `sleep`、`wake`
- `work`、`work_end`、`overtime`
- `leave`
- `baseline`
- `correction`

例如“准备休息”会被召回，但不会直接生成状态。

### DeterministicTemporalParser

解析器按顺序处理：

1. 疑问、计划、假设、愿望、过去和未来表达；
2. 第三人称和非本人主体；
3. 明确撤回、纠正和取消；
4. 否定；
5. 当前明确事件、当天例外和长期 Baseline 请求。

解析结果只有三类：

- `resolved`：语义明确且映射到允许的 Observation 组合；
- `ignored`：明确不应写入当前状态，例如疑问、否定、计划、过去或未来；
- `ambiguous`：像时间状态表达，但当前规则无法可靠判断。

Detector 未召回时，`extract_result()` 返回 `unmatched`。原有 `extract()` 继续返回 `Observation | None`，因此 AstrBot Adapter 和 Core 调用方式无需改变。

## 2. 映射规则

| 语义 | Observation | 后续领域处理 |
| --- | --- | --- |
| 当前入睡 | `sleep_started` | 创建带默认 TTL 的 `sleep=sleeping` Fact |
| 当前醒来 | `awake` | 创建 `sleep=awake` Fact |
| 当前开始工作 | `work_started` | 创建 `work=working` Fact |
| 当前下班 | `work_ended` | 结束当前 `work` Fact，不推导相反状态 |
| 当天请假/休息/不上班 | `exception_created` | 创建当天 `availability=off` Exception |
| 今晚/今天加班 | `exception_created` | 创建当晚 `work=working` Exception |
| 明确长期作息 | `baseline_candidate_requested` | 只创建待确认 Baseline Candidate |
| 明确撤回旧状态 | `state_correction_observed` | 在 Processor 中覆盖匹配的 Fact/Exception，不创建相反 Fact |

Baseline 仍只使用数字时间写法，例如“以后改成 9 点上班”“以后夜班 22 点到次日 6 点”。

## 3. 典型输入与结果

| 输入 | 结果 | 原因 |
| --- | --- | --- |
| 我睡了 | `sleep_started` | 当前明确事件 |
| 我先去睡觉了 | `sleep_started` | 当前即时行动 |
| 今天太困了，准备休息 | `ignored / plan_or_hypothesis` | “准备”是计划，不是已发生状态 |
| 今天不去公司了 | `ambiguous / work_location_ambiguous` | 可能是请假、居家办公或外出 |
| 我今晚不加班了 | `state_correction_observed` | 撤回当晚加班安排 |
| 明天应该会去上班 | `ignored / future_time` | 未来计划 |
| 我今晚可能加班 | `ignored / plan_or_hypothesis` | 不确定计划 |
| 我之前说今天请假，其实没有 | `state_correction_observed` | 明确撤回当天请假 |
| 我没在睡觉 | `ignored / negation` | 否定不等于相反事实 |
| 我刚醒 | `awake` | 当前明确事件 |
| 我今天休息一天 | `exception_created` | 当天休息 |
| 今晚加班 | `exception_created` | 当晚明确加班安排 |
| 我今晚加班吗 | `ignored / question` | 疑问不形成 Observation |

明确纠正只对已存在的匹配 Fact/Exception 生效。例如“之前说今天请假，其实没有”会覆盖当前有效的 `availability=off` 记录；如果此前没有该例外，系统不会创建任何相反状态。

## 4. 测试与控制集指标

控制集位于 `tests/data/temporal_extractor_benchmark.jsonl`，共 136 条：

- 正例 66 条：睡眠、起床、工作、下班、加班、请假/休息、Baseline、纠正；
- 负例 70 条：疑问、计划/假设、过去、未来、否定、第三人称和普通聊天。

统计定义：

- Precision = 正确正例 / 所有预测为 Observation 的样本；
- Recall = 正确正例 / 全部标注正例；
- False Positive Rate = 负例被错误输出 Observation 的数量 / 全部负例；
- Unmatched Rate = Detector 未召回样本 / 全部样本。

当前结果：

| 指标 | 数值 |
| --- | ---: |
| Precision | 100.00%（66/66） |
| Recall | 100.00%（66/66） |
| False Positive Rate | 0.00%（0/70） |
| Unmatched Rate | 2.21%（3/136） |
| 无 Observation 比例 | 51.47%（70/136） |

无 Observation 比例高是因为控制集中约一半是有意拒绝的计划、否定、疑问和普通聊天，不能当作错误率。上述结果只说明当前规则满足受控回归集，不代表真实线上分布。

另有一套 120 条上线验收集和阶段一收口记录，见
[Temporal Observe 阶段一验收报告](temporal-observe-acceptance-report.md)。

开发过程中首轮出现的 6 个问题均已转为回归样本并修复：

- `今晚我睡了`：时间词位于主语之前；
- `我刚醒来`：非“醒来了”的完成表达；
- `今天我开始上班了`：时间词位于主语之前；
- `今天请了一天假`、`我请了一天假`：Detector 未召回“请…假”；
- `撤回刚才的加班`：纠正时间范围错误落到 `current` 而不是 `evening`。

## 5. 可选 LLM Disambiguator

第一阶段不调用模型。`disambiguation.py` 只定义接口和固定枚举，`main.py` 未接入任何模型调用。

### 调用条件

只允许把解析器返回 `status=ambiguous` 且仍属于当前时间范围的候选交给模型，例如：

- `work_location_ambiguous`
- `rest_ambiguous`
- `work_state_ambiguous`
- `multiple_temporal_claims`
- `affirmative_correction_not_applied`

疑问、计划、否定、过去、未来和 Baseline 候选不得交给模型改写为当前事实。

### 结构化输出

模型只能输出 `DisambiguationDecision`：

```text
status: resolved | rejected | ambiguous
intent: 固定枚举
time_scope: current | local_day | evening
correction_key: sleep | work | availability
correction_value: sleeping | awake | working | off
confidence: 0.0 - 1.0
reason_code: 短枚举字符串
```

协议中不存在任意 `observation_type`、`payload`、Fact 值或 Baseline 内容。

### 预算与失败策略

- 每条不确定消息最多调用 1 次；
- 默认超时 1.0 秒，不重试；
- 发送文本上限 240 字符，只附 Detector 命中词；
- 模型异常、超时、低置信度（低于 0.8）或组合不在白名单时，返回无 Observation；
- 日志只记录 `reason_code`、耗时和置信度区间，不记录完整消息。

### 权限边界

`TemporalExtractor.build_llm_observation()` 不使用模型提供的 Observation 结构，而是把固定枚举映射到与规则解析相同的白名单组合。未知组合、错误 scope、非法纠正目标和低于阈值的输出都会被丢弃。通过后仍只是 `extraction_method="llm"` 的 pending Observation，继续经过 Engine 校验和 Processor 权限检查。

## 6. 当前仍不自动处理的表达

- `今天不去公司了`：无法判断请假、居家办公还是外出，保留为 ambiguous；
- `我在休息`、`我休息了`：无法判断短暂休息、睡眠还是当天休假；
- `我说错了，其实还在上班`：肯定式纠正暂不自动设置新状态，避免猜测用户是否已在工作；
- `明天请假`、`下周开始夜班`：未来安排不直接写当前事实，也不创建未来 Exception；
- 仅表达感受如 `我困死了`：没有明确状态事件；
- 中文数字时间、绝对日期时间、补录历史事件：暂不支持；
- 多动作复合句如“我下班了，准备回家睡觉”：只接受可确定的当前动作；多个可执行主张会返回 ambiguous；
- 反讽、省略主体且存在第三人称、复杂条件句：宁可忽略或标记 ambiguous。
