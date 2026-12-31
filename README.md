# memKB

**memKB** 让同一台机器上的 Codex、Antigravity、DeepSeek Harness 等 AI Agent 共享你的长期偏好和 Obsidian 知识库。换一个 Agent 或开启新会话后，仍可按需读取同一份偏好、查找知识笔记或保存待审核的草稿。其他宿主可以通过 CLI 或 MCP stdio 接入。

- **偏好记忆**保存用户明确确认的长期偏好，并为还需确认的偏好提供候选箱。Agent 通过 SQLite 读取，用户可查看生成的 `views/USER.md`。
- **知识库**用 Obsidian Markdown 保存调研、决策、操作指南、概念、复用模板和案例。Agent 可以检索和写草稿，正式笔记由用户审核。
- **当前源码版本为 `1.4.0`**。程序只依赖 Python 标准库，CLI 与 MCP stdio 共用 10 个业务工具，无需 API Key 即可使用 memKB 本身。

---

## 环境要求

- **操作系统**：macOS（主验证环境；APFS 下已覆盖 AT-18 性能基线）
- **Python**：`>= 3.9`（自带 SQLite 需支持 FTS5 `trigram` 分词；缺失时偏好域仍完全可用，知识域返回降级提示）
- **Git**：用于初始化和管理 Vault 本地仓库快照
- **可选**：Obsidian（建议 1.11.5+），用于人工审阅草稿、晋升状态与使用 `治理看板.base`

---

## 快速安装

克隆仓库，然后从仓库根目录预览并安装。安装会将命令软链指向这个目录，请把源码放在准备长期保留的位置。

```sh
git clone https://github.com/LaudasMe/memKB.git
cd memKB

# 1. 先预览安装步骤（不写入任何文件）
./scripts/install.sh --dry-run

# 2. 执行安装
./scripts/install.sh
```

`install.sh` 会完成以下操作：
1. 软链命令入口到 `~/.local/bin/memkb`（使用 `python3 -I -B` 隔离外部 `PYTHONPATH`）
2. 首次安装时复制通用 Skill 到 `~/.agents/skills/memory-kb/SKILL.md`
3. 初始化状态目录 `MEMKB_ROOT`（默认 `~/.memkb`）与 Vault 目录 `MEMKB_VAULT`（默认 `~/Documents/AgentKB`），创建目录骨架、本地 Git 仓库、`.gitignore`、`INDEX.md`、`治理看板.base` 和 6 类 `_templates/*.md`
4. 完成后自动输出 `print-config`（三端可复制 MCP 配置片段）和 `doctor`（只读体检 JSON）

> **注意**：`install.sh` **不会**自动修改 Codex、Antigravity 或 DeepSeek Harness 的宿主配置文件；请按输出的 `print-config` 片段手动完成接入。

安装后，可以直接验证偏好库与知识库。新建的工作区会显示空的偏好和笔记统计。

```sh
export PATH="$HOME/.local/bin:$PATH"
memkb pref read
memkb kb map
```

使用版本包时，请先阅读[升级与回滚指南](UPGRADE.md)，使用目标版本提供的升级脚本。

### 从旧版源码升级模板与目录

先暂停共用工作区的旧版 MCP、CLI 写入和索引同步。普通 init 只修复旧库已启用的目录。已有同名案例目录时，先核对预览范围和[确认步骤](UPGRADE.md)。

```sh
# 预览可安全升级的未修改原始资产
./scripts/install.sh --dry-run --upgrade-templates

# 执行升级（仅覆盖字节未改动的原始发布资产，保留用户手改文件并记录新 template_version）
./scripts/install.sh --upgrade-templates
```

### 仅初始化工作区（不安装 bin 软链与 Skill）

```sh
python3 -B -m memkb init
# 或
./bin/memkb init
```

### 目录与绑定约束

- `MEMKB_ROOT`：状态根目录，默认 `~/.memkb`（存放 `config.json`、`preferences.sqlite`、`draft_state.sqlite`、`kb-index.sqlite`、`views/USER.md`，以及按需创建的 `usage_stats.sqlite`）
- `MEMKB_VAULT`：知识库根目录，默认 `~/Documents/AgentKB`
- 两个目录必须物理分离、不得互相包含或与宿主配置目录重叠
- 同一 Vault 可重复执行 `init`；如需管理另一套 Vault，请为 `MEMKB_ROOT` 指定独立目录

### 数据存放与宿主访问

偏好、笔记、索引和阅读统计由 memKB 存在本机。`vault-snapshot` 把 Vault 提交到它自己的本地 Git 仓库。`backup` 备份偏好库和草稿状态库，Vault 笔记和附件需要另行备份。

接入 MCP 后，宿主可以通过工具读取偏好和笔记。若宿主使用云端模型，请按宿主的数据处理规则决定哪些内容可供它读取。提交公开反馈前，请从日志和 `doctor` 输出中移除个人路径、笔记内容及凭据。

---

## 接入宿主与 Obsidian

### 1. 生成三端 MCP 配置并体检

```sh
memkb print-config
memkb doctor
# 指定非默认 DSH 配置文件或 Cordis overlay
memkb doctor --dsh-config /path/to/cordis.patch.yml
```

`print-config` 会输出已展开绝对路径的配置片段（请确保 `~/.local/bin` 在 `PATH` 中，或直接使用输出中的绝对路径）：
- **Codex**：`codex mcp add` 命令与 `config.toml` `[mcp_servers.memkb]` 片段
- **Antigravity（AGY）**：`~/.gemini/config/mcp_config.json` `mcpServers.memkb` 片段
- **DeepSeek Harness（DSH）**：通用 `mcpServers` YAML 与原生 Cordis `cordis.patch.yml` `- insert:` 数组片段

`doctor` 为**严格只读**检查，不会建库、写盘或触发懒同步，输出包括 Python / SQLite FTS5 `trigram`、命令入口、Skill、工作区绑定、Vault 与模板校验、`kit` 断链/孤儿资产巡检、三库健康状态与三端宿主配置诊断。

应用配置后重启对应宿主的 MCP 进程，再让 Agent 读取当前长期偏好，或列出知识库中的笔记类型。随仓库提供的 [`memory-kb` Skill](assets/skill/memory-kb/SKILL.md) 包含读取、草稿审核和偏好候选的使用规则。

### 2. Obsidian 知识库结构

```text
AgentKB/
├── 00-inbox/        # Agent 新建草稿默认落盘目录（人工审核后迁入对应正式目录）
├── 10-research/     # type: research
├── 20-decisions/    # type: decision
├── 30-playbooks/    # type: playbook
├── 40-concepts/     # type: concept
├── 50-kits/         # type: kit（复用模板说明卡，V1.1 新增）
├── 60-cases/        # type: case（具体实践、结果与证据）
├── _assets/         # 受管附件目录（默认子目录 _assets/kits/，不进入索引）
├── _templates/      # 6 类笔记模板骨架（Agent 写草稿时按当前模板动态校验 ## 章节）
├── INDEX.md         # 主题地图
└── 治理看板.base    # Obsidian Bases 看板视图（案例库 / 待审草稿 / 缺元数据待整理 / 已废弃归档 / 复用模板）
```

**V1.1 核心变化**：
- **草稿正文结构守门**：`kb_write_draft` 动态读取当前 Vault `_templates/<doc_type>.md` 的必需 `##` 章节，拦截缺节、空节、占位符空壳和重复节（不强制 H1、不限制顺序、允许追加额外 `##` 节）。重试前请核对请求登记状态。
- **复用模板套件（`kit`）**：说明卡放 `50-kits/`，独立模板文件或子目录套件放 `_assets/`（如 `_assets/kits/`）；支持 `template_files`、`file_format`（声明/自动推断对比）与 `template_version`，读写均严格拦截路径越界与跳出 `_assets/` 的符号链接，草稿期允许占位路径，`doctor` 提供断链与孤儿附件只读巡检（仅被 `deprecated` 说明卡引用的附件单列为历史引用）。

### 3. 可选的本机工具入口

`playbook` 笔记可以用 `tool_entrypoint` 声明一个相对于 `tools_root` 的单文件入口。先准备独立于状态目录和 Vault 的本机工具目录，再绑定并检查。

```sh
memkb init --tools-root /absolute/path/to/memkb-tools
memkb doctor
memkb kb search --query 关键词 --doc-type playbook
```

`kb_read` 可报告入口是否存在。是否执行脚本由宿主和用户决定，执行前应核实脚本内容及本次授权。

---

## 常用命令速查

### 10 个共享业务工具（CLI / MCP 行为一致）

| 域 | MCP 工具名 | CLI 子命令 |
| --- | --- | --- |
| 偏好 | `pref_read` / `pref_upsert_direct` / `pref_revoke` | `memkb pref ...` |
| 候选 | `candidate_append` / `candidate_list` / `candidate_adjudicate` | `memkb candidate ...` |
| 知识 | `kb_map` / `kb_search` / `kb_read` / `kb_write_draft` | `memkb kb ...` |

所有业务子命令均支持 `--arguments-json FILE` 或 `--arguments-json -`（UTF-8 JSON 对象，最大 4 MiB），避免长 Markdown 触发 shell 参数限制；查看具体参数使用 `memkb <域> <子命令> --help`。

### 运维与服务命令

```sh
memkb mcp                                       # 启动 MCP stdio 服务
memkb stats --window 30d --top 10                # 只读查看近期笔记阅读活跃度
memkb stats --json                              # 以 JSON 输出本机统计
memkb backup --out /path/to/backup-dir          # 在线备份两个持久库（preferences + draft_state）并生成 manifest.json
memkb restore --from /path/to/manifest.json --confirm   # 崩溃安全恢复两库并推进 USER.md 序号
memkb purge-pref --pref-id <ID> --confirm       # 彻底清理指定偏好及关联历史/候选/回执并执行维护
memkb reindex                                   # 从 Vault 全量重建可删衍生索引 kb-index.sqlite
memkb vault-snapshot                            # 显式提交当前 Vault 到本地 Git 仓库
```

---

## 代码结构

```text
memKB/
├── bin/memkb                  # 轻量启动入口（支持软链解析真实路径，-I -B 隔离）
├── scripts/                   # 安装、版本升级与回滚脚本
├── assets/
│   ├── skill/memory-kb/       # 跨 Codex / AGY / DSH 通用 Skill
│   └── vault/                 # 默认 Vault 资产（INDEX.md、治理看板.base、6 类 _templates/）
├── memkb/                     # Python 源码
│   ├── __init__.py            # 程序版本与状态库 schema 版本
│   ├── __main__.py            # python3 -m memkb 入口
│   ├── runtime.py             # 配置读写、路径护栏、错误码、目录锁、原子写盘
│   ├── db.py                  # SQLite WAL/FK/事务/只读子进程快照/在线备份/InvalidSnapshot
│   ├── pref_store.py          # 偏好域、候选箱、USER.md 刷新、purge 与自身诊断/快照校验
│   ├── kb_parser.py           # 受限 YAML 解析、目录×状态判定、Markdown 章节与模板校验
│   ├── kb_resources.py        # _templates/ 只读加载与 _assets/ 边界/kit 资产检查
│   ├── kb_store.py            # Vault 扫描、地图、FTS5 trigram 索引、检索与实时读取
│   ├── kb_draft.py            # 草稿持久幂等库、先占坑崩溃恢复、排他原子发布与自身校验
│   ├── ops.py                 # 工作区初始化、安装升级、Git 快照与共享运维检查
│   ├── ops_hosts.py           # 三端配置生成、TOML/JSON/YAML 解析与比对（兼容 Python 3.9+）
│   ├── ops_doctor.py          # 严格只读诊断与 kit 引用/孤儿资产巡检
│   ├── ops_recovery.py        # 在线备份、崩溃安全恢复与确认后偏好清理编排
│   ├── contracts.py           # 10 工具统一 Schema、严格参数校验与分发
│   ├── usage_stats.py、stats_report.py  # 本机阅读统计与报告
│   ├── cli.py                 # CLI 参数解析与命令路由
│   └── mcp_server.py          # 原生 JSON-RPC 2.0 stdio MCP 服务与双域故障隔离
└── tests/                     # 使用独立临时目录运行的 unittest 测试
    ├── run_isolated.py        # 外层隔离运行器（强校验零失败、零错误、零跳过）
    ├── helpers.py             # 临时 HOME/state/vault/bin/Skill/三端夹具
    ├── test_boundaries.py     # AST 依赖规则 B1–B9、零私有耦合、契约与 kit 诊断基线
    ├── test_pref.py           # 偏好、候选与清理测试
    ├── test_kb.py             # 知识库解析、索引、草稿与恢复测试
    ├── test_mcp.py            # MCP 协议矩阵、故障隔离与 CLI/MCP 一致性
    ├── test_ops.py            # 工作区、资源交付、安装升级与宿主解析
    ├── test_recovery.py       # 备份、恢复与崩溃中断测试
    ├── test_perf.py           # AT-18 500 篇性能验收
    ├── test_v11.py            # 模板校验与 kit 复用模板验收
    ├── test_usage_stats.py、test_stats_report.py  # 阅读统计与报告测试
    └── test_playbook_tools.py # 外置工具入口测试
```

---

## 保存和复用案例

例如，用户要求保存一次售后试点时，先检查标题、标签、摘要、正文、链接和来源中的客户名称、联系人和敏感数字。以下示例使用虚构材料。为每次独立保存分配唯一请求号，重试时保留原始参数。

```sh
memkb kb write-draft --request-id example-after-sales-01 --doc-type case \
  --title 售后分派试点 --summary 试点人员反馈分派更快 --tags 售后 试点 \
  --invocation-mode reference --source-note 脱敏试点记录 --body-md '## 背景与目标
试点团队希望缩短故障分派时间。
## 具体做法
团队按故障类别预分派并人工复查。
## 结果与证据
试点人员在复盘记录中反馈分派更快，未记录前后耗时。
## 经验与启示
下一次试点应先采集基线。'
```

核对回执的 `note_id`、`rel_path`、`saved` 和 `indexed`。在 Obsidian 打开待审草稿，核对证据后把状态改为 `verified`，再移入 `60-cases/`。留在收件箱的文件仍按草稿处理。正式目录里未填状态的案例默认可见，须保留“状态未填写”说明。废弃时将状态改为 `deprecated`。

```sh
memkb kb search --query 售后 --doc-type case --tags 售后 试点
memkb kb read --target '<搜索返回的稳定 ID>' --section 结果与证据
memkb stats --type case --window 30d --json
```

六类知识都可以在文件头逐篇填写 `invocation_mode`。Agent 每次采用前都要读最新原文。模式控制发现和使用方式，文件访问、运行工具、覆盖、披露和发布都要另行核实授权。

| 属性 | 何时使用 |
| --- | --- |
| 省略或 `auto` | 默认发现，核实条件后引用事实或采用适用指南与套件 |
| `explicit` | 用户要求查库、解释或使用指定条目时，可在 search、map 加 `--include-explicit`。用户明确指定本次使用后才可加入交付或套用 |
| `reference` | 可以引用核实的事实，即使用户点名也只能解释流程 |
| 空值或非法值 | 通过 doctor 定位 `INVALID_INVOCATION_MODE`。按 ID 或路径读取查错。删除整个属性或填 `auto` 才能恢复默认 |

草稿与废弃状态另需 `--include-drafts`、`--include-deprecated`，按目标读取用 `--allow-draft`、`--allow-deprecated`。地图只列活跃及按需展示的草稿，模式只过滤近期列表。损坏的收件箱文件可按路径加 `--allow-draft` 查错。案例提供历史事实，操作步骤应查适用指南。内部引用注明标题及 ID 或相对路径，对外交付移除内部标识和未授权信息，只陈述可证实的结果。

若 `saved=true` 而 `indexed=false`，请记录已保存的路径和索引告警。回执不明时只用原号与原参核对，省略模式与显式 auto 的请求哈希不同。仅正文校验的 `retry_with_new_request_id` 明确为 false 时，可在事实充分的前提下原号修正一次。明确为 true 时，保留旧登记并在修正后换号。标志缺失或结果仍有疑问时停止，按[恢复指引](UPGRADE.md)处理。

## 开发与测试

两个历史升级测试使用 Git 中的 v1.3.0 和 v1.3.1 原始提交。请在包含两份历史对象的源码仓中运行。

```sh
python3 -I -B tests/run_isolated.py
```

测试会在临时隔离目录中创建独立的 `HOME`、状态目录、Vault、`bin`、Skill 与三端配置夹具，不触碰真实用户环境，并强制校验**零失败、零错误、零跳过**。

- **模块边界约束**：`test_boundaries.py` 通过 AST 强制验证扁平单包、依赖图无环、`pref_store` 与 `kb_*` 严格隔离、`kb_store` 不反向依赖 `kb_draft`、核心模块不反向依赖运维/接入层、`ops` 不依赖 `ops_*`、零跨模块私有符号访问。
- **AT-18 性能基线**（macOS APFS，500 篇 1–5 KiB 笔记）：首次检索 `<= 3s`、单篇修改后增量检索 `<= 300ms`、全量重建 `<= 3s`。

---

## 版本记录

- `v1.4.0`：新增案例库、逐篇调用模式、五视图看板及旧库收录确认
- `v1.3.1`：补充升级与回滚脚本及使用指南
- `v1.3.0`：支持从 `playbook` 笔记发现受控的本机工具入口
- `1.2.0`：记录本机笔记读取并提供 `memkb stats` 报告
- `v1.1.0`：模板 `##` 章节动态守门、`50-kits/` 复用模板套件支持、代码仓模块化边界重构（`ops` 拆分、`kb_resources` 抽离、零跨模块私有访问）
- `v1.0.0-rc.1`：双引擎核心、三端 MCP 接入、备份恢复、偏好彻底清理与全量验收基线

## 许可证

memKB 采用 [MIT 许可证](LICENSE)。
