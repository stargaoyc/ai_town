# 历史文档归档说明

本目录存放项目演进过程中已被替代或合并的历史设计文档、分析报告与早期草稿，仅用于追溯历史决策，不作为当前实现的事实依据。

| 归档文件 | 归档原因 | 当前替代文档 |
| --- | --- | --- |
| `architecture-v1.md` | 早期架构总览，包含已移除的 LangChain 双栈说明 | [总体架构设计](../architecture.md) |
| `detailed-architecture.md` | 停留在早期 8 迁移阶段，仍以 Redis 为状态真相源并引用 LangChain | [总体架构设计](../architecture.md)、[数据模型设计](../data-model.md) |
| `api-spec-v1.md` | 早期草稿，包含未落地的 `{code, message, data}` 包装格式与旧路由 | [API 设计文档](../api-spec.md)、`packages/backend/openapi.json` |
| `deployment-v1.md`、`docker-deployment.md` | 两份部署文档重叠且部分端口/参数已过时，现已合二为一 | [部署与运维指南](../deployment.md) |
| `getting-started.md` | 早期长篇入门教程，内容与 README 和开发指南高度重复 | [README](../../README.md)、[开发指南](../development-guide.md) |
| `module-system-v1.md` | 包含未落地的 `module_configs` 表与旧模块管理器设想 | [总体架构设计](../architecture.md)、`src/tools/registry.py` |
| `roadmap-v1.md` | 早期 Phase 0–5 历史任务清单（均已完成） | [CHANGELOG](../../CHANGELOG.md)、[RFC 目录](../rfc/) |
| `cognition-and-group-dynamics.md` | 单次迭代纪要，内容已吸收进记忆系统文档 | [记忆系统设计](../memory-system.md) |
| `rfc/0001`–`0006` 及评测报告 | 已完全落地的历史演进 RFC 与离线评测报告 | [RFC 索引](../rfc/README.md)、[总体架构设计](../architecture.md) |
| `design-improvement-and-fixes.md`、`gap-analysis.md`、`mcp-improvement-analysis.md`、`yuiju-comparison.md` | 早期架构评审、差距分析与竞品调研记录 | [RFC 索引](../rfc/README.md)、[ADR 目录](../adr/README.md) |
