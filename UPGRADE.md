# memKB V1.4 安装、升级和回退

## 准备工作

首先暂停同一工作区的旧版 MCP、CLI 写入和索引同步。旧程序可能忽略调用模式，还可能移除共享索引中的案例。记录旧命令实际路径、Skill 来源、Vault 绝对路径和 `memkb doctor` 的工作区信息。使用 `memkb backup --out "/绝对路径/备份目录"` 备份偏好和草稿状态，另行备份 Vault、附件、配置、阅读统计与个人 Skill。需要回退时保留旧程序目录。

V1.0 的模板版本为 1.0.0，V1.1 至 V1.3.1 为 1.1.0。本次交付把绑定中的模板版本更新到 1.4.0，既有索引和统计版本均为 1。首次启用以成功发布的绑定为准。旧库普通 `init` 只修复原范围。

## 使用目标程序包

从可信交付物取得 `memkb-v1.4.0.tar.gz` 和同名 `.sha256`。在两份文件所在目录核对摘要，从通过校验的包提取脚本。旧版脚本缺少本次预检能力。

```sh
shasum -a 256 -c memkb-v1.4.0.tar.gz.sha256
tar -xzf memkb-v1.4.0.tar.gz memkb-v1.4.0/scripts/upgrade.sh
./memkb-v1.4.0/scripts/upgrade.sh memkb-v1.4.0.tar.gz --dry-run
```

预览中核对绝对路径、版本、文件处理、命令入口及 Skill。若无需确认，执行下列命令。

```sh
./memkb-v1.4.0/scripts/upgrade.sh memkb-v1.4.0.tar.gz
```

发布包安装到 `~/.local/share/memkb/versions/v1.4.0`。源码用户在命令链接所属的目标源码目录执行以下两步。首次安装也可使用 `./scripts/install.sh`。

```sh
./scripts/install.sh --dry-run --upgrade-templates
./scripts/install.sh --upgrade-templates
```

## 首次收录已有资料

如果预览显示 `confirm`，请核对 `60-cases/` 的直接子项数量和内容。确认将使整棵目录中的笔记进入收录范围，未填状态的有效笔记也可能进入默认检索。只收录部分资料时，请先自行整理再预览。明确同意后，选择对应入口，在同一次执行中传入实际 Vault 绝对路径。

```sh
./memkb-v1.4.0/scripts/upgrade.sh memkb-v1.4.0.tar.gz --adopt-existing-cases "/绝对路径/AgentKB"
# 使用源码时
./scripts/install.sh --upgrade-templates --adopt-existing-cases "/绝对路径/AgentKB"
```

首次确认只适用于本次指定的 Vault。文件占位、链接或目标不符时先排除路径冲突。已启用的目录可直接加入新案例。

## 资产和中断恢复

- 旧版官方系统文件按路径和全文摘要识别。备份位于状态目录的 `backups/template-assets/<旧摘要>-<文件名>`。自定义文件保留，旁边的 `<主名>.memkb-1.4.0-<新摘要前12位><扩展名>` 用于手工比较。合并看板时保留个人视图，补齐案例库和其他各视图的目录及状态条件。模板缺少有效 H2 时请先修复对应模板再写新稿。
- 现有 Skill 默认保留。根据 doctor 的 `skill.match`，缺失时安装，旧版原件可在升级时加 `--sync-skill`，自定义版本按报告给出的来源比较后手工合并。显式同步会将不同的原件备份到状态目录的 `backups/` 下。旧规则可能忽略模式或漏查显式条目。
- 如出现 `VAULT_UNAVAILABLE` 和缺失目录，先从原位置或备份恢复实际资料，保留请求登记及暂存文件。空目录无法证明原稿尚未发布。使用原号和完整原参核对，若 ID 重复，请先核实冲突路径。结果不明时停止写入。登记库损坏时先保全文件并核实备份。
- 发生中断时查看错误中的已完成项、失败路径、保留文件位置和实际绑定。旧绑定仍然只收录五类。绑定已为 1.4.0 时案例已启用，看板或命令仍可能需要修复。比较并保存编辑器写入的版本，再用同一目标脚本预览并重做剩余步骤。备份或参考文件重名且内容不同须人工核对。

## 核对生效范围

运行 `memkb doctor`，检查命令实际路径、工作区模板版本、目录、六份模板、看板、合并建议和 Skill。用 `memkb kb read --target <原ID>` 读取一篇旧正式笔记和一篇审核后的新案例，分别核对 `memkb stats --json` 与 `memkb stats --type case --json` 的增量。正常升级由查询自动同步索引。

重启 Codex、Antigravity 和 DeepSeek Harness 中的 MCP 进程。在每端新会话单独检查运行程序版本、Skill 来源、默认检索和指定知识的使用行为。磁盘上的文件只能证明部署状态。

## 回退

暂停相关进程。以下示例要求此前已保留 v1.3.1 程序目录。先预览，按需在两条命令中加入 `--restore-skill "/实际备份路径"`。覆盖前请另外保留近期编辑。

```sh
./memkb-v1.4.0/scripts/upgrade.sh --rollback v1.3.1 --dry-run
./memkb-v1.4.0/scripts/upgrade.sh --rollback v1.3.1
```

源码用户可以切回先前保留的程序路径。回退只切换程序和选定的 Skill，案例、绑定、统计历史均保留。旧程序仅支持原类型。恢复系统资产前逐项比较备份和当前内容，保留后来编辑的资料。重启对应进程后再做诊断。

### V1.3 可选操作：绑定外置工具根目录（`tools_root`）

V1.3 支持为 `type: playbook` 的说明卡配置受控单文件工具入口 `tool_entrypoint`。若暂时不用外置脚本，**可以不配置**（`config.json` 保持原 6 键）。

如需启用，指定一个独立于 `~/.memkb` 和 Vault 的**已规划绝对路径**：

```sh
memkb init --tools-root /绝对路径/to/memkb-tools
memkb doctor
```

注意事项：

- 该命令**不会**自动创建外部目录；
- 禁止指向 `/`、相对路径、或与 `MEMKB_ROOT` / `MEMKB_VAULT` 重叠（含工作区内软链指向外部）；
- 已有工作区尚未配置 `tools_root` 时会锁内原子补充（保留 `vault_id`、`created_at`、`updated_at` 与其他字段）；
- 重复传入相同路径幂等不改写文件；传入不同路径会被 `CONFIG_CONFLICT` 拒绝（防止误重定向）。

---

## 常见问题速查

| `memkb doctor` 提示 | 原因与处理 |
| --- | --- |
| `hosts.codex.status: "unverified"`（`legacy_toml_unsupported`） | Python 3.9/3.10 回退 TOML 解析器不支持 `config.toml` 中某行新语法，不影响实际运行；可用 Python 3.11+ 运行复核 |
| `vault.old_skeleton["治理看板.base"]` 报 `attention` | 看板文件与默认 5 视图校验不符（常见于用户在 Obsidian 手改过），升级不会覆盖你的文件，按需人工比对即可 |
| `playbook_tools`: `TOOLS_ROOT_NOT_CONFIGURED`（`warn`） | 已有正式 `playbook` 声明了 `tool_entrypoint`，但尚未绑定 `tools_root`；运行 `memkb init --tools-root <dir>` |
| `playbook_tools`: `TOOLS_ROOT_CONFIG_INVALID`（`error`） | 持久 `config.json` 中 `tools_root` 值非法（即使当前进程被 `MEMKB_TOOLS_ROOT` 覆盖也会告警）；人工修正或检查 `config.json` |
| `playbook_tools`: `TOOL_ENTRYPOINT_NOT_FOUND`（`error`） | 正式 `playbook` 声明的文件在 `tools_root` 下缺失；补齐脚本后无需修改笔记，下次 `kb_read` 自动恢复为 `found` |
| `playbook_tools`: `TOOL_ENTRYPOINT_BOUNDARY_VIOLATION`（`error`） | 说明卡的 `tool_entrypoint` 越界或软链逃逸出 `tools_root`；修正笔记或软链目标（诊断输出已脱敏） |
