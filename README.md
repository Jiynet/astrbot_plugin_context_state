# AstrBot Context State Engine

维护用户明确表达的时间状态，并在原生 AstrBot Runtime 的模型请求中按需临时注入精简状态上下文。

## 能力

- 从私聊明确短语提取睡眠、清醒和工作状态事件；
- 通过候选召回与确定性语义解析区分事实、计划、否定、疑问和纠正；
- 支持当天 Exception、长期 Baseline 版本和显式确认流程；
- 将 Observation、Fact 与 Audit 持久化到插件数据目录下的 SQLite；
- 支持状态修正、撤销和历史查询；
- 按用户时区和冲突优先级计算当前状态；
- 仅在原生 `astrbot` Runtime 中追加临时上下文块；
- 提供 `/状态` 命令组，别名 `/status`；
- 通过进程内插件服务提供只读 `get_context()` 查询。

## 命令

- `/状态`：查看当前状态、依据、有效期和待确认 Baseline；
- `/状态 历史`：查看最近审计记录；
- `/状态 修正 <睡觉|清醒|工作|休息|撤销>`：应用当前主体的显式修正；
- `/状态 确认`：确认待定长期 Baseline；
- `/状态 拒绝`：拒绝待定长期 Baseline；
- `/状态 时区 <IANA>`：保存当前主体时区。

## 配置

- `enabled`：是否启用状态管理和上下文注入，默认 `true`；
- `max_context_chars`：临时状态卡最大字符数，默认 `1200`，允许范围 `200-4000`。

数据库路径：

```text
data/plugin_data/astrbot_plugin_context_state/context_state.sqlite3
```

临时状态卡通过 `.mark_as_temp()` 注入当前请求，不会进入后续恢复的持久对话历史。

Observe 识别规则、控制集指标和可选 LLM 接口约束见
[Temporal Observe 识别规则与评估](docs/temporal-observe-recognition.md)。

Schema 升级前会在同目录生成 `context_state.sqlite3.pre-migration-vN.bak` 备份。

## 只读插件服务

服务 ID：`context-state`

```python
await service.get_context(
    platform_id="lark-primary",
    platform_user_id="user-1",
    domains=["temporal"],
)
```

返回值是带 `schema_version` 的 JSON 兼容快照。服务只公开查询，不提供写入、修正或历史方法；插件重载后旧句柄由 AstrBot 自动失效。

## 数据保留与隐私

- MVP 在本机 SQLite 中保留结构化 Observation、Fact、Exception、Baseline、Candidate 和 Audit；
- 默认不把完整原始聊天文本、昵称或完整 Audit 放入状态卡；
- 暂不实现自动清理、导出或彻底删除命令；
- 插件状态能力不可用或超时时跳过本轮注入，不影响正常聊天；
- 临时上下文会随当前请求发送给用户配置的模型 Provider。

结构化遥测只记录事件名、匿名主体引用、领域、原因码、耗时和 Schema 版本，不记录完整消息或状态卡。

## 离线验证

```bash
uv run pytest data/plugins/astrbot_plugin_context_state/tests -q
```
