"""Read-only workspace, Vault, template, asset, tool and host diagnostics."""

import hashlib
import os
import re
import sqlite3
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

from . import __version__, db, kb_draft, kb_resources, kb_store, pref_store, usage_stats
from .kb_parser import (
    CASE_DIRECTORY,
    FORMAL_DIRECTORIES,
    INBOX,
    KIT_ASSETS_DIR,
    Note,
    TEMPLATES_DIR,
    VISIBLE_STATUSES,
    knowledge_directories,
    parse_frontmatter,
)
from .ops import (
    SKILL_SOURCE,
    VAULT_ASSETS,
    VAULT_ASSETS_ROOT,
    check_trigram,
    correct_link,
    has_valid_git_repository,
    home_path,
    host_paths,
    install_targets,
    regular_contents,
    run_checked,
    same_location,
    vault_file_exists,
)
from .ops_hosts import (
    agy_server,
    check_host,
    codex_server,
    connection_settings,
    dsh_server,
    yaml_blocks,
    yaml_mapping,
    yaml_value,
)
from .runtime import MemKBError, RuntimePaths, resolve_child_path, resolve_runtime_paths

def _check_preferences(paths: RuntimePaths, state_lock) -> dict:
    result = pref_store.diagnose_database(paths, state_lock)
    preferences = pref_store.read_preferences(paths, state_lock)
    return {
        **result,
        "active_preference_count": len(preferences["preferences"]),
        "pending_candidate_count": preferences["pending_candidate_count"],
        "organizer_hint": preferences["organizer_hint"],
        "view_sync_status": preferences["view_sync_status"],
    }


def _base_fields(text: str):
    """Read the block-style Bases YAML, keeping each view's filters separate."""
    lines = [
        re.sub(r"""^(\s*(?:-\s+)?(?:[\w.-]+|'[^']+'|"[^"]+"))\s+:""", r"\1:", line)
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and line.strip() not in ("---", "...")
    ]
    # A block sequence may start at the indentation of its mapping key.
    # Shift its entire subtree, tracking original indents so nested lists
    # end at the next sibling key or at the end of their parent block.
    indents = []
    key_indent = None
    for index, line in enumerate(lines):
        content = line.lstrip(" ")
        indent = len(line) - len(content)
        item = content == "-" or content.startswith("- ")
        while indents and (indent < indents[-1] or (indent == indents[-1] and not item)):
            indents.pop()
        if item and indent == key_indent:
            indents.append(indent)
        lines[index] = "  " * len(indents) + line
        key = re.fullmatch(r"""(?:- +)?([\w.-]+|'[^']+'|"[^"]+"):\s*(?:#.*)?""", content)
        key_indent = indent + key.start(1) if key else None
    document = yaml_mapping(lines)
    raw, entries = document.get("views", ("", []))
    if raw and not raw.startswith("#") and raw != "[]":
        raise ValueError("views")
    views = {}
    for item, children in yaml_blocks(entries):
        match = re.fullmatch(r"-(?:\s+(.*))?", item)
        if not match:
            raise ValueError("view")
        if match[1]:
            offset = len(entries[0]) - len(entries[0].lstrip()) + match.start(1)
            children = [" " * offset + match[1], *children]
        fields = yaml_mapping(children)
        name = yaml_value(*fields.get("name", ("", [])))
        if isinstance(name, str):
            views.setdefault(name, []).append(fields.get("filters"))
    return document.get("filters"), views


def _base_expression(raw: str) -> str:
    """Normalize syntax only, preserving whitespace in folder names and status values."""
    value = yaml_value(raw, [])
    if not isinstance(value, str):
        raise ValueError("expression")
    # The bundled expressions contain only identifiers, punctuation and simple strings.
    tokens = re.findall(r"""'[^']*'|"[^"]*"|==|!=|[\w.]+|\S""", value)
    return " ".join('"' + word[1:-1] + '"' if word.startswith("'") else word for word in tokens)


def _base_filter(raw: str, children: list) -> str:
    """Preserve nested AND/OR grouping. Order within a group is immaterial."""
    if not children:
        return _base_expression(raw)
    if raw and not raw.startswith("#"):
        raise ValueError("unsupported filter")
    group = yaml_mapping(children)
    if len(group) != 1:
        raise ValueError("filter group")
    op, (value, items) = next(iter(group.items()))
    if op not in ("and", "or") or (value and not value.startswith("#")) or not items:
        raise ValueError("filter operator")
    terms = []
    for item, nested in yaml_blocks(items):
        if not item.startswith("- "):
            raise ValueError("filter item")
        token = item[2:].strip()
        if nested:
            terms.append(_base_filter("", [token, *nested]))
        else:
            terms.append(_base_expression(token))
    if len(terms) == 1:
        return terms[0]
    return f"{op}({', '.join(sorted(terms))})"


def _check_base_views(text: str) -> Optional[dict]:
    """Compare only required filters against the distributed board, never the whole file."""
    try:
        reference = (VAULT_ASSETS_ROOT / "治理看板.base").read_text(encoding="utf-8")
        expected_global, expected_views = _base_fields(reference)
        actual_global, actual_views = _base_fields(text)
    except (OSError, ValueError):
        return {"manual_review": "请人工核对看板的 YAML 结构和视图条件"}
    if not expected_global or not expected_views or any(len(v) != 1 or not v[0] for v in expected_views.values()):
        return {"manual_review": "随包看板的视图或筛选条件不完整，请核对安装文件。"}
    issues = []
    manual = []

    def check(name, actual, expected):
        if not actual:
            issues.append(f"{name} 缺少 filters")
            return
        try:
            target = _base_filter(*expected)
            found = _base_filter(*actual)
        except (ValueError, RecursionError):
            manual.append(f"{name} filters 无法识别，请人工核对")
            return
        if found != target:
            manual.append(f"{name} filters 与默认条件不同，请人工核对。默认条件为 {target}")

    check("全局 Markdown", actual_global, expected_global)
    for name, (expected,) in expected_views.items():
        matches = actual_views.get(name, [])
        if not matches:
            issues.append(f"缺少视图 {name}")
        elif len(matches) > 1:
            issues.append(f"视图重名 {name}")
        else:
            check(name, matches[0], expected)
    result = {}
    if issues:
        result["old_skeleton"] = "。".join(issues)
    if manual:
        result["manual_review"] = "。".join(manual)
    return result or None


def _check_vault(paths: RuntimePaths) -> dict:
    diagnostics = kb_store.diagnose_vault(paths)
    missing = []
    old = {}
    manual = {}
    advice = []
    for name in VAULT_ASSETS:
        try:
            if not vault_file_exists(paths.vault_root, name):
                missing.append(name)
                continue
            asset = resolve_child_path(paths.vault_root, name)
            if asset != paths.vault_root / name:
                raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a direct Vault resource: {name}")
            text = asset.read_text(encoding="utf-8")
        except (MemKBError, OSError, UnicodeError) as error:
            old[name] = str(error)
            continue
        if name == "INDEX.md":
            if re.search(r"\bkb\s+promote\b", text):
                old[name] = "legacy kb promote instructions"
            elif CASE_DIRECTORY not in text or "invocation_mode" not in text:
                manual[name] = "请核对案例目录及 invocation_mode 调用模式说明。"
        elif name.endswith(".base"):
            problems = _check_base_views(text) or {}
            if "old_skeleton" in problems:
                old[name] = problems["old_skeleton"]
            if "manual_review" in problems:
                manual[name] = problems["manual_review"]
        else:
            template = parse_frontmatter(text)
            if template.parse_error or template.fields.get("id") != "":
                old[name] = "expected a blank template ID and valid frontmatter"
    git = run_checked(lambda: {"status": "ready" if has_valid_git_repository(paths.vault_root) else "missing"})
    if diagnostics["missing_directories"]:
        advice.append("请先恢复缺失目录中的原有资料，再核对待恢复草稿。")
    if missing or old or manual or CASE_DIRECTORY not in knowledge_directories(paths.config):
        advice.append("请预览 memkb install --dry-run --upgrade-templates，核对待升级或需手工合并的资源。")
    if diagnostics["anomaly_counts"].get("INVALID_INVOCATION_MODE"):
        advice.append("请在 Obsidian 修正 invocation_mode 或删除整个属性。仅清空值仍会报错。")
    status = "attention" if advice or git["status"] != "ready" else "ready"
    return {
        **diagnostics,
        "status": status,
        "missing_assets": missing,
        "old_skeleton": old,
        "manual_review": manual,
        "advice": advice,
        "git": git,
        "history": "Commit Vault history yourself or explicitly run memkb vault-snapshot.",
    }


def _check_vault_templates(paths: RuntimePaths) -> dict:
    items = []
    has_error = False
    for doc_type in FORMAL_DIRECTORIES.values():
        rel_path = f"{TEMPLATES_DIR}/{doc_type}.md"
        try:
            rel_path, expected = kb_resources.load_template_sections(paths, doc_type)
            items.append({
                "doc_type": doc_type,
                "template_rel_path": rel_path,
                "status": "ready",
                "expected_sections": list(expected),
            })
        except MemKBError as error:
            has_error = True
            items.append({
                "doc_type": doc_type,
                "template_rel_path": rel_path,
                "status": "error",
                "code": error.code,
                "message": str(error),
                **error.details,
            })
    return {
        "status": "attention" if has_error else "ready",
        "templates": items,
        "advice": "请核对报错模板及其参考副本，修复后再写入对应类型。" if has_error else None,
    }


@dataclass
class _AssetReferences:
    paths: set = field(default_factory=set)
    inodes: set = field(default_factory=set)
    directory_inodes: set = field(default_factory=set)
    parent_inodes: set = field(default_factory=set)


@dataclass
class _KitScanState:
    paths: RuntimePaths
    assets_real: Path
    kits_real: Optional[Path]
    assets_ok: bool
    broken_formal_kits: list = field(default_factory=list)
    invalid_kit_metadata: list = field(default_factory=list)
    pending_draft_kits: list = field(default_factory=list)
    unreadable_notes: list = field(default_factory=list)
    orphan_scan_incomplete: bool = False
    normal: _AssetReferences = field(default_factory=_AssetReferences)
    historical: _AssetReferences = field(default_factory=_AssetReferences)


def _walk_error_issue(paths: RuntimePaths, error: OSError, *, fallback: str) -> dict:
    failed = getattr(error, "filename", None) or ""
    try:
        rel_failed = Path(failed).relative_to(paths.vault_root).as_posix() if failed else fallback
    except ValueError:
        rel_failed = fallback
    return {
        "rel_path": rel_failed,
        "code": "VAULT_UNAVAILABLE",
        "message": str(error),
    }


def _record_orphan_walk_error(state: _KitScanState, error: OSError) -> None:
    state.orphan_scan_incomplete = True
    state.unreadable_notes.append(_walk_error_issue(state.paths, error, fallback=KIT_ASSETS_DIR))


def _record_reference_inodes(state: _KitScanState, asset: dict, *, is_historical: bool) -> None:
    if asset.get("blocked") or not asset.get("exists"):
        return
    resolved = Path(asset["resolved_path"])
    try:
        info = os.stat(resolved)
    except OSError:
        return
    identity = (info.st_dev, info.st_ino)
    refs = state.historical if is_historical else state.normal
    refs.inodes.add(identity)
    if asset.get("is_dir"):
        refs.directory_inodes.add(identity)
    parent = resolved.parent
    while parent != parent.parent:
        try:
            pinfo = os.stat(parent)
        except OSError:
            break
        refs.parent_inodes.add((pinfo.st_dev, pinfo.st_ino))
        if state.kits_real is not None and same_location(parent, state.kits_real):
            break
        if same_location(parent, state.assets_real):
            break
        parent = parent.parent


def _walk_note_directories(paths: RuntimePaths, top_dir: str, unreadable_notes: list):
    def onerror(error: OSError) -> None:
        unreadable_notes.append(_walk_error_issue(paths, error, fallback=top_dir))

    try:
        yield from os.walk(paths.vault_root / top_dir, followlinks=False, onerror=onerror)
    except OSError as error:
        onerror(error)


def _iter_diagnostic_notes(paths: RuntimePaths, unreadable_notes: list) -> Iterator[Note]:
    vault_root = paths.vault_root
    if paths.config is None:
        return
    for top_dir in knowledge_directories(paths.config):
        top_path = vault_root / top_dir
        try:
            top_mode = top_path.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            unreadable_notes.append(_walk_error_issue(paths, error, fallback=top_dir))
            continue
        if stat.S_ISLNK(top_mode):
            unreadable_notes.append({
                "rel_path": top_dir,
                "code": "PATH_BOUNDARY_VIOLATION",
                "message": "Knowledge directory is a symbolic link",
            })
            continue
        if not stat.S_ISDIR(top_mode):
            continue

        for dirpath, dirnames, filenames in _walk_note_directories(paths, top_dir, unreadable_notes):
            dirnames.sort()
            filenames.sort()
            for dirname in list(dirnames):
                child_dir = Path(dirpath) / dirname
                try:
                    is_symlink = child_dir.is_symlink()
                except OSError as error:
                    unreadable_notes.append(_walk_error_issue(paths, error, fallback=top_dir))
                    dirnames.remove(dirname)
                    continue
                if is_symlink:
                    unreadable_notes.append({
                        "rel_path": child_dir.relative_to(vault_root).as_posix(),
                        "code": "PATH_BOUNDARY_VIOLATION",
                        "message": "Skipped symbolic link directory",
                    })
                    dirnames.remove(dirname)
            for filename in filenames:
                if not filename.lower().endswith(".md"):
                    continue
                rel_path = (Path(dirpath) / filename).relative_to(vault_root).as_posix()
                try:
                    entry = kb_store.read_note(paths, rel_path)
                except (MemKBError, OSError, UnicodeError) as error:
                    unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": getattr(error, "code", "VAULT_UNAVAILABLE"),
                        "message": str(error),
                    })
                    continue
                except Exception:
                    unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": "VAULT_UNAVAILABLE",
                        "message": "Note could not be read or parsed",
                    })
                    continue
                note = entry.note
                if not entry.is_utf8 or note.parse_error:
                    unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": "YAML_PARSE_ERROR" if note.parse_error else "VAULT_UNAVAILABLE",
                        "message": note.parse_error or "Note is not valid UTF-8",
                    })
                    continue
                yield note


def _is_kit_note(note: Note) -> bool:
    return note.doc_type == "kit" or note.raw_type == "kit" or note.rel_path.startswith("50-kits/")


def _has_tool_entrypoint(note: Note) -> bool:
    return note.tool_entrypoint is not None or note.tool_entrypoint_error is not None


def _record_kit_issues(state: _KitScanState, note: Note) -> None:
    if not _is_kit_note(note):
        return
    if "INVALID_TEMPLATE_FILES" in note.anomalies or "INVALID_KIT_METADATA" in note.anomalies:
        state.invalid_kit_metadata.append({
            "rel_path": note.rel_path,
            "effective_status": note.effective_status,
            "anomalies": list(note.anomalies),
            "invalid_fields": list(note.invalid_fields),
        })
        if "INVALID_TEMPLATE_FILES" in note.anomalies:
            state.orphan_scan_incomplete = True

    inspection = kb_resources.inspect_kit_assets(state.paths, note.template_files, list_entries=False)
    is_historical = note.effective_status == "deprecated"
    refs = state.historical if is_historical else state.normal
    for allowed in inspection["template_files"]:
        refs.paths.add(allowed.rstrip("/"))
    for asset in inspection["resolved_assets"]:
        _record_reference_inodes(state, asset, is_historical=is_historical)

    missing_assets = [
        asset["relative_path"]
        for asset in inspection["resolved_assets"]
        if not asset.get("blocked") and (not asset["exists"] or asset["empty_dir"] is True)
    ]
    if note.effective_status in ("verified", "unmarked_formal"):
        reasons = []
        if not note.template_files and "INVALID_TEMPLATE_FILES" not in note.anomalies:
            reasons.append("missing_template_files")
        if inspection["blocked_asset_count"] > 0:
            reasons.append("boundary_violation")
        if inspection["has_symlink_outside"]:
            reasons.append("symlink_outside_assets")
        if inspection["has_type_mismatch"]:
            reasons.append("type_mismatch")
        for asset in inspection["resolved_assets"]:
            if asset.get("blocked"):
                continue
            if not asset["exists"] and "asset_missing" not in reasons:
                reasons.append("asset_missing")
            elif asset["empty_dir"] is True and "empty_dir" not in reasons:
                reasons.append("empty_dir")
        if reasons:
            state.broken_formal_kits.append({
                "rel_path": note.rel_path,
                "effective_status": note.effective_status,
                "reasons": reasons,
                "blocked_asset_count": inspection["blocked_asset_count"],
                "missing_assets": missing_assets,
            })
    elif note.effective_status == "draft":
        if (
            not note.template_files
            or inspection["has_missing_or_empty"]
            or inspection["has_type_mismatch"]
            or inspection["blocked_asset_count"] > 0
        ):
            state.pending_draft_kits.append({
                "rel_path": note.rel_path,
                "effective_status": "draft",
                "severity": "info",
                "blocked_asset_count": inspection["blocked_asset_count"],
                "missing_assets": missing_assets,
            })


def _under_any(rel_item: str, refs: set) -> bool:
    return any(rel_item.startswith(f"{ref}/") for ref in refs)


def _is_parent_of_any(rel_item: str, refs: set) -> bool:
    return any(ref.startswith(f"{rel_item}/") for ref in refs)


def _lstat_identity(path: Path) -> Optional[tuple]:
    try:
        info = path.lstat()
        return (info.st_dev, info.st_ino)
    except OSError:
        return None


def _inspect_asset_directory(
    state: _KitScanState,
    dirpath_obj: Path,
    rel_dir_base: Path,
    dirname: str,
    dirnames: list,
    in_mixed_historical: bool,
    mixed_historical_dirs: set,
    all_refs: set,
    historical_only_assets: list,
    orphan_assets: list,
) -> None:
    full_dir = dirpath_obj / dirname
    rel_item = f"{KIT_ASSETS_DIR}/{(rel_dir_base / dirname).as_posix()}"
    item_id = _lstat_identity(full_dir)
    has_normal_child = (
        _is_parent_of_any(rel_item, state.normal.paths)
        or (item_id is not None and item_id in state.normal.parent_inodes)
    )
    is_hist_dir = (
        rel_item in state.historical.paths
        or (item_id is not None and item_id in state.historical.directory_inodes)
    )
    if full_dir.is_symlink():
        if (
            rel_item in state.normal.paths
            or _under_any(rel_item, state.normal.paths)
            or has_normal_child
        ):
            pass
        elif rel_item in state.historical.paths:
            historical_only_assets.append(rel_item)
        elif (
            _under_any(rel_item, state.historical.paths)
            or in_mixed_historical
            or _is_parent_of_any(rel_item, state.historical.paths)
            or (item_id is not None and item_id in state.historical.parent_inodes)
        ):
            pass
        else:
            orphan_assets.append(rel_item)
        dirnames.remove(dirname)
        return
    if (
        rel_item in state.normal.paths
        or _under_any(rel_item, state.normal.paths)
        or (item_id is not None and item_id in state.normal.directory_inodes)
    ):
        dirnames.remove(dirname)
        return
    if has_normal_child:
        if is_hist_dir or in_mixed_historical:
            mixed_historical_dirs.add(full_dir)
        return
    if is_hist_dir:
        historical_only_assets.append(rel_item)
        dirnames.remove(dirname)
        return
    if _under_any(rel_item, state.historical.paths) or in_mixed_historical:
        dirnames.remove(dirname)
        return
    if (
        _is_parent_of_any(rel_item, all_refs)
        or (item_id is not None and item_id in state.historical.parent_inodes)
    ):
        return
    try:
        non_ignored = [
            name for name in os.listdir(full_dir)
            if name not in kb_resources.IGNORED_ASSET_ENTRIES
        ]
    except OSError:
        state.orphan_scan_incomplete = True
        dirnames.remove(dirname)
        return
    if not non_ignored:
        orphan_assets.append(rel_item)
        dirnames.remove(dirname)


def _inspect_asset_file(
    state: _KitScanState,
    dirpath_obj: Path,
    rel_dir_base: Path,
    filename: str,
    in_mixed_historical: bool,
    historical_only_assets: list,
    orphan_assets: list,
) -> None:
    if filename in kb_resources.IGNORED_ASSET_ENTRIES:
        return
    full_file = dirpath_obj / filename
    rel_item = f"{KIT_ASSETS_DIR}/{(rel_dir_base / filename).as_posix()}"
    item_id = _lstat_identity(full_file)
    if (
        rel_item in state.normal.paths
        or _under_any(rel_item, state.normal.paths)
        or (item_id is not None and item_id in state.normal.inodes)
    ):
        return
    if (
        rel_item in state.historical.paths
        or (item_id is not None and item_id in state.historical.inodes)
    ):
        historical_only_assets.append(rel_item)
        return
    if _under_any(rel_item, state.historical.paths) or in_mixed_historical:
        return
    orphan_assets.append(rel_item)


def _scan_orphan_assets(state: _KitScanState) -> tuple:
    historical_only_assets = []
    orphan_assets = []
    all_refs = state.normal.paths | state.historical.paths
    kits_candidate = state.paths.vault_root / KIT_ASSETS_DIR
    mixed_historical_dirs = set()

    if not state.assets_ok:
        state.orphan_scan_incomplete = True
    elif os.path.lexists(kits_candidate):
        if state.kits_real is None or kits_candidate.is_symlink():
            state.orphan_scan_incomplete = True
        elif state.kits_real.is_dir():
            for dirpath, dirnames, filenames in os.walk(
                state.kits_real, followlinks=False,
                onerror=lambda err: _record_orphan_walk_error(state, err),
            ):
                dirnames.sort()
                filenames.sort()
                dirpath_obj = Path(dirpath)
                rel_dir_base = dirpath_obj.relative_to(state.kits_real)
                in_mixed_historical = dirpath_obj in mixed_historical_dirs
                for dirname in list(dirnames):
                    _inspect_asset_directory(
                        state, dirpath_obj, rel_dir_base, dirname, dirnames,
                        in_mixed_historical, mixed_historical_dirs, all_refs,
                        historical_only_assets, orphan_assets,
                    )
                for filename in filenames:
                    _inspect_asset_file(
                        state, dirpath_obj, rel_dir_base, filename,
                        in_mixed_historical, historical_only_assets, orphan_assets,
                    )
    return historical_only_assets, orphan_assets


def _build_kit_report(state: _KitScanState, historical_only_assets: list, orphan_assets: list) -> dict:
    historical_only_assets.sort()
    orphan_assets.sort()
    has_attention = bool(
        state.broken_formal_kits
        or state.invalid_kit_metadata
        or orphan_assets
        or state.unreadable_notes
        or state.orphan_scan_incomplete
    )
    result = {
        "status": "attention" if has_attention else "ready",
        "broken_formal_kits": state.broken_formal_kits,
        "invalid_kit_metadata": state.invalid_kit_metadata,
        "pending_draft_kits": state.pending_draft_kits,
        "historical_only_assets": historical_only_assets,
        "orphan_assets": orphan_assets,
        "orphan_scan_incomplete": state.orphan_scan_incomplete,
        "unreadable_notes": state.unreadable_notes,
    }
    if state.orphan_scan_incomplete:
        result["warning"] = (
            "Orphan asset scan is incomplete because one or more notes could not be parsed; "
            "verify manually before removing any asset."
        )
    return result


def _check_kit_assets(
    paths: RuntimePaths, notes: Optional[Iterable[Note]] = None, unreadable_notes: Iterable[dict] = (),
) -> dict:
    assets_real, kits_real, assets_ok = kb_resources.resolve_assets_root(paths.vault_root)
    state = _KitScanState(
        paths=paths, assets_real=assets_real, kits_real=kits_real, assets_ok=assets_ok,
        unreadable_notes=list(unreadable_notes),
    )
    if notes is None:
        notes = _iter_diagnostic_notes(paths, state.unreadable_notes)
    for note in notes:
        _record_kit_issues(state, note)
    if state.unreadable_notes:
        state.orphan_scan_incomplete = True
    historical_only_assets, orphan_assets = _scan_orphan_assets(state)
    return _build_kit_report(state, historical_only_assets, orphan_assets)


_TOOL_ENTRYPOINT_ISSUES = {
    "invalid": ("warn", "TOOL_ENTRYPOINT_INVALID"),
    "missing": ("error", "TOOL_ENTRYPOINT_NOT_FOUND"),
    "unavailable": ("error", "TOOL_ENTRYPOINT_UNAVAILABLE"),
    "unconfigured": ("warn", "TOOLS_ROOT_NOT_CONFIGURED"),
}


def _check_playbook_tools(paths: RuntimePaths, notes: Iterable[Note], scan_incomplete: bool) -> dict:
    issues = []
    unconfigured_formal = set()
    try:
        root_check = kb_resources.inspect_tools_root(paths)
    except Exception:
        root_check = {
            "status": "unavailable", "reason": "root_inaccessible",
            "warning": "TOOLS_ROOT_UNAVAILABLE", "resolved_root": None,
        }
    root_unavailable = root_check["status"] == "unavailable"
    if paths.tools_root_config_invalid:
        issues.append({"severity": "error", "code": "TOOLS_ROOT_CONFIG_INVALID"})

    for note in notes:
        if not _has_tool_entrypoint(note):
            continue
        try:
            result = kb_resources.inspect_tool_entrypoint(
                paths, note.tool_entrypoint, note.tool_entrypoint_error, root_check=root_check,
            )
            status = result["tool_status"]
            if status == "unavailable" and result["reason"] in ("root_boundary_violation", "root_inaccessible"):
                root_unavailable = True
                continue
            if status == "found":
                continue

            is_historical = note.effective_status == "deprecated"
            is_draft = note.effective_status == "draft" or note.rel_path.startswith(f"{INBOX}/")
            is_formal = note.rel_path.startswith("30-playbooks/") and note.effective_status in VISIBLE_STATUSES
            if status == "blocked":
                severity = "info" if is_historical else "error"
                code = "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION"
            elif is_historical or not (is_formal or is_draft):
                continue
            elif status == "unconfigured" and is_formal:
                unconfigured_formal.add(note.rel_path)
                continue
            else:
                severity, code = _TOOL_ENTRYPOINT_ISSUES[status]
                if is_draft:
                    severity = "info"
            issues.append({"severity": severity, "code": code, "rel_path": note.rel_path})
        except Exception:
            # Keep checking other notes without publishing exception details.
            scan_incomplete = True

    if root_unavailable:
        issues.insert(0, {"severity": "error", "code": "TOOLS_ROOT_UNAVAILABLE"})
    if unconfigured_formal:
        issues.append({
            "severity": "warn", "code": "TOOLS_ROOT_NOT_CONFIGURED", "rel_paths": sorted(unconfigured_formal),
        })
    if scan_incomplete:
        issues.append({"severity": "warn", "code": "PLAYBOOK_TOOLS_SCAN_INCOMPLETE"})

    return {
        "status": "attention" if any(issue["severity"] != "info" for issue in issues) else "ready",
        "issues": issues,
        "scan_incomplete": scan_incomplete,
    }


def _check_note_resources(paths: RuntimePaths) -> tuple[dict, dict]:
    notes = []
    unreadable_notes = []
    scan_failure = run_checked(
        notes.extend,
        (
            note for note in _iter_diagnostic_notes(paths, unreadable_notes)
            if _is_kit_note(note) or _has_tool_entrypoint(note)
        ),
    )
    kit_assets = scan_failure or run_checked(_check_kit_assets, paths, notes, unreadable_notes)
    playbook_tools = _check_playbook_tools(paths, notes, bool(scan_failure or unreadable_notes))
    return kit_assets, playbook_tools


def _check_entry(entry: Path) -> dict:
    if correct_link(entry) and os.access(entry, os.X_OK):
        status = "ready"
    elif entry.is_symlink() and not entry.exists():
        status = "broken"
    else:
        status = "invalid" if entry.exists() or entry.is_symlink() else "missing"
    return {"path": str(entry), "status": status, "running_version": __version__}


# SHA-256 of published assets/skill/memory-kb/SKILL.md, including the trailing newline.
_LEGACY_SKILLS = {
    "ac63fbfc78f5994ea0ba3e207f7faa793a791ef2d072875c85aa336bc1994013",  # v1.0.0-rc.1
    "616750e2f78ddf55c0cb7188d165c90083290206ab780ff93efe4c59a61e174f",  # v1.1–1.2
    "840db8f37436563ece66b3647f8999c0f846ac4b1a3c61805cc0040e8bc09b0d",  # v1.3.0–1.3.1
}


def _check_skill(skill: Path) -> dict:
    contents = regular_contents(skill)
    if contents is None:
        status, match = "missing", "missing"
        message = "请安装随包提供的 memory-kb Skill。"
    elif contents == SKILL_SOURCE.read_bytes():
        status, match = "ready", "current"
        message = "磁盘文件与随包原件一致。"
    elif hashlib.sha256(contents).hexdigest() in _LEGACY_SKILLS:
        status, match = "modified", "known_legacy"
        message = "请同步新版 Skill。旧版可能忽略调用模式或无法主动找到显式条目。"
    else:
        status, match = "modified", "custom_or_unknown"
        message = "请保留自定义文件，对照新版手工合并案例检索、逐篇调用模式和草稿重试规则。"
    return {
        "path": str(skill), "status": status, "match": match,
        "source": str(SKILL_SOURCE), "message": message,
        "host_check": "磁盘检查无法确认会话已加载。重启相关 MCP 进程，在各宿主新会话中核实程序版本和 Skill 来源。",
    }


def _check_usage_stats(paths):
    stats = usage_stats.check_health(paths, as_of_utc=datetime.now(timezone.utc))
    result = {"status": stats.status}
    if stats.status == "not_started":
        result["message"] = "Usage statistics start after the first eligible kb_read is successfully recorded."
    elif stats.message:
        result["message"] = stats.message
    return result


def _check_workspace_databases(paths):
    with db.state_access(paths.state_root, shared=True) as descriptor:
        return {
            "preferences": run_checked(_check_preferences, paths, descriptor),
            "draft_state": run_checked(kb_draft.diagnose_database, paths, descriptor),
            "kb_index": kb_store.diagnose_index(paths, state_lock=descriptor),
            "usage_stats": _check_usage_stats(paths),
        }


def doctor(*, dsh_config=None) -> dict:
    """Report local and host state without creating files or refreshing derived data."""
    entry, skill = install_targets(home_path())
    report = {
        "python": {"version": sys.version.split()[0], "status": "ready" if sys.version_info >= (3, 9) else "error"},
        "sqlite": {"version": sqlite3.sqlite_version, "trigram": run_checked(check_trigram)},
        "command": run_checked(_check_entry, entry),
        "skill": run_checked(_check_skill, skill),
    }
    paths = run_checked(resolve_runtime_paths)
    expected = None
    defaults = {}
    if isinstance(paths, RuntimePaths):
        expected = connection_settings(paths)
        default_root = home_path() / ".memkb"
        if same_location(paths.state_root, default_root):
            default_vault = Path(paths.config.vault_path) if paths.config else home_path() / "Documents/AgentKB"
            defaults = {"MEMKB_ROOT": str(default_root), "MEMKB_VAULT": str(default_vault)}
        report["workspace"] = {
            "status": "initialized" if paths.config else "missing",
            "state_root": str(paths.state_root),
            "state_source": "MEMKB_ROOT" if os.environ.get("MEMKB_ROOT") else "default",
            "vault_root": str(paths.vault_root),
            "vault_source": "MEMKB_VAULT" if os.environ.get("MEMKB_VAULT") else (
                "config.json" if paths.config else "default"
            ),
            "config": {
                "schema_version": paths.config.schema_version, "vault_id": paths.config.vault_id,
                "template_version": paths.config.template_version,
            } if paths.config else None,
        }
        if paths.config is None:
            for group in ("vault", "vault_templates", "kit_assets", "playbook_tools"):
                report[group] = {"status": "missing", "message": "请先初始化工作区。"}
        else:
            report["vault"] = run_checked(_check_vault, paths)
            report["vault_templates"] = run_checked(_check_vault_templates, paths)
            report["kit_assets"], report["playbook_tools"] = _check_note_resources(paths)
        report["databases"] = run_checked(_check_workspace_databases, paths)
        if run_checked(resolve_runtime_paths) != paths:
            expected, defaults = None, {}
            for group in ("workspace", "vault", "vault_templates", "kit_assets", "playbook_tools", "databases"):
                report[group] = {"status": "error", "code": "CONFIG_CONFLICT", "message": "工作区已变化，请重新诊断。"}
    else:
        report["workspace"] = paths
        report["playbook_tools"] = {
            "status": "attention",
            "issues": [{"severity": "warn", "code": "PLAYBOOK_TOOLS_SCAN_INCOMPLETE"}],
            "scan_incomplete": True,
        }
    parsers = {"codex": codex_server, "agy": agy_server, "dsh": dsh_server}
    report["hosts"] = {
        name: check_host(path, parsers[name], expected, defaults)
        for name, path in host_paths(dsh_config=dsh_config).items()
    }
    return report
