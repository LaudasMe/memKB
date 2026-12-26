# memKB 升级指引（UPGRADE）

本文档说明如何使用发布压缩包（如 `memkb-v1.3.1.tar.gz`）升级本机已安装的 memKB 日常环境，涵盖版本兼容矩阵、原子切换、按需配置、验证与回滚步骤。

> **核心原则**：保留旧版本目录以便秒级回滚；绝不覆盖用户手动修改过的 `SKILL.md`、Vault 笔记、模板或 `治理看板.base`；升级过程不自动修改 Codex / Antigravity / DeepSeek Harness 宿主配置文件。

---

## 一、版本兼容矩阵（V1.0 ~ V1.3）

| 项目 | V1.0 | V1.1 | V1.2 | V1.3 | 升级是否需要迁移 |
| --- | --- | --- | --- | --- | --- |
| 软件版本（`memkb.__version__`） | `1.0.0-rc.1` | `1.1.0` | `1.2.0` | `1.3.0` | 仅切换程序目录与软链 |
| Vault 模板版本 | `1.0.0` | `1.1.0` | `1.1.0` | `1.1.0` | 仅 V1.0 需按需 `--upgrade-templates` |
| `config.json` Schema | `1`（6 键） | `1`（6 键） | `1`（6 键） | `1`（6 键，可选 `tools_root`） | 无需迁移，缺省不写空键 |
| 衍生索引 `kb-index.sqlite` | `v1` | `v1` | `v1` | `v1` | 无需重建 |
| 草稿库 `draft_state.sqlite` | 有 | 有 | 有 | 有 | 无需迁移 |
| 偏好库 `preferences.sqlite` | 有 | 有 | 有 | 有 | 无需迁移 |
| 统计库 `usage_stats.sqlite` | 无 | 无 | `v1` | `v1` | 首次符合资格的 `kb_read` 后自动创建 |
| MCP 工具数量 | 10 | 10 | 10 | 10 | `kb_write_draft` 增量增加可选 `tool_entrypoint` |

---

## 二、一键脚本升级（推荐）

使用内置的 `scripts/upgrade.sh` 自动完成 SHA-256 校验、staging 解压、版本导入验证、软链原子切换、Skill 安全备份同步及 `memkb doctor` 只读核验（保留旧版本目录以便秒级回滚）：

```sh
# 1. 预览升级步骤（不写入任何文件）
./scripts/upgrade.sh dist/memkb-v1.3.1.tar.gz --dry-run

# 2. 执行升级（默认不覆盖已定制的 SKILL.md；确认同步请加 --sync-skill）
./scripts/upgrade.sh dist/memkb-v1.3.1.tar.gz --sync-skill

# 可选：同时绑定外置工具根目录（不会自动创建目录）
./scripts/upgrade.sh dist/memkb-v1.3.1.tar.gz --sync-skill --tools-root /绝对路径/to/memkb-tools

# 一键回滚到旧版本（可选附带 --restore-skill 恢复备份的 SKILL.md）
./scripts/upgrade.sh --rollback v1.1.0 --restore-skill ~/.memkb/backups/SKILL.md.pre-v1.3.1-*.bak
```

> 升级完成后，请**重启 Codex / Antigravity / DeepSeek Harness 中正在运行的 `memkb mcp` 进程**，使新版本代码与新版 `SKILL.md` 生效。

---

## 三、手动升级步骤（无脚本时的等效操作）

以下步骤假设本机采用标准多版本目录 `~/.local/share/memkb/versions/<tag>`，且 `~/.local/bin/memkb` 指向当前生效版本（可通过 `ls -la ~/.local/bin/memkb` 确认）。

### 1. 校验压缩包

```sh
cd /path/to/dist
shasum -a 256 -c memkb-v1.3.1.tar.gz.sha256
```

必须输出 `memkb-v1.3.1.tar.gz: OK` 后再继续。

### 2. 解压到新版本目录（保留旧版本）

```sh
VER="v1.3.1"
VERSIONS="$HOME/.local/share/memkb/versions"

mkdir -p "$VERSIONS"
rm -rf "$VERSIONS/.${VER}.staging"
mkdir -p "$VERSIONS/.${VER}.staging"
tar -xzf "memkb-${VER}.tar.gz" --strip-components=1 -C "$VERSIONS/.${VER}.staging"
chmod +x "$VERSIONS/.${VER}.staging/bin/memkb" "$VERSIONS/.${VER}.staging/scripts/install.sh"

# 只读检查新版本可正常导入（Python 3.9+）
python3 -I -B -c "import sys; sys.path.insert(0, '$VERSIONS/.${VER}.staging'); import memkb; print(memkb.__version__)"

# 确认目标目录尚不存在后原子落位
mv "$VERSIONS/.${VER}.staging" "$VERSIONS/$VER"
```

### 3. 备份并比对现有 Skill

```sh
SKILL="$HOME/.agents/skills/memory-kb/SKILL.md"
NEW_SKILL="$VERSIONS/$VER/assets/skill/memory-kb/SKILL.md"

# 1. 查看差异（若你有自定义规则，请手动合并而非直接覆盖）
diff -u "$SKILL" "$NEW_SKILL" || true

# 2. 备份旧版 Skill
mkdir -p "$HOME/.memkb/backups"
cp -p "$SKILL" "$HOME/.memkb/backups/SKILL.md.pre-${VER}.bak"
```

### 4. 原子切换命令入口与 Skill

```sh
# 切换命令软链
ln -s "$VERSIONS/$VER/bin/memkb" "$HOME/.local/bin/.memkb.${VER}.tmp"
mv -f "$HOME/.local/bin/.memkb.${VER}.tmp" "$HOME/.local/bin/memkb"

# 若确认无个人定制，同步新版 Skill（保持 0600 权限）
cp "$NEW_SKILL" "$HOME/.agents/skills/memory-kb/.SKILL.md.${VER}.tmp"
chmod 600 "$HOME/.agents/skills/memory-kb/.SKILL.md.${VER}.tmp"
mv -f "$HOME/.agents/skills/memory-kb/.SKILL.md.${VER}.tmp" "$SKILL"
```

> **提示**：如果你本机之前是直接从源码仓软链（例如 `~/.local/bin/memkb -> /path/to/memKB-code/bin/memkb`），也可以直接 `git pull` 更新源码仓，再按第 3–4 步同步 `SKILL.md`。

### 5. 运行只读体检并重启宿主 MCP

```sh
memkb doctor
```

重点核对以下字段（`doctor` 为严格只读，不会写盘或建库）：

- `python.status` / `sqlite.trigram.status`：`ready`
- `command.status`：`ready`（确认 `ls -la ~/.local/bin/memkb` 指向 `v1.3.1`）
- `skill.status`：`ready`（若已手工合并定制内容则为 `modified`，属正常）
- `workspace.status`：`initialized`（`vault_id`、`vault_path` 保持不变）
- `vault_templates.status`：`ready`（5 类模板齐备）
- `kit_assets.status`：`ready`
- `playbook_tools.status`：`ready`（未配置 `tools_root` 且无工具引用时正常）
- `databases`：`preferences`、`draft_state`、`kb_index` 均为 `ready`；`usage_stats` 在首次符合资格的 `kb_read` 前为 `not_started`

最后，**重启 Codex / Antigravity / DeepSeek Harness 中正在运行的 `memkb mcp` 进程**（新开会话或重启宿主），使新版本代码与新版 `SKILL.md` 生效。

---

## 四、各跨版本增量操作（按需）

### 从 V1.0 升级（补充 Vault 模板骨架）

若当前 `config.json` 中 `template_version` 仍为 `1.0.0`，可在新版本目录中先预览再升级未改动的原始模板资产：

```sh
"$HOME/.local/share/memkb/versions/v1.3.0/scripts/install.sh" --dry-run --upgrade-templates
"$HOME/.local/share/memkb/versions/v1.3.0/scripts/install.sh" --upgrade-templates
```

仅字节未改动的 V1.0 原始发布资产会被备份后替换；你手动改过的文件会被保留并生成参考副本。

### 从 V1.1 升级到 V1.2 / V1.3（阅读统计）

- 无需手工建库或迁移。升级后第一次通过 `kb_read` 成功读取符合资格的正式笔记时，系统会自动创建 `~/.memkb/usage_stats.sqlite`。
- 可随时用 `memkb stats`（或 `memkb stats --json`）只读查看活跃排行与观察状态。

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

## 五、回滚步骤

所有持久化数据库 schema 与 Vault 笔记格式在 V1.1 ~ V1.3 之间保持完全兼容，回滚仅需切回命令软链与备份的 Skill，然后重启宿主 MCP：

```sh
PREV="v1.1.0"   # 替换为升级前保留的版本目录名
ln -sfn "$HOME/.local/share/memkb/versions/$PREV/bin/memkb" "$HOME/.local/bin/memkb"
cp -p "$HOME/.memkb/backups/SKILL.md.pre-v1.3.0.bak" "$HOME/.agents/skills/memory-kb/SKILL.md"
memkb doctor
```

> 若此前通过 `memkb init --tools-root` 写入了 `tools_root`，且需要回滚到不支持该字段的旧版本，旧版本仅忽略多余键；如旧版本严格校验字段，可先备份再手动移除 `config.json` 中的 `"tools_root"` 键。

---

## 六、常见问题速查

| `memkb doctor` 提示 | 原因与处理 |
| --- | --- |
| `hosts.codex.status: "unverified"`（`legacy_toml_unsupported`） | Python 3.9/3.10 回退 TOML 解析器不支持 `config.toml` 中某行新语法，不影响实际运行；可用 Python 3.11+ 运行复核 |
| `vault.old_skeleton["治理看板.base"]` 报 `attention` | 看板文件与默认 4 视图校验不符（常见于用户在 Obsidian 手改过），升级不会覆盖你的文件，按需人工比对即可 |
| `playbook_tools`: `TOOLS_ROOT_NOT_CONFIGURED`（`warn`） | 已有正式 `playbook` 声明了 `tool_entrypoint`，但尚未绑定 `tools_root`；运行 `memkb init --tools-root <dir>` |
| `playbook_tools`: `TOOLS_ROOT_CONFIG_INVALID`（`error`） | 持久 `config.json` 中 `tools_root` 值非法（即使当前进程被 `MEMKB_TOOLS_ROOT` 覆盖也会告警）；人工修正或检查 `config.json` |
| `playbook_tools`: `TOOL_ENTRYPOINT_NOT_FOUND`（`error`） | 正式 `playbook` 声明的文件在 `tools_root` 下缺失；补齐脚本后无需修改笔记，下次 `kb_read` 自动恢复为 `found` |
| `playbook_tools`: `TOOL_ENTRYPOINT_BOUNDARY_VIOLATION`（`error`） | 说明卡的 `tool_entrypoint` 越界或软链逃逸出 `tools_root`；修正笔记或软链目标（诊断输出已脱敏） |
