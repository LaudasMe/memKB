# memKB 代码仓

memKB 是本机跨 Agent 偏好记忆与 Obsidian 知识库引擎。

- [PM 管理仓](../memKB/README.md)
- [V1.0 正式 SPEC 与验收清单](../memKB/版本需求/V1.0-正式SPEC与验收清单.md)已冻结，正式开发按该版本推进。
- [V1.0 代码仓骨架与模块边界方案](../memKB/产品设计/memKB-V1.0-代码仓骨架与模块边界方案.md)

## 初始化本地工作区

在 macOS 上使用 Python 3.9 或更高版本及 Git。从代码仓根目录运行以下任一入口。

```sh
python3 -B -m memkb init
./bin/memkb init
```

状态根目录使用 `MEMKB_ROOT`，默认是 `~/.memkb`。Vault 首次使用 `MEMKB_VAULT`，默认是 `~/Documents/AgentKB`。两个目录必须物理分离。初始化会在 Vault 中准备本地 Git 仓库和 `.gitignore`，然后将 Vault 身份保存到状态目录的 `config.json`。同一个 Vault 可以重复初始化。要初始化另一个 Vault，请使用独立的状态目录。

## 开发和测试

```sh
python3 -I -B tests/run_isolated.py
```

测试为每个用例创建独立的临时 HOME、状态、Vault、bin、Skill 和三端配置夹具。代码按运行基座、核心业务与运维、统一接入三层组织于 `memkb/`。

Story 1.1 提供基础初始化及相关隔离与路径检查。V1.0 正式验收由 A1 至 A7 分别记录，覆盖全量自动化、Obsidian GUI、Codex、Antigravity、DeepSeek Harness、备份恢复和真实环境前后比对。各项以对应验收清单和实际记录为准。

## 历史原型

2026-12-21 的 M2 技术原型归档于 `archive/poc-m2-2026-12-21`（标签 `poc-m2-2026-12-21`）。评审记录见 [M2 实现评审 R1](../memKB/reviews/2026-12-21-memKB方案与M2实现评审-R1.md)。
