"""Read-only workspace, Vault, template, kit asset and host diagnostics."""

import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import db, kb_draft, kb_resources, kb_store, pref_store, usage_stats
from .kb_parser import (
    FORMAL_DIRECTORIES,
    KIT_ASSETS_DIR,
    KNOWLEDGE_DIRECTORIES,
    TEMPLATES_DIR,
    parse_frontmatter,
)
from .ops import (
    SKILL_SOURCE,
    VAULT_ASSETS,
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


def _extract_view_filters(view_text: str) -> str:
    match = re.search(r"(?m)^    filters:\s*\n(.*?)(?=^    (?:order|sort|groupBy|limit|columnSize|summaries|name):|\Z)", view_text, re.S)
    return match[1] if match else ""


def _check_base_views(text: str) -> Optional[str]:
    blocks = re.split(r"(?m)^\s+- type: table\s*$", text)[1:]
    views = {}
    for block in blocks:
        match = re.search(r"(?m)^\s+name:\s*(.+?)\s*$", block)
        if match:
            views[match[1].strip("'\"")] = _extract_view_filters(block)
    expected_names = ("待审草稿", "缺元数据待整理", "已废弃归档", "复用模板")
    if len(blocks) != 4 or set(views) != set(expected_names):
        return "expected four views: 待审草稿, 缺元数据待整理, 已废弃归档, 复用模板"
    formal_dirs = tuple(FORMAL_DIRECTORIES.keys())

    def has_all_formal(filters_text: str) -> bool:
        return all(
            re.search(rf"""file\.inFolder\(\s*["']{re.escape(directory)}["']\s*\)""", filters_text)
            for directory in formal_dirs
        )

    if (
        not has_all_formal(views["待审草稿"])
        or not re.search(r"""file\.inFolder\(\s*["']00-inbox["']\s*\)""", views["待审草稿"])
        or not re.search(r"""note\.status\s*==\s*["']draft["']""", views["待审草稿"])
    ):
        return "legacy 待审草稿 filters"
    missing_filters = views["缺元数据待整理"]
    formal_group = re.split(r"""note\.status\s*!=\s*["']deprecated["']""", missing_filters, maxsplit=1)[0]
    after_status = missing_filters[len(formal_group):] if formal_group != missing_filters else ""
    kit_missing_group = re.search(
        r"""(?s)-\s*and:\s*.*?file\.inFolder\(\s*["']50-kits["']\s*\).*?if\(\s*note\.template_files\.isType\("boolean"\)\s*,\s*"boolean"\s*,\s*note\.template_files\s*\)\.isEmpty\(\)""",
        after_status,
    )
    if (
        not has_all_formal(formal_group)
        or "00-inbox" in missing_filters
        or not re.search(r"""note\.status\s*!=\s*["']deprecated["']""", missing_filters)
        or kit_missing_group is None
    ):
        return "legacy 缺元数据待整理 filters"
    if (
        not has_all_formal(views["已废弃归档"])
        or "00-inbox" in views["已废弃归档"]
        or not re.search(r"""note\.status\s*==\s*["']deprecated["']""", views["已废弃归档"])
    ):
        return "legacy 已废弃归档 filters"
    if (
        not re.search(r"""file\.inFolder\(\s*["']50-kits["']\s*\)""", views["复用模板"])
        or "00-inbox" in views["复用模板"]
        or not re.search(r"""note\.status\s*!=\s*["']deprecated["']""", views["复用模板"])
    ):
        return "legacy 复用模板 filters"
    return None


def _check_vault(paths: RuntimePaths) -> dict:
    diagnostics = kb_store.diagnose_vault(paths)
    missing = []
    old = {}
    for name in VAULT_ASSETS:
        try:
            if not vault_file_exists(paths.vault_root, name):
                missing.append(name)
                continue
            text = resolve_child_path(paths.vault_root, name).read_text(encoding="utf-8")
        except (MemKBError, OSError, UnicodeError) as error:
            old[name] = str(error)
            continue
        if name == "INDEX.md":
            if re.search(r"\bkb\s+promote\b", text):
                old[name] = "legacy kb promote instructions"
        elif name.endswith(".base"):
            problem = _check_base_views(text)
            if problem is not None:
                old[name] = problem
        else:
            template = parse_frontmatter(text)
            if template.parse_error or template.fields.get("id") != "":
                old[name] = "expected a blank template ID and valid frontmatter"
    git = run_checked(lambda: {"status": "ready" if has_valid_git_repository(paths.vault_root) else "missing"})
    status = "attention" if missing or old or diagnostics["missing_directories"] or git["status"] != "ready" else "ready"
    return {
        **diagnostics,
        "status": status,
        "missing_assets": missing,
        "old_skeleton": old,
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


def _record_walk_error(state: _KitScanState, error: OSError, *, fallback: str) -> None:
    state.orphan_scan_incomplete = True
    failed = getattr(error, "filename", None) or ""
    try:
        rel_failed = Path(failed).relative_to(state.paths.vault_root).as_posix() if failed else fallback
    except ValueError:
        rel_failed = fallback
    state.unreadable_notes.append({
        "rel_path": rel_failed,
        "code": "VAULT_UNAVAILABLE",
        "message": str(error),
    })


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


def _iter_diagnostic_notes(state: _KitScanState):
    vault_root = state.paths.vault_root
    for top_dir in KNOWLEDGE_DIRECTORIES:
        top_path = vault_root / top_dir
        if not os.path.lexists(top_path):
            continue
        if top_path.is_symlink():
            state.orphan_scan_incomplete = True
            state.unreadable_notes.append({
                "rel_path": top_dir,
                "code": "PATH_BOUNDARY_VIOLATION",
                "message": "Knowledge directory is a symbolic link",
            })
            continue
        if not top_path.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(
            top_path, followlinks=False, onerror=lambda err, fb=top_dir: _record_walk_error(state, err, fallback=fb),
        ):
            dirnames.sort()
            filenames.sort()
            for dirname in list(dirnames):
                child_dir = Path(dirpath) / dirname
                if child_dir.is_symlink():
                    state.orphan_scan_incomplete = True
                    state.unreadable_notes.append({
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
                    entry = kb_store.read_note(state.paths, rel_path)
                except (MemKBError, OSError, UnicodeError) as error:
                    state.orphan_scan_incomplete = True
                    state.unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": getattr(error, "code", "VAULT_UNAVAILABLE"),
                        "message": str(error),
                    })
                    continue
                note = entry.note
                if not entry.is_utf8 or note.parse_error:
                    state.orphan_scan_incomplete = True
                    state.unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": "YAML_PARSE_ERROR" if note.parse_error else "VAULT_UNAVAILABLE",
                        "message": note.parse_error or "Note is not valid UTF-8",
                    })
                    continue
                yield note


def _record_kit_issues(state: _KitScanState, note) -> None:
    is_kit = note.doc_type == "kit" or note.raw_type == "kit" or note.rel_path.startswith("50-kits/")
    if not is_kit:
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


def _collect_kit_references(state: _KitScanState) -> None:
    for note in _iter_diagnostic_notes(state):
        _record_kit_issues(state, note)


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
                onerror=lambda err: _record_walk_error(state, err, fallback=KIT_ASSETS_DIR),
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


def _check_kit_assets(paths: RuntimePaths) -> dict:
    assets_real, kits_real, assets_ok = kb_resources.resolve_assets_root(paths.vault_root)
    state = _KitScanState(
        paths=paths, assets_real=assets_real, kits_real=kits_real, assets_ok=assets_ok,
    )
    _collect_kit_references(state)
    historical_only_assets, orphan_assets = _scan_orphan_assets(state)
    return _build_kit_report(state, historical_only_assets, orphan_assets)


def _check_entry(entry: Path) -> dict:
    if correct_link(entry) and os.access(entry, os.X_OK):
        status = "ready"
    elif entry.is_symlink() and not entry.exists():
        status = "broken"
    else:
        status = "invalid" if entry.exists() or entry.is_symlink() else "missing"
    return {"path": str(entry), "status": status}


def _check_skill(skill: Path) -> dict:
    contents = regular_contents(skill)
    if contents is None:
        status = "missing"
    elif contents == SKILL_SOURCE.read_bytes():
        status = "ready"
    else:
        status = "modified"
    return {"path": str(skill), "status": status}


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
        report["vault"] = run_checked(_check_vault, paths)
        report["vault_templates"] = run_checked(_check_vault_templates, paths)
        report["kit_assets"] = run_checked(_check_kit_assets, paths)
        report["databases"] = run_checked(_check_workspace_databases, paths)
    else:
        report["workspace"] = paths
    parsers = {"codex": codex_server, "agy": agy_server, "dsh": dsh_server}
    report["hosts"] = {
        name: check_host(path, parsers[name], expected, defaults)
        for name, path in host_paths(dsh_config=dsh_config).items()
    }
    return report
