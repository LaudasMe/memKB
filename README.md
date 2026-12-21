# memKB 代码仓

**memKB** 是单机跨本地 Agent 的全局记忆与 Obsidian 知识库引擎（CLI + stdio MCP Server + 通用 Skill）。

- **PM 管理仓入口**：[memKB](../memKB/README.md)
- **当前架构方案**：[跨 Agent 全局记忆与知识库架构方案 V1.0](../memKB/产品设计/跨Agent全局记忆与知识库架构方案-V1.0.md)
- **当前开发状态**：`main` 为干净基线，**等待 PM 管理仓完成正式《版本需求单》、详细 SPEC 与验收清单并经确认后再启动正式开发**。

## 历史原型归档

- 2026-12-21 提前实现的 M2 技术原型已完整归档至独立分支 **`archive/poc-m2-2026-12-21`**（标签 **`poc-m2-2026-12-21`**，提交 `a44358c`），不作为正式实现基线。
- 配套 Codex（`gpt-6.3-astra` / `high`）独立评审结论与 24 项问题详见：[2026-12-21-memKB方案与M2实现评审-R1.md](../memKB/reviews/2026-12-21-memKB方案与M2实现评审-R1.md)。

## 目录占位

- `src/`：正式源码目录（待 SPEC 冻结后开工）
- `tests/`：自动化与多进程并发验收测试目录
- `skills/`：跨端通用 `memory-kb` Skill 与三端接入说明
