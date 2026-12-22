# 知识库索引

打开 [[治理看板.base|治理看板]]，查看待审草稿、缺元数据的笔记和已废弃归档。

| 目录 | 用途 |
| --- | --- |
| `00-inbox/` | 等待人工审阅的笔记 |
| `10-research/` | 调研结果与证据 |
| `20-decisions/` | 决策与选择理由 |
| `30-playbooks/` | 可复用的操作步骤 |
| `40-concepts/` | 术语和概念说明 |

## 新建与审阅

在 Obsidian 中启用核心插件 **Templates**，将模板文件夹设为 `_templates`，并启用 **Bases**。在收件箱创建空白笔记，通过「Templates：插入模板」选用对应模板。模板将 `id` 留空。填写 `title`、`tags` 和 `summary`，按需要分配唯一 ID，并在审阅时检查最近更新日期。

审阅通过后，将 `status` 改为 `verified`，再把笔记移入对应的正式目录。收件箱中的笔记始终待审。需要归档时，在正式目录将该笔记的 `status` 改为 `deprecated`。

## 保存 Git 历史

在此 Vault 的终端中用 `git status` 查看变更，用 `git add` 暂存要保存的文件，再运行 `git commit -m "记录知识库变更"` 提交。初始化只准备本地 Git 仓库。显式提交快照的 `memkb vault-snapshot` 命令由 Story 5.1 交付。
