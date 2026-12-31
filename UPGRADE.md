# memKB 升级指引（UPGRADE）

本文档适用于已安装 memKB 的用户。若命令软链指向源码目录，可从新标签检出源码并参考[手动升级步骤](#三手动升级步骤)切换。若已有可信的 `memkb-v1.3.1.tar.gz` 和同名 `.sha256` 校验文件，可使用升级脚本。首次安装请参阅 [README](README.md#快速安装)。

保留旧版本目录，以便回滚时切回原命令入口。升级脚本默认保留已有的 `SKILL.md`。使用 `--sync-skill` 时，脚本会备份并替换与新版不同的 `SKILL.md`，请先确认是否需要保留自定义规则。宿主配置继续由用户手动管理。

---

## 一、版本兼容矩阵（V1.0 ~ V1.3）

| 项目 | V1.0 | V1.1 | V1.2 | V1.3 | 升级是否需要迁移 |
| --- | --- | --- | --- | --- | --- |
| 软件版本（`memkb.__version__`） | `1.0.0`（标签 `v1.0.0-rc.1`） | `1.1.0` | `1.2.0` | `1.3.0` / `1.3.1` | 仅切换程序目录与软链 |
| Vault 模板版本 | `1.0.0` | `1.1.0` | `1.1.0` | `1.1.0` | 仅 V1.0 需按需 `--upgrade-templates` |
| `config.json` Schema | `1`（6 键） | `1`（6 键） | `1`（6 键） | `1`（6 键，可选 `tools_root`） | 无需迁移，缺省不写空键 |
| 衍生索引 `kb-index.sqlite` | `v1` | `v1` | `v1` | `v1` | 无需重建 |
| 草稿库 `draft_state.sqlite` | 有 | 有 | 有 | 有 | 无需迁移 |
| 偏好库 `preferences.sqlite` | 有 | 有 | 有 | 有 | 无需迁移 |
| 统计库 `usage_stats.sqlite` | 无 | 无 | `v1` | `v1` | 首次符合资格的 `kb_read` 后自动创建 |
| MCP 工具数量 | 10 | 10 | 10 | 10 | `kb_write_draft` 增量增加可选 `tool_entrypoint` |

---

## 二、使用压缩包升级

从 [v1.3.1 的 GitHub Release](https://github.com/LaudasMe/memKB/releases/tag/v1.3.1) 下载 `memkb-v1.3.1.tar.gz` 和 `memkb-v1.3.1.tar.gz.sha256`，把它们放在同一目录。`scripts/upgrade.sh` 在校验文件存在时校验 SHA-256，校验文件缺失时会提示并继续。确认校验文件齐全后再运行。脚本把新版解压到临时目录，验证能导入 memKB 后切换软链，并运行 `memkb doctor`。

```sh
# 1. 预览升级步骤（不写入任何文件）
./scripts/upgrade.sh dist/memkb-v1.3.1.tar.gz --dry-run

# 2. 执行升级，保留现有 SKILL.md
./scripts/upgrade.sh dist/memkb-v1.3.1.tar.gz

# 可选：备份并替换 SKILL.md，同时绑定已准备好的外置工具目录
./scripts/upgrade.sh dist/memkb-v1.3.1.tar.gz --sync-skill --tools-root /absolute/path/to/memkb-tools

# 回滚到已保留的旧版本，按需用 --restore-skill 指定本次升级输出的备份文件
./scripts/upgrade.sh --rollback v1.1.0
```

> 升级完成后，请**重启 Codex / Antigravity / DeepSeek Harness 中正在运行的 `memkb mcp` 进程**，使新版本代码与新版 `SKILL.md` 生效。

---

## 三、手动升级步骤

先运行 `ls -l "$HOME/.local/bin/memkb"`，记录旧版 `bin/memkb` 的实际路径以供回滚。以下步骤将 `v1.3.1` 放到 `~/.local/share/memkb/versions/`。选择第 1 步中的一种方式准备新版本，之后继续备份 Skill 和切换入口。

### 1. 准备新版本

**从 Git 标签检出源码**

```sh
VER="v1.3.1"
VERSIONS="$HOME/.local/share/memkb/versions"
mkdir -p "$VERSIONS"
git clone --branch "$VER" https://github.com/LaudasMe/memKB.git "$VERSIONS/$VER"
```

**从压缩包安装**

先验证可信的压缩包与校验文件。校验必须输出 `memkb-v1.3.1.tar.gz: OK` 后才能继续。

```sh
cd /path/to/dist
shasum -a 256 -c memkb-v1.3.1.tar.gz.sha256
```

确认目标版本目录尚不存在，再解压并检查能否导入 memKB。

```sh
VER="v1.3.1"
VERSIONS="$HOME/.local/share/memkb/versions"

mkdir -p "$VERSIONS"
STAGING=$(mktemp -d "$VERSIONS/.${VER}.XXXXXX")
tar -xzf "memkb-${VER}.tar.gz" --strip-components=1 -C "$STAGING"
chmod +x "$STAGING/bin/memkb" "$STAGING/scripts/install.sh"

# 只读检查新版本可正常导入（Python 3.9+）
python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import memkb; print(memkb.__version__)' "$STAGING"

# 确认目标目录尚不存在后原子落位
mv "$STAGING" "$VERSIONS/$VER"
```

### 2. 备份并比对现有 Skill

```sh
SKILL="$HOME/.agents/skills/memory-kb/SKILL.md"
NEW_SKILL="$VERSIONS/$VER/assets/skill/memory-kb/SKILL.md"

# 1. 查看差异（若你有自定义规则，请手动合并而非直接覆盖）
diff -u "$SKILL" "$NEW_SKILL" || true

# 2. 备份旧版 Skill
mkdir -p "$HOME/.memkb/backups"
cp -p "$SKILL" "$HOME/.memkb/backups/SKILL.md.pre-${VER}.bak"
```

### 3. 切换命令入口与 Skill

```sh
# 切换命令软链
ln -s "$VERSIONS/$VER/bin/memkb" "$HOME/.local/bin/.memkb.${VER}.tmp"
mv -f "$HOME/.local/bin/.memkb.${VER}.tmp" "$HOME/.local/bin/memkb"

# 若确认无个人定制，同步新版 Skill（保持 0600 权限）
cp "$NEW_SKILL" "$HOME/.agents/skills/memory-kb/.SKILL.md.${VER}.tmp"
chmod 600 "$HOME/.agents/skills/memory-kb/.SKILL.md.${VER}.tmp"
mv -f "$HOME/.agents/skills/memory-kb/.SKILL.md.${VER}.tmp" "$SKILL"
```

### 4. 运行只读体检并重启宿主 MCP

```sh
memkb doctor
```

重点核对以下字段（`doctor` 为严格只读，不会写盘或建库）：

- `python.status` / `sqlite.trigram.status`：`ready`
- `command.status`：`ready`（确认 `ls -la ~/.local/bin/memkb` 指向 `v1.3.1`）
- `skill.status`：`ready`（若已手工合并定制内容则为 `modified`，属正常）
- `workspace.status`：`initialized`。确认 `workspace.vault_root` 与 `workspace.config.vault_id` 指向原工作区
- `vault_templates.status`：`ready`（5 类模板齐备）
- `kit_assets.status`：`ready`
- `playbook_tools.status`：`ready`（未配置 `tools_root` 且无工具引用时正常）
- `databases`：检查偏好库、草稿状态库和已建立的知识索引；`usage_stats` 在首批符合资格的 `kb_read` 前可为 `not_started`

最后，**重启 Codex / Antigravity / DeepSeek Harness 中正在运行的 `memkb mcp` 进程**（新开会话或重启宿主），使新版本代码与新版 `SKILL.md` 生效。

---

## 四、各跨版本增量操作（按需）

### 从 V1.0 升级（补充 Vault 模板骨架）

若当前 `config.json` 中 `template_version` 仍为 `1.0.0`，可在新版本目录中先预览再升级未改动的原始模板资产：

```sh
"$HOME/.local/share/memkb/versions/v1.3.1/scripts/install.sh" --dry-run --upgrade-templates
"$HOME/.local/share/memkb/versions/v1.3.1/scripts/install.sh" --upgrade-templates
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

将命令软链切回升级前记录的入口。若升级时同步过 Skill，请用升级输出中的备份文件恢复，然后重启宿主 MCP。

```sh
PREV_BIN="/absolute/path/to/previous/bin/memkb"  # 替换为升级前记录的路径
ln -sfn "$PREV_BIN" "$HOME/.local/bin/memkb"
# 如需恢复 Skill，替换为升级时生成的备份文件路径
# cp -p /absolute/path/to/SKILL.md.backup "$HOME/.agents/skills/memory-kb/SKILL.md"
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
