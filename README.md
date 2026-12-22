# AstrBot Context State Engine

维护用户明确表达的时间状态，并在原生 AstrBot Runtime 的模型请求中按需临时注入精简状态上下文。

## 能力

- 从私聊明确短语提取睡眠、清醒和工作状态事件；
- 支持当天 Exception、长期 Baseline 版本和显式确认流程；
- 将 Observation、Fact 与 Audit 持久化到插件数据目录下的 SQLite；
- 支持状态修正、撤销和历史查询；
- 按用户时区和冲突优先级计算当前状态；
- 仅在原生 `astrbot` Runtime 中追加临时上下文块；
- 提供 `/状态` 命令组，别名 `/status`。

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

## 离线验证

```bash
uv run pytest data/plugins/astrbot_plugin_context_state/tests -q
```
