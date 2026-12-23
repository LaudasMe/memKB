# 知识库索引

打开 [[治理看板.base|治理看板]]，查看待审草稿、缺元数据的笔记、已废弃归档和复用模板。

| 目录 | 用途 |
| --- | --- |
| `00-inbox/` | 等待人工审阅的笔记 |
| `10-research/` | 调研结果与证据 |
| `20-decisions/` | 决策与选择理由 |
| `30-playbooks/` | 可复用的操作步骤 |
| `40-concepts/` | 术语和概念说明 |
| `50-kits/` | 可复用模板套件的使用说明卡 |
| `_assets/kits/` | 与 `50-kits/` 说明卡绑定的受管模板附件（不进入检索索引） |

## 新建与审阅

在 Obsidian 中启用核心插件 **Templates**，将模板文件夹设为 `_templates`，并启用 **Bases**。在收件箱创建空白笔记，通过「Templates：插入模板」选用对应模板。模板将 `id` 留空。填写 `title`、`tags` 和 `summary`，按需要分配唯一 ID，并在审阅时检查最近更新日期。

新增复用模板说明卡时，使用 `_templates/kit.md`，将实际模板文件或子目录放入 `_assets/kits/`，并在 `template_files` 中填写 Vault 相对路径列表。

审阅通过后，将 `status` 改为 `verified`，再把笔记移入对应的正式目录。收件箱中的笔记始终待审。需要归档时，在正式目录将该笔记的 `status` 改为 `deprecated`。

## 保存 Git 历史

在此 Vault 的终端中用 `git status` 查看变更，用 `git add` 暂存要保存的文件，再运行 `git commit -m "记录知识库变更"` 提交。初始化只准备本地 Git 仓库。显式提交快照请运行 `memkb vault-snapshot`。
