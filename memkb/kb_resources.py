"""Read-only boundary checks for Vault resources and external tools."""

import errno
import os
import stat
import sys
from collections import deque
from contextlib import ExitStack
from pathlib import Path
from typing import Optional, Tuple

from .kb_parser import (
    ASSETS_ROOT,
    KIT_ASSETS_DIR,
    TEMPLATES_DIR,
    extract_template_h2_sections,
    file_extension,
    infer_file_format,
    parse_frontmatter,
    validate_kit_asset_rel_path,
    validate_tool_entrypoint_rel_path,
)
from .runtime import (
    MemKBError,
    RuntimePaths,
    contains_path,
    real_path,
    resolve_vault_path,
    same_path,
    validate_tools_root,
)

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _is_within_or_same(root: Path, candidate: Path) -> bool:
    return same_path(root, candidate) or contains_path(root, candidate)


def _is_strictly_within(root: Path, candidate: Path) -> bool:
    return not same_path(root, candidate) and contains_path(root, candidate)


def inspect_tools_root(paths: RuntimePaths) -> dict:
    """Check that the configured external root can be opened as a directory."""
    reason = paths.tools_root_error
    if paths.tools_root is None and reason is None:
        return {
            "status": "unconfigured",
            "reason": "unconfigured",
            "warning": "TOOLS_ROOT_NOT_CONFIGURED",
            "resolved_root": None,
        }

    if reason is None:
        try:
            resolved_root = validate_tools_root(
                str(paths.tools_root), state_root=paths.state_root, vault_root=paths.vault_root,
            )
            fd = os.open(resolved_root, _DIRECTORY_FLAGS)
            try:
                root_info = os.fstat(fd)
            finally:
                os.close(fd)
        except MemKBError as error:
            reason = error.details.get("reason")
        except (OSError, RuntimeError, ValueError):
            reason = "root_inaccessible"
        else:
            if stat.S_ISDIR(root_info.st_mode):
                return {
                    "status": "ready", "reason": None, "warning": None,
                    "resolved_root": resolved_root,
                    "root_identity": (root_info.st_dev, root_info.st_ino),
                }

    if reason in ("invalid_syntax", "root_boundary_violation"):
        reason = "root_boundary_violation"
    else:
        reason = "root_inaccessible"
    return {
        "status": "unavailable",
        "reason": reason,
        "warning": "TOOLS_ROOT_UNAVAILABLE",
        "resolved_root": None,
    }


def _absolute_tool_target_parts(root: Path, target: str) -> Optional[list[str]]:
    """Strip an absolute link target's root prefix without following outside links."""
    parts = target.split("/")
    anchor = Path(root.anchor)
    prefixes = {*root.parents, root}
    current = anchor
    for index, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue

        candidate = current / part
        if candidate not in prefixes:
            # Darwin exposes /etc, /tmp and /var as direct aliases under /private.
            # Check the immediate link so realpath cannot hide an outside hop.
            alias_target = anchor / "private" / part
            if (
                sys.platform != "darwin" or current != anchor
                or part not in ("etc", "tmp", "var") or alias_target not in prefixes
            ):
                return None
            try:
                if current / os.readlink(candidate) != alias_target:
                    return None
            except OSError as error:
                if error.errno in (errno.ENOENT, errno.EINVAL):
                    return None
                raise
            candidate = alias_target

        if candidate == root:
            return parts[index + 1:]
        current = candidate
    return None


def _open_tool_root(root: Path, stack: ExitStack):
    """Open the canonical root and retain the directory chain for revalidation."""
    anchor_fd = os.open(root.anchor, _DIRECTORY_FLAGS)
    stack.callback(os.close, anchor_fd)
    directories = []
    descriptor = anchor_fd
    for part in root.parts[1:]:
        descriptor = os.open(part, _DIRECTORY_FLAGS, dir_fd=descriptor)
        stack.callback(os.close, descriptor)
        directories.append((part, descriptor))
    return anchor_fd, directories, descriptor, os.fstat(descriptor)


def _verify_tool_directories(parent_fd: int, directories: list) -> None:
    for name, descriptor in directories:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or not os.path.samestat(info, os.fstat(descriptor)):
            raise OSError(errno.ESTALE, "Tool directory changed during inspection")
        parent_fd = descriptor


def _close_tool_directories(directories: list) -> None:
    with ExitStack() as stack:
        for _, descriptor in directories:
            stack.callback(os.close, descriptor)
        directories.clear()


class _MissingToolTarget(Exception):
    """The path walk observed a missing component."""


def _resolve_tool_target(
    root: Path, entrypoint: str, anchor_fd: int, root_directories: list, root_fd: int, root_stat: os.stat_result,
    *, stack: ExitStack,
) -> Optional[Tuple[Path, int]]:
    """Walk each component and link hop, returning None for a boundary violation."""
    pending = deque(entrypoint.split("/"))
    directories = []
    final = None
    missing_depth = 0
    ever_missing = False
    link_count = 0
    stack.callback(_close_tool_directories, directories)
    while pending:
        part = pending.popleft()
        if part is None:
            # A link destination must be strictly inside the root.
            if not directories and not missing_depth and final is None:
                return None
            continue
        if final is not None:
            raise NotADirectoryError(errno.ENOTDIR, "Tool path parent is not a directory")
        if part in ("", "."):
            continue
        if part == "..":
            if missing_depth:
                missing_depth -= 1
            elif directories:
                os.close(directories.pop()[1])
            else:
                return None
            continue
        if missing_depth:
            missing_depth += 1
            continue

        parent_fd = directories[-1][1] if directories else root_fd
        try:
            info = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            missing_depth += 1
            ever_missing = True
            continue
        if stat.S_ISDIR(info.st_mode):
            has_remaining = any(component not in (None, "", ".") for component in pending)
            if not has_remaining:
                final = part, info
                break
            try:
                fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent_fd)
            except FileNotFoundError:
                raise OSError(errno.ESTALE, "Tool directory changed during inspection") from None
            directories.append((part, fd))
            if not os.path.samestat(info, os.fstat(fd)):
                raise OSError(errno.ESTALE, "Tool directory changed during inspection")
            continue
        if not stat.S_ISLNK(info.st_mode):
            final = part, info
            continue

        link_count += 1
        if link_count > 40:
            raise OSError(errno.ELOOP, "Too many symbolic links in tool path")
        try:
            target = os.readlink(part, dir_fd=parent_fd)
        except FileNotFoundError:
            raise OSError(errno.ESTALE, "Tool link changed during inspection") from None
        if target.startswith("/"):
            target_parts = _absolute_tool_target_parts(root, target)
            if target_parts is None:
                return None
            _close_tool_directories(directories)
        else:
            target_parts = target.split("/")
        pending.appendleft(None)
        pending.extendleft(reversed(target_parts))

    if ever_missing:
        raise _MissingToolTarget
    target_path = root.joinpath(*(name for name, _ in directories))
    if final is None:
        return target_path, stat.S_IFDIR
    final_name, final_stat = final
    if stat.S_ISREG(final_stat.st_mode):
        # Held descriptors can outlive a rename. Check the names before
        # reporting a path another process will use.
        try:
            final_now = os.stat(final_name, dir_fd=parent_fd, follow_symlinks=False)
            _verify_tool_directories(anchor_fd, root_directories)
            _verify_tool_directories(root_fd, directories)
            root_now = os.lstat(root)
        except FileNotFoundError:
            raise OSError(errno.ESTALE, "Tool path changed during inspection") from None
        if (
            not stat.S_ISDIR(root_now.st_mode) or not os.path.samestat(root_stat, root_now)
            or not stat.S_ISREG(final_now.st_mode) or not os.path.samestat(final_stat, final_now)
        ):
            raise OSError(errno.ESTALE, "Tool path changed during inspection")
    return target_path / final_name, final_stat.st_mode


def _tool_entrypoint_result(
    status: str, reason: str, warning: Optional[str] = None, resolved_tool: Optional[dict] = None,
) -> dict:
    return {
        "tool_status": status,
        "warnings": [warning] if warning else [],
        "resolved_tool": resolved_tool,
        "reason": reason,
    }


def inspect_tool_entrypoint(
    paths: RuntimePaths, raw_entrypoint: Optional[str], parse_error: Optional[str] = None,
    *, root_check: Optional[dict] = None,
) -> dict:
    """Locate a single regular file under the external tools root."""
    if parse_error not in ("invalid", "blocked"):
        error = validate_tool_entrypoint_rel_path(raw_entrypoint)
        if error is not None:
            parse_error = "invalid" if error[0] == "INVALID_ARGUMENT" else "blocked"
    if parse_error == "invalid":
        return _tool_entrypoint_result("invalid", "invalid", "TOOL_ENTRYPOINT_INVALID")
    if parse_error == "blocked":
        return _tool_entrypoint_result(
            "blocked", "boundary_violation", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION",
        )

    if root_check is None:
        root_check = inspect_tools_root(paths)
    if root_check["status"] != "ready":
        return _tool_entrypoint_result(root_check["status"], root_check["reason"], root_check["warning"])

    root = root_check["resolved_root"]
    violation = None
    try:
        with ExitStack() as stack:
            try:
                anchor_fd, directories, root_fd, root_stat = _open_tool_root(root, stack)
                root_identity = root_check.get("root_identity")
                if root_identity is not None and root_identity != (root_stat.st_dev, root_stat.st_ino):
                    raise OSError(errno.ESTALE, "Tool root changed during inspection")
            except (OSError, RuntimeError, ValueError):
                return _tool_entrypoint_result("unavailable", "root_inaccessible", "TOOLS_ROOT_UNAVAILABLE")
            checked = _resolve_tool_target(
                root, raw_entrypoint, anchor_fd, directories, root_fd, root_stat, stack=stack,
            )
            if checked is None:
                violation = _tool_entrypoint_result(
                    "blocked", "boundary_violation", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION",
                )
                return violation

            target_real, mode = checked
            if not stat.S_ISREG(mode):
                violation = _tool_entrypoint_result("unavailable", "not_regular_file", "TOOL_ENTRYPOINT_UNAVAILABLE")
                return violation
            return _tool_entrypoint_result("found", "found", resolved_tool={
                "relative_path": raw_entrypoint, "resolved_path": str(target_real),
            })
    except _MissingToolTarget:
        return _tool_entrypoint_result("missing", "not_found", "TOOL_ENTRYPOINT_NOT_FOUND")
    except (OSError, RuntimeError, ValueError) as error:
        if violation is not None and isinstance(error, OSError):
            return violation
        return _tool_entrypoint_result("unavailable", "inaccessible", "TOOL_ENTRYPOINT_UNAVAILABLE")


_KIT_ENTRY_LIMIT = 30
IGNORED_ASSET_ENTRIES = frozenset((".gitkeep", ".DS_Store"))


def resolve_assets_root(vault_root: Path) -> Tuple[Path, Optional[Path], bool]:
    """Return (assets_real, kits_real_or_none, ok) without exposing escaped targets."""
    vault_real = real_path(vault_root)
    assets_candidate = vault_real / ASSETS_ROOT
    if os.path.lexists(assets_candidate):
        try:
            assets_real = Path(os.path.realpath(assets_candidate))
        except (OSError, RuntimeError, ValueError):
            return assets_candidate, None, False
        if not _is_strictly_within(vault_real, assets_real):
            return assets_candidate, None, False
    else:
        assets_real = assets_candidate

    kits_real = None
    kits_candidate = assets_real / Path(KIT_ASSETS_DIR).relative_to(ASSETS_ROOT)
    if os.path.lexists(kits_candidate):
        try:
            candidate_real = Path(os.path.realpath(kits_candidate))
        except (OSError, RuntimeError, ValueError):
            return assets_real, None, True
        if _is_strictly_within(assets_real, candidate_real):
            kits_real = candidate_real
    return assets_real, kits_real, True


def _check_asset_disk_path(
    vault_real: Path, assets_real: Path, kits_real: Optional[Path], trimmed: str
) -> Optional[Path]:
    """Validate an asset path against _assets/ realpath; return resolved Path or None if escaped."""
    assets_candidate = vault_real / ASSETS_ROOT
    rel_inside_assets = Path(trimmed).relative_to(ASSETS_ROOT)
    target = vault_real / trimmed
    try:
        if os.path.lexists(target):
            resolved = Path(os.path.realpath(target))
            if not _is_strictly_within(assets_real, resolved):
                return None
            if kits_real is not None and same_path(resolved, kits_real):
                return None
            return resolved

        # Walk up to nearest existing ancestor to catch symlinked missing parents.
        ancestor = target.parent
        missing_parts = [target.name]
        while not os.path.lexists(ancestor):
            if same_path(ancestor, vault_real) or ancestor == ancestor.parent:
                break
            missing_parts.append(ancestor.name)
            ancestor = ancestor.parent
        if same_path(ancestor, vault_real) and not os.path.lexists(assets_candidate):
            return assets_real / rel_inside_assets
        ancestor_real = Path(os.path.realpath(ancestor))
        if not _is_within_or_same(assets_real, ancestor_real):
            return None
        resolved = ancestor_real.joinpath(*reversed(missing_parts))
        if not _is_strictly_within(assets_real, resolved):
            return None
        if kits_real is not None and same_path(resolved, kits_real):
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def inspect_kit_assets(
    paths: RuntimePaths, template_files: Tuple[str, ...], *, list_entries: bool = False
) -> dict:
    """Validate and inspect kit asset paths strictly within <vault_root>/_assets/."""
    raw_list = list(template_files)
    vault_real = real_path(paths.vault_root)
    assets_real, kits_real, assets_ok = resolve_assets_root(vault_real)

    allowed_paths = []
    resolved_assets = []
    existing_is_dir = {}
    blocked_count = 0
    has_symlink_outside = False
    has_missing_or_empty = False
    has_type_mismatch = False

    if not assets_ok:
        blocked_count = len(raw_list)
        resolved_assets = [
            {"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"} for _ in raw_list
        ]
        inferred = infer_file_format(())
        return {
            "template_files": [],
            "blocked_asset_count": blocked_count,
            "resolved_assets": resolved_assets,
            "inferred_file_format": inferred,
            "has_missing_or_empty": False,
            "has_type_mismatch": False,
            "has_symlink_outside": False,
        }

    for raw_path in raw_list:
        error = validate_kit_asset_rel_path(raw_path)
        if error is not None:
            blocked_count += 1
            resolved_assets.append({"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"})
            continue
        trimmed = raw_path[:-1] if raw_path.endswith("/") else raw_path
        resolved = _check_asset_disk_path(vault_real, assets_real, kits_real, trimmed)
        if resolved is None:
            blocked_count += 1
            resolved_assets.append({"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"})
            continue

        allowed_paths.append(raw_path)
        exists = False
        is_dir = False
        is_reg = False
        empty_dir = None
        entries = []
        entries_truncated = False

        try:
            info = os.stat(resolved)
        except OSError:
            info = None

        if info is not None:
            exists = True
            is_dir = stat.S_ISDIR(info.st_mode)
            is_reg = stat.S_ISREG(info.st_mode)
            existing_is_dir[raw_path] = is_dir
            if is_dir:
                valid_names = []
                found_valid = False
                try:
                    with os.scandir(resolved) as scan:
                        for child in scan:
                            if child.name in IGNORED_ASSET_ENTRIES:
                                continue
                            if child.is_symlink():
                                try:
                                    child_real = Path(os.path.realpath(child.path))
                                    child_ok = _is_strictly_within(assets_real, child_real)
                                except (OSError, RuntimeError, ValueError):
                                    child_ok = False
                                if not child_ok:
                                    has_symlink_outside = True
                                    continue
                            found_valid = True
                            if not list_entries:
                                break
                            valid_names.append(child.name)
                except OSError:
                    found_valid = False
                    valid_names = []
                if list_entries:
                    valid_names.sort()
                    empty_dir = len(valid_names) == 0
                    entries_truncated = len(valid_names) > _KIT_ENTRY_LIMIT
                    entries = valid_names[:_KIT_ENTRY_LIMIT]
                else:
                    empty_dir = not found_valid

        if exists and is_dir:
            kind_status = "empty_dir" if empty_dir else "dir"
            item_format = "bundle"
        elif exists and is_reg:
            kind_status = "file"
            item_format = file_extension(raw_path) or "unknown"
        elif exists:
            kind_status = "file"
            item_format = "unknown"
        else:
            if raw_path.endswith("/"):
                kind_status = "missing"
                item_format = "bundle"
            else:
                ext = file_extension(raw_path)
                kind_status = "missing" if ext is not None else "pending_confirmation"
                item_format = ext or "unknown"

        if (not exists) or (empty_dir is True):
            has_missing_or_empty = True
        if exists and not is_dir and (raw_path.endswith("/") or not is_reg):
            has_type_mismatch = True

        resolved_assets.append({
            "relative_path": raw_path,
            "resolved_path": str(resolved),
            "exists": exists,
            "is_dir": is_dir,
            "kind_status": kind_status,
            "format": item_format,
            "empty_dir": empty_dir,
            "entries": entries,
            "entries_truncated": entries_truncated,
        })

    inferred = infer_file_format(allowed_paths, existing_is_dir)
    return {
        "template_files": allowed_paths,
        "blocked_asset_count": blocked_count,
        "resolved_assets": resolved_assets,
        "inferred_file_format": inferred,
        "has_missing_or_empty": has_missing_or_empty,
        "has_type_mismatch": has_type_mismatch,
        "has_symlink_outside": has_symlink_outside,
    }


def load_template_sections(paths: RuntimePaths, doc_type: str):
    """Safely read _templates/<doc_type>.md and extract required H2 headings (shared with doctor)."""
    template_rel_path = f"{TEMPLATES_DIR}/{doc_type}.md"
    try:
        templates_real = resolve_vault_path(paths, TEMPLATES_DIR)
        template_real = resolve_vault_path(paths, template_rel_path)
    except MemKBError as error:
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION",
            f"Template path escapes the Vault boundary: {template_rel_path}",
            template_rel_path=template_rel_path,
        ) from error
    if same_path(templates_real, template_real) or not contains_path(templates_real, template_real):
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION",
            f"Template path must stay inside {TEMPLATES_DIR}/: {template_rel_path}",
            template_rel_path=template_rel_path,
        )

    vault_real = real_path(paths.vault_root)
    with ExitStack() as stack:
        try:
            vault_fd = os.open(vault_real, _DIRECTORY_FLAGS)
            stack.callback(os.close, vault_fd)
        except OSError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Cannot open Vault root for template check: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="vault_unreadable",
            ) from error
        try:
            templates_fd = os.open(TEMPLATES_DIR, _DIRECTORY_FLAGS, dir_fd=vault_fd)
            stack.callback(os.close, templates_fd)
        except FileNotFoundError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template directory is missing: {TEMPLATES_DIR}/",
                template_rel_path=template_rel_path,
                reason="template_missing",
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise MemKBError(
                    "PATH_BOUNDARY_VIOLATION",
                    f"Template directory must not be a symbolic link: {TEMPLATES_DIR}/",
                    template_rel_path=template_rel_path,
                ) from error
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template directory is unreadable: {TEMPLATES_DIR}/",
                template_rel_path=template_rel_path,
                reason="template_unreadable",
            ) from error
        try:
            descriptor = os.open(
                f"{doc_type}.md",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=templates_fd,
            )
            stack.callback(os.close, descriptor)
        except FileNotFoundError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template file is missing: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_missing",
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise MemKBError(
                    "PATH_BOUNDARY_VIOLATION",
                    f"Template file must not be a symbolic link: {template_rel_path}",
                    template_rel_path=template_rel_path,
                ) from error
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template file is unreadable: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_unreadable",
            ) from error
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template must be a regular file: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_not_regular_file",
            )
        try:
            with open(descriptor, "rb", closefd=False) as stream:
                raw = stream.read()
        except OSError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template file is unreadable: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_unreadable",
            ) from error

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template is not valid UTF-8: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="template_invalid_utf8",
        ) from error

    parsed = parse_frontmatter(text)
    if parsed.parse_error:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template Frontmatter is invalid: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="template_frontmatter_invalid",
        )
    expected, duplicates = extract_template_h2_sections(parsed.body)
    if duplicates:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template defines duplicate required H2 sections: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="duplicate_template_sections",
            duplicate_template_sections=list(duplicates),
        )
    if not expected:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template has no valid H2 sections: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="template_has_no_h2_sections",
        )
    return template_rel_path, expected
