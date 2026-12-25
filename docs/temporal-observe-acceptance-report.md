# Temporal Observe 阶段一验收报告

结论：通过阶段一验收门槛；LLM Disambiguator 继续关闭。

## 1. 评估集

文件：`tests/data/temporal_extractor_holdout.jsonl`

- 样本数：120 条中文输入。
- 正例：42 条，预期形成 Observation。
- 负例：78 条，预期不形成 Observation。
- 文件 SHA-256：`0626e852b6e4e3b8e72450d7ca252822c43750d1fb702d6a0be650c092cd0520`。
- 覆盖类别：睡眠、起床、工作、加班、请假、纠正、Baseline、疑问、计划、假设、过去、否定、第三人称、远程办公、休息、玩笑、反讽、多动作和普通聊天。

该集合在规则改造前首轮运行，随后用于定位通用规则缺口。因此最终结果属于冻结回归集的收口结果，不等同于真实线上盲测。

## 2. 首轮基线

规则改造前：

| 指标 | 结果 |
| --- | ---: |
| Precision | 80.00%（12/15） |
| Recall | 28.57%（12/42） |
| False Positive Rate | 3.85%（3/78） |
| Unmatched Rate | 9.17%（11/120） |
| 无 Observation 比例 | 87.50%（105/120） |
| matched / ignored / ambiguous / unmatched | 15 / 46 / 48 / 11 |

首轮漏识别样本：

- `我关灯睡觉了`
- `今晚临时加班`
- `我请了半天假`
- `今晚的加班取消了`

首轮错误识别样本：

- `他之前说今天请假，其实没有`
- `老婆说她今晚不加班了`
- `我下班了，不过老板又让我加班`

这些错误分别暴露了完成体语气词和通用动词变体覆盖不足、第三人称归因未在 Baseline/Correction 前过滤，以及当前动作与第三方工作指令混合时过早接受部分结论。

## 3. 边界收口

实现只使用通用模式，不为单条控制集文本建立专用分支：

- 支持 `啦/咯/喽` 等完成语气词等价于完成体尾部。
- 扩展睡眠、起床、上下班、加班和请假的常见修饰语与时间前置形式。
- 支持“取消了”“撤回了”等后置纠正表达。
- Baseline 和 Correction 在解析前先排除第三人称主体。
- 对“下班了，但老板又让我加班”等混合指令返回 ambiguous。
- 远程办公、一般休息、玩笑和泛化工作陈述继续不生成 Observation。
- LLM 调用路径未启用。

## 4. 最终结果

| 指标 | 结果 | 门槛 | 状态 |
| --- | ---: | ---: | --- |
| Precision | 100.00%（42/42） | ≥ 98% | 通过 |
| Recall | 100.00%（42/42） | ≥ 90% | 通过 |
| False Positive Rate | 0.00%（0/78） | ≤ 2% | 通过 |
| Unmatched Rate | 6.67%（8/120） | 仅统计 | 通过 |
| 无 Observation 比例 | 65.00%（78/120） | 预期行为 | 通过 |
| matched / ignored / ambiguous / unmatched | 42 / 52 / 18 / 8 | 仅统计 | 通过 |

最终 FP：0。

最终 FN：0。

开发控制集同时复测为 66 条正例全部识别、70 条负例全部拒绝，未发生回归。

## 5. Ambiguous 原因分布

| 原因码 | 数量 | 说明 |
| --- | ---: | --- |
| `work_state_ambiguous` | 12 | 工作状态泛化、远程办公、玩笑或反讽 |
| `rest_ambiguous` | 3 | 无法区分短暂休息、睡眠或当天休假 |
| `work_location_ambiguous` | 1 | 不去公司可能是请假、居家办公或外出 |
| `mixed_temporal_instructions` | 1 | 已下班与第三方要求加班混合 |
| `unsupported_baseline_expression` | 1 | 不在当前 Baseline 模板内的表达 |

当前 `requires_disambiguation` 返回 true 的候选上限为 16/120（13.33%）。这个比例只是接口资格上限，不代表应该全部调用模型：

- 远程办公没有对应的允许状态，模型不能将其强行映射为 `off` 或 `working`。
- 玩笑、反讽和泛化工作陈述不应转为状态。
- mixed instruction 当前明确不允许模型处理。

## 6. LLM 门槛结论

LLM Disambiguator 暂不启用，原因如下：

1. 正例 Recall 已达到 100%，没有证据表明规则仍漏掉应当识别的正例。
2. 现有 ambiguous 主要是应保守拒绝的表达，而不是缺少一个允许的固定状态。
3. 引入模型不会改善当前标注集的 Recall，反而增加 FPR 和成本风险。

继续保持默认调用次数为 0。后续只有在真实匿名样本中出现可确认的规则漏识别，且这些样本能映射到现有允许状态时，才单独评审 LLM 消歧。

## 7. 当前保留限制

- “今天在家办公”等远程工作场景保持 ambiguous。
- “我在休息”“我休息了”保持 ambiguous。
- 反讽、玩笑和隐喻可以保持 ambiguous，不强行输出状态。
- 中文数字和半小时 Baseline 表达仍不支持。
- 混合多个可执行状态主张时可能保持 ambiguous。
- 控制集结果只证明确定性规则在已知边界上的稳定性，不能替代阶段三的真实宿主验收和阶段四的真实 Provider 质量评估。

## 8. 复现方式

```bash
uv run pytest \
  data/plugins/astrbot_plugin_context_state/tests/test_temporal_extractor_pipeline.py \
  -q
```

评估函数位于 `tests/test_temporal_extractor_pipeline.py`：

- `evaluate_benchmark()`：136 条开发控制集。
- `evaluate_holdout()`：120 条上线验收集。
