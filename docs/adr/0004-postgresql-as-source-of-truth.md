# 0004 - PostgreSQL 18 作为单一事实真相源，Redis 收敛为热缓存与控制平面

- 状态：Accepted（替代 [ADR-0001](0001-redis-as-source-of-truth.md)）
- 日期：2026-12-28
- 关联：[RFC-0001](../archive/rfc/0001-event-driven-actor-architecture.md)、[RFC-0002](../archive/rfc/0002-architecture-closure-and-flagship-polish.md)

## 背景

ADR-0001 时期将 Redis 作为角色实时状态真相源、PostgreSQL 作为异步镜像。实际运行中暴露出三个结构性问题：

1. **双写仲裁失真**：API 旁路写入（手动移动、礼物投递、档案重置）与角色 Tick 并发修改状态时，无法以 Redis 为唯一基准判断哪次写入更新。
2. **跨进程事件丢失**：状态变更与主动分享、配置热更广播不在同一事务边界内，进程崩溃会产生“已写库未广播”或“已推送但回滚”的幽灵状态。
3. **恢复窗口滞后**：Redis 重启或内存清空时，PG 镜像存在对账周期级滞后。

## 决策

**PostgreSQL 18 为全部业务状态、记忆、关系与领域事件的单一事实真相源；Redis 8 严格收敛为低延迟热缓存、分布式锁、O(1) 社交会话索引、Lua 原子熔断/预算/限流与跨进程事件总线。**

具体约束如下：

- **写路径顺序**：所有状态变更先在 PostgreSQL 单事务内完成提交（含 `character_states` 乐观锁 `version + 1`、`action_records`、`character_state_history`、`outbox_events` 与 ReAct 暂存产物），提交成功后再经 `fenced_state_write` Lua 脚本刷新 Redis 热缓存 `char:{id}:state`。
- **失锁防护**：世界引擎（`WorldEngine`）通过 `world:fence:epoch` CAS 写 `world:state`，失锁立即中止后续 PG 事件与快照写入；角色 Tick 与 API 写路径使用持有者 token + 看门狗续租 + fencing CAS，拒绝滞后覆盖。
- **跨进程一致投递**：跨副本广播（`share.created`、`admin.command` 等）同事务落入 `outbox_events`，由 `OutboxRelay`（`FOR UPDATE SKIP LOCKED`）投递至 Redis Streams + Pub/Sub，消费侧支持 Consumer Group、`XAUTOCLAIM` 断点续传与死信流。
- **单向自愈**：启动回灌（`src/core/rehydration.py`）与周期对账（`src/core/reconcile.py`）统一执行 `pg_to_redis` 单向校准，绝不反向用陈旧缓存覆写 PostgreSQL。

## 后果

- **收益**：消除双库仲裁分歧；Redis 彻底故障或清空后，重启即可从 PG 权威表无损恢复全部角色状态、最新世界快照与场景占用索引。
- **代价**：写路径需遵守“短事务、事务外执行 LLM/HTTP I/O、提交后再刷 Redis 缓存”的纪律；嵌套批处理需通过 `src/db/session.py` 的 `savepoint()` 保证回滚时同步撤回 `post_commit` 回调。
