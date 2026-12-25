# Temporal 运行可靠性阶段二验收报告

结论：阶段二通过验收，未新增后台任务、Schema 迁移或 Core 数据模型字段。

## 1. Pending Observation 恢复

实现位置：`core/engine.py`。

插件初始化时，Engine 在消息 Handler 开始接收前扫描 `pending` Observation：

1. 按 `subject_id / domain / observed_at / id` 分组排序。
2. 获取同主体、同领域最新 `processed` Observation 的 `observed_at` 作为水位线。
3. 早于或等于水位线的 pending 不重放，通过现有 `apply_processing(..., None)` 路径标记为 rejected。
4. 晚于水位线的 pending 使用现有主体锁顺序处理。
5. 同一主体/领域遇到处理失败后立即停止该组恢复，剩余记录保持 pending，等待下个插件生命周期重试。
6. 不同主体和领域互不阻塞，恢复失败不会阻止插件完成初始化或影响普通聊天。
7. 同一 Engine 生命周期只尝试恢复一次，不启动后台轮询任务。

SQLite Repository 新增两个只读查询：

- `list_pending_observations()`
- `get_latest_processed_observed_at(subject_id, domain)`

恢复不会修改 Observation、Fact、Exception、Baseline 或 Audit 数据结构，也不会创建新的 Schema 版本。

## 2. 幂等身份审计

已确认 AstrBot 4.30.5 的 `AstrMessageEvent.get_self_id()` 提供机器人账号身份。AstrBot Adapter 的幂等键现由以下字段组成：

```text
platform_id : bot_id : message_id
```

约束关系：

- 数据库唯一约束仍是 `(subject_id, idempotency_key)`。
- `subject_id` 已包含平台实例和发送者，保证不同用户隔离。
- `platform_id` 区分宿主中的适配器实例。
- `bot_id` 区分同一平台实例下的机器人账号。
- `message_id` 区分具体消息。
- 每个字段使用 URL 百分号编码，避免冒号等分隔符碰撞。
- 宿主未提供 `bot_id` 时回退到原有的 `platform_id : message_id` 格式。

## 3. 总超时预算

服务与上下文注入不再把时区查询和状态快照查询拆成两个独立预算。

### 只读服务

`get_subject_timezone()` 与 `get_context()` 共用同一个 2 秒 `asyncio.timeout`。

### Context Provider

`resolve_effective_timezone()` 与 `get_context()` 共用同一个 2 秒 `asyncio.timeout`。超时后不追加临时上下文，主插件 Hook 的外层异常处理保证普通聊天继续。

## 4. 验证覆盖

新增 `tests/test_recovery.py` 与身份回归：

- 水位线之后的两条 pending 按时间顺序恢复，最终 Projection 为最新状态。
- 重复启动不会重复创建 Fact 或 Audit。
- 早于水位线的 pending 被 rejected，不生成状态。
- subject A 的水位线不会拒绝 subject B 的合法 pending。
- 单条恢复失败后 Observation 保持 pending，其他主体继续恢复，普通 `observe()` 仍可工作。
- 同生命周期重复调用 `initialize()` 不再次恢复；新生命周期会重试仍有资格的 pending。
- 不同 `bot_id` 生成不同幂等键，缺失 `bot_id` 时保留兼容回退。
- 服务查询超过总预算时抛出 `TimeoutError`。
- Context Provider 的时区查询和快照查询合计超过总预算时跳过注入。

完整插件回归结果：`73 passed`。

## 5. 当前边界

- 恢复面向单进程插件生命周期，不提供多进程竞争恢复。
- 没有新增 `processing_attempts` 或 `last_error_code` 持久字段；每次插件启动最多尝试一次，持续失败会保留 pending。
- 恢复优先使用主体已保存时区，未保存时回退 UTC；当前不新增 Observation 时区字段。
- 不提供后台重试、队列或独立 Worker。
