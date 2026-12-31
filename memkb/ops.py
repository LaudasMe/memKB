"""Workspace initialization, installation, upgrade, Git snapshots and shared checks."""

import errno
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Optional
from uuid import uuid4

from . import db, kb_draft
from .kb_parser import (
    ASSETS_ROOT,
    CASE_DIRECTORY,
    FORMAL_DIRECTORIES,
    KIT_ASSETS_DIR,
    TEMPLATES_DIR,
    knowledge_directories,
)
from .runtime import (
    TEMPLATE_VERSION,
    MemKBError,
    RuntimePaths,
    WorkspaceConfig,
    atomic_create_text,
    atomic_replace_text,
    check_directory,
    existing_path_mode,
    lock_directory,
    publish_workspace_config,
    resolve_child_path,
    resolve_runtime_paths,
    same_path,
    validate_tools_root,
)

_REPO = Path(__file__).resolve().parents[1]
VAULT_ASSETS_ROOT = _REPO / "assets/vault"
SKILL_SOURCE = _REPO / "assets/skill/memory-kb/SKILL.md"
COMMAND_SOURCE = _REPO / "bin/memkb"
_VAULT_IGNORE = ".DS_Store\n.obsidian/workspace.json\n.obsidian/workspace-mobile.json\n"
_DISPLAY_ASSETS = ("INDEX.md", "治理看板.base")
VAULT_ASSETS = (*_DISPLAY_ASSETS, *(f"{TEMPLATES_DIR}/{kind}.md" for kind in FORMAL_DIRECTORIES.values()))


def _read_git_marker(vault: Path, path: Path) -> bytes:
    marker = resolve_child_path(vault, path)
    if marker.is_file():
        with marker.open("rb") as stream:
            contents = stream.read(4097)
        if len(contents) <= 4096:
            return contents.rstrip(b"\r\n")
    raise MemKBError("INVALID_CONFIG", f"Invalid local Git marker: {path}")


def has_valid_git_repository(vault: Path) -> bool:
    mode = existing_path_mode(vault, ".git")
    if mode is None:
        return False
    git_dir = resolve_child_path(vault, ".git")
    if stat.S_ISREG(mode):
        pointer = _read_git_marker(vault, git_dir)
        if not pointer.startswith(b"gitdir: ") or not pointer[8:]:
            raise MemKBError("INVALID_CONFIG", f"Invalid local Git pointer: {git_dir}")
        git_dir = resolve_child_path(vault, os.fsdecode(pointer[8:]))

    head = _read_git_marker(vault, git_dir / "HEAD")
    if not (
        (head.startswith(b"ref: refs/") and head[10:] and b"\n" not in head)
        or re.fullmatch(rb"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", head)
    ):
        raise MemKBError("INVALID_CONFIG", f"Invalid local Git HEAD: {git_dir}")
    common_dir = git_dir
    common_marker = resolve_child_path(vault, git_dir / "commondir")
    if common_marker.exists():
        pointer = _read_git_marker(vault, common_marker)
        common_dir = resolve_child_path(vault, git_dir / os.fsdecode(pointer))
    for name in ("objects", "refs"):
        if not resolve_child_path(vault, common_dir / name).is_dir():
            raise MemKBError("INVALID_CONFIG", f"Missing local Git {name} directory: {common_dir}")
    return True


def _preflight(paths: RuntimePaths) -> None:
    for config in protected_host_paths():
        if any(_overlap(root, config) for root in (paths.state_root, paths.vault_root)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Workspace overlaps host configuration: {config}")
    check_directory(paths.vault_root)


def check_real_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real Vault directory: {path}")


def vault_file_exists(vault: Path, name: str) -> bool:
    mode = existing_path_mode(vault, name)
    if mode is not None and (not stat.S_ISREG(mode) or (vault / name).is_symlink()):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {vault / name}")
    return mode is not None


def _init_git(vault: Path) -> None:
    if has_valid_git_repository(vault):
        return

    # Git must own only the staging directory until initialization succeeds.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        with tempfile.TemporaryDirectory(prefix=".memkb-git-", dir=vault) as staging:
            subprocess.run(
                ["git", "init", "--quiet", "--template=", staging],
                cwd=staging,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            target = resolve_child_path(vault, ".git")
            if has_valid_git_repository(vault):
                return
            try:
                (Path(staging) / ".git").rename(target)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not has_valid_git_repository(vault):
                    raise
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or f"exit status {error.returncode}"
        raise MemKBError("GIT_INIT_FAILED", f"Git initialization failed: {detail}") from error
    except OSError as error:
        raise MemKBError("GIT_INIT_FAILED", f"Git initialization failed: {error}") from error


def init_workspace(*, tools_root: Optional[str] = None) -> WorkspaceConfig:
    """Initialize a local workspace or reuse its existing Vault binding."""
    return _deliver(home=None, tools_root=tools_root).config


# Published V1.0.0 skeleton (f44f201). The additional two digests are identical
# across the V1.1.0 through V1.3.1 releases.
_ORIGINAL_ASSET_HASHES = {
    "INDEX.md": ("34e1de50ba7b206c3418c41a353e04ce6b4709d8c592a3c6dfeb2d2c7fab5d16",
                 "137db1a12c640827d0df04874481e5d154e019a590be9a7eff2969790352c0d8"),
    "_templates/concept.md": ("eb907176f99a6c73c8b55b1673335d4155da4e95872ce90d872fb52a9d5174a3",),
    "_templates/decision.md": ("1d22049e326e915e421fb266c24646ff90500ed75e32ae15abd568952c16e188",),
    "_templates/playbook.md": ("a043fd7f21c072e05204123f1d247cd43e13c4a8bb5587f22464ccd72d10ad22",),
    "_templates/research.md": ("6810c5f2ed344aa4ea5eaa99be338bd4ccb808adb0f4d83bb8842f4db0b6be63",),
    "治理看板.base": ("7a1773fd4bdcd609c3b7397207ad9027ff496c15868efa0f3d46e4037a140b3d",
                    "607d624d7d466ab0e1ce319a5c48c48ec604a90e4f58457f453502b9704cd2ee"),
}


@dataclass(frozen=True)
class InstallStep:
    action: str
    path: Path
    reason: str
    content: Optional[bytes] = None
    original: Optional[bytes] = None
    link_target: Optional[Path] = None
    backup: Optional[Path] = None


@dataclass(frozen=True)
class InstallReport:
    steps: list
    trigram: dict
    config: Optional[WorkspaceConfig] = None


@dataclass(frozen=True)
class _InstallPlan:
    directories: dict
    prepare: list
    binding: InstallStep
    finish: list
    tools_root: Optional[str]
    missing: list

    def steps(self):
        return [*self.prepare, self.binding, *self.finish]


def home_path() -> Path:
    return Path.home().resolve()


def host_paths(*, dsh_config=None) -> dict:
    home = home_path()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser().absolute()
    dsh_home = Path(os.environ.get("DSH_HOME") or home / ".dsh").expanduser().absolute()
    return {
        "codex": codex_home / "config.toml",
        "agy": home / ".gemini/config/mcp_config.json",
        "dsh": Path(dsh_config).expanduser().absolute() if dsh_config else dsh_home / "cordis.patch.yml",
    }


def protected_host_paths():
    for path in host_paths().values():
        yield path
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved != path:
            yield resolved


def install_targets(home: Path):
    return home / ".local/bin/memkb", home / ".agents/skills/memory-kb/SKILL.md"


def _overlap(first: Path, second: Path) -> bool:
    for left, right in ((first, second), (second, first)):
        if any(same_location(left, path) for path in (right, *right.parents)):
            return True
    return False


def same_location(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def _require_real_directories(root: Path, parent: Path) -> None:
    for part in parent.relative_to(root).parts:
        root = root / part
        check_real_directory(root)


@contextmanager
def ensure_private_directory(root: Path, target: Path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(root, flags)
        stack.callback(os.close, parent)
        for part in target.relative_to(root).parts:
            try:
                os.mkdir(part, dir_fd=parent)
            except FileExistsError:
                pass
            try:
                parent = os.open(part, flags, dir_fd=parent)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Install directory changed: {target}") from error
                raise
            stack.callback(os.close, parent)
        yield parent


def regular_contents(path: Path, *, dir_fd=None) -> Optional[bytes]:
    try:
        descriptor = os.open(
            path.name if dir_fd is not None else path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {path}") from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {path}")
        return stream.read()


def correct_link(path: Path) -> bool:
    return path.is_symlink() and path.exists() and path.resolve() == COMMAND_SOURCE


def _link_step(entry: Path) -> InstallStep:
    if correct_link(entry):
        return InstallStep("skip", entry, "already linked to this checkout")
    if entry.exists() or entry.is_symlink():
        raise MemKBError("INSTALL_CONFLICT", f"Existing command is not owned by this checkout: {entry}")
    return InstallStep("link", entry, f"link to {COMMAND_SOURCE}")


def _copy_step(path: Path, content: bytes, reason: str) -> InstallStep:
    current = regular_contents(path)
    if current is None:
        return InstallStep("create", path, reason, content)
    if current == content:
        return InstallStep("skip", path, f"already matches {reason}", original=current)
    raise MemKBError("INSTALL_CONFLICT", f"Existing file conflicts with {reason}: {path}")


def _asset_steps(paths: RuntimePaths, names, upgrade: bool):
    vault = paths.vault_root
    for name in names:
        asset = vault / name
        payload = (VAULT_ASSETS_ROOT / name).read_bytes()
        vault_file_exists(vault, name)
        previous = regular_contents(asset)
        if previous is None:
            yield InstallStep("create", asset, "initialize system asset", payload)
        elif previous == payload:
            yield InstallStep("skip", asset, "current system asset")
        elif not upgrade:
            yield InstallStep("skip", asset, "preserve existing asset")
        else:
            digest = sha256(previous).hexdigest()
            if digest in _ORIGINAL_ASSET_HASHES.get(name, ()):
                directory = paths.state_root / "backups/template-assets"
                _require_real_directories(paths.state_root, directory)
                backup = directory / f"{digest}-{asset.name}"
                yield _copy_step(backup, previous, "backup of original system asset")
                yield InstallStep("replace", asset, "upgrade backed-up system asset", payload, previous,
                                  backup=backup)
            else:
                version = TEMPLATE_VERSION
                current_digest = sha256(payload).hexdigest()[:12]
                reference = asset.with_name(f"{asset.stem}.memkb-{version}-{current_digest}{asset.suffix}")
                yield InstallStep("skip", asset, "preserve customized or unrecognized asset")
                yield _copy_step(reference, payload, "reference for customized asset, merge manually")


def _host_steps(paths, home, release_entry, sync_skill):
    if sys.version_info < (3, 9) or shutil.which("git") is None:
        raise MemKBError("INSTALL_PREREQUISITE", "Installing memKB requires Python 3.9 or later and Git")
    entry, skill = install_targets(home)
    for path in (entry, skill):
        _require_real_directories(home, path.parent)
        if any(_overlap(root, path) for root in (paths.state_root, paths.vault_root)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Workspace overlaps install target: {path}")
        if any(_overlap(config, path) for config in protected_host_paths()):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Install target overlaps host configuration: {path}")

    if release_entry is None:
        yield _link_step(entry)
    elif entry.exists() and not entry.is_symlink():
        raise MemKBError("INSTALL_CONFLICT", f"Refusing to replace a non-link command: {entry}")
    elif entry.is_symlink() and entry.resolve() == release_entry:
        yield InstallStep("skip", entry, "already linked to this release")
    else:
        yield InstallStep("link", entry, f"switch to {release_entry}", link_target=release_entry)

    payload = SKILL_SOURCE.read_bytes()
    previous = regular_contents(skill)
    if previous is None or previous == payload:
        yield _copy_step(skill, payload, "bundled memory-kb Skill")
    elif sync_skill:
        directory = paths.state_root / "backups"
        _require_real_directories(paths.state_root, directory)
        backup = directory / f"SKILL.md.pre-{TEMPLATE_VERSION}-{sha256(previous).hexdigest()}.bak"
        yield _copy_step(backup, previous, "backup before Skill sync")
        yield InstallStep("replace", skill, "sync bundled memory-kb Skill", payload, previous, backup=backup)
    else:
        source = release_entry.parents[1] / SKILL_SOURCE.relative_to(_REPO) if release_entry else SKILL_SOURCE
        yield InstallStep("skip", skill, f"preserve existing Skill, merge {source} manually or use --sync-skill. "
                          "Older rules may ignore invocation modes")


def _case_step(paths, upgrade, adopt, *, preview):
    vault = paths.vault_root
    if adopt is not None and (not upgrade or not Path(adopt).is_absolute() or Path(adopt).resolve() != vault):
        raise MemKBError("INSTALL_CONFLICT", f"--adopt-existing-cases requires --upgrade-templates and {vault}")
    if paths.config is not None and (not upgrade or CASE_DIRECTORY in knowledge_directories(paths.config)):
        return None
    directory = vault / CASE_DIRECTORY
    check_real_directory(directory)
    try:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries]
    except FileNotFoundError:
        return None
    if not names:
        return None
    if ".gitkeep" in names:
        vault_file_exists(vault, f"{CASE_DIRECTORY}/.gitkeep")
    if names == [".gitkeep"]:
        marker = (directory / ".gitkeep").lstat()
        if stat.S_ISREG(marker.st_mode) and marker.st_size == 0:
            return None
    impact = (
        f"{len(names)} direct entries. The entire directory and its subdirectories will be indexed. "
        "Valid notes without status may appear in default searches. Move excluded material before previewing."
    )
    if adopt is None:
        impact += f' Preview with install --dry-run --upgrade-templates, then use --adopt-existing-cases "{vault}".'
        if not preview:
            raise MemKBError("INSTALL_CONFLICT", f"Confirmation required for {directory}. {impact}")
    return InstallStep("confirm" if adopt is None else "adopt", directory, impact)


def _binding_step(paths, tools_root, upgrade):
    path = paths.state_root / "config.json"
    if paths.config is None:
        return InstallStep("create", path, f"bind state to Vault with templates {TEMPLATE_VERSION}")
    previous = regular_contents(path)
    if previous is None:
        raise MemKBError("CONFIG_CONFLICT", f"Workspace binding changed: {path}")
    data = json.loads(previous)
    changed = False
    if tools_root is not None:
        if data.get("tools_root") is None:
            data["tools_root"] = tools_root
            changed = True
        else:
            try:
                bound = validate_tools_root(
                    data["tools_root"], state_root=paths.state_root, vault_root=paths.vault_root
                )
            except MemKBError:
                raise MemKBError("CONFIG_CONFLICT", "Workspace has an invalid tools_root configured") from None
            if not same_path(bound, Path(tools_root)):
                raise MemKBError("CONFIG_CONFLICT", "Workspace is already bound to a different tools_root")
    if upgrade and paths.config.template_version != TEMPLATE_VERSION:
        data.update(
            template_version=TEMPLATE_VERSION,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        changed = True
    version = data["template_version"]
    if not changed:
        return InstallStep("skip", path, f"preserve workspace binding {version}", original=previous)
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return InstallStep("replace", path, f"update binding {paths.config.template_version} to {version}", payload, previous)


def _directory_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real directory: {path}")
    return info.st_dev, info.st_ino


def _install_plan(paths, *, home, tools_root, upgrade, adopt, sync_skill, release_entry,
                  preview, state_lock=None, created_state=False):
    if tools_root is not None:
        tools_root = str(validate_tools_root(tools_root, state_root=paths.state_root, vault_root=paths.vault_root))
    _preflight(paths)
    vault = paths.vault_root
    enabled = knowledge_directories(paths.config)
    target = knowledge_directories(None) if upgrade else enabled
    directories = {}
    prepare = []
    for directory in (paths.state_root, vault, *(vault / name for name in (
        *target, TEMPLATES_DIR, ASSETS_ROOT, KIT_ASSETS_DIR
    ))):
        identity = _directory_identity(directory)
        directories[directory] = identity
        create = identity is None or (created_state and directory == paths.state_root)
        prepare.append(InstallStep("create" if create else "skip", directory, "workspace directory"))
        if directory == vault:
            action = "skip" if has_valid_git_repository(vault) else "create"
            prepare.append(InstallStep(action, vault / ".git", "local Vault Git"))

    missing = [name for name in enabled if directories[vault / name] is None] if paths.config else []
    if missing:
        kb_draft.check_missing_directories(paths, missing, state_lock=state_lock)
    case_step = _case_step(paths, upgrade, adopt, preview=preview)
    if case_step:
        prepare.insert(0, case_step)

    for name in (".gitignore", *(f"{name}/.gitkeep" for name in (*target, KIT_ASSETS_DIR))):
        exists = vault_file_exists(vault, name)
        content = _VAULT_IGNORE.encode() if name == ".gitignore" else b""
        prepare.append(InstallStep("skip" if exists else "create", vault / name, "Vault marker",
                                   None if exists else content))

    # Only templates, backups and markers may be published before activation.
    templates = [f"{TEMPLATES_DIR}/{kind}.md" for name, kind in FORMAL_DIRECTORIES.items() if name in target]
    update = upgrade or paths.config is None
    prepare.extend(_asset_steps(paths, templates, update))
    binding = _binding_step(paths, tools_root, upgrade)
    finish = []
    if CASE_DIRECTORY in target:
        for step in _asset_steps(paths, _DISPLAY_ASSETS, update):
            (prepare if paths.state_root in step.path.parents else finish).append(step)
    if home is not None:
        finish.extend(_host_steps(paths, home, release_entry, sync_skill))
    return _InstallPlan(directories, prepare, binding, finish, tools_root, missing)


def _apply_install_step(paths: RuntimePaths, home: Path, step: InstallStep) -> None:
    if step.action == "link":
        with ensure_private_directory(home, step.path.parent) as parent:
            if step.link_target:
                if not os.access(step.link_target, os.X_OK):
                    raise MemKBError("INSTALL_CONFLICT", f"Release command missing: {step.link_target}")
                temporary = f".memkb-{uuid4().hex}"
                os.symlink(step.link_target, temporary, dir_fd=parent)
                try:
                    if step.path.exists() and not step.path.is_symlink():
                        raise MemKBError("INSTALL_CONFLICT", f"Command changed: {step.path}")
                    os.replace(temporary, step.path.name, src_dir_fd=parent, dst_dir_fd=parent)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=parent)
                    except FileNotFoundError:
                        pass
                return
            try:
                os.symlink(COMMAND_SOURCE, step.path.name, dir_fd=parent)
            except FileExistsError:
                _link_step(step.path)
        return
    if step.content is None:
        if step.original is not None and regular_contents(step.path) != step.original:
            raise MemKBError("INSTALL_CONFLICT", f"File changed after preview: {step.path}")
        return
    root = next(directory for directory in (paths.state_root, paths.vault_root, home) if directory in step.path.parents)
    _require_real_directories(root, step.path.parent)
    name = str(step.path.relative_to(root))
    contents = step.content.decode("utf-8")
    if step.action == "create":
        if root != paths.vault_root:
            with ensure_private_directory(root, step.path.parent):
                pass
        try:
            atomic_create_text(root, name, contents)
        except FileExistsError:
            _copy_step(step.path, step.content, step.reason)
    elif step.action == "replace":
        if root == paths.state_root and name == "config.json":
            if regular_contents(step.path) != step.original:
                raise MemKBError("INSTALL_CONFLICT", f"Workspace binding changed: {step.path}")
            # The state lock serializes writers. Keep the original binding visible until publication.
            atomic_replace_text(root, name, contents)
        else:
            _require_real_directories(paths.state_root, step.backup.parent)
            if regular_contents(step.backup) != step.original:
                raise MemKBError("INSTALL_CONFLICT", f"Backup changed before replacement: {step.backup}")
            _publish_upgrade(root, step, contents)


def _publish_upgrade(root: Path, step: InstallStep, contents: str) -> None:
    """Keep the displaced inode recoverable and publish without replacing a racing file."""
    path = step.path
    recovery_dir = f".memkb-preserved-{uuid4().hex}"
    preserved = path.parent / recovery_dir / path.name
    with ensure_private_directory(root, path.parent) as parent:
        os.mkdir(recovery_dir, mode=0o700, dir_fd=parent)
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            recovery = os.open(recovery_dir, flags, dir_fd=parent)
            try:
                os.rename(path.name, path.name, src_dir_fd=parent, dst_dir_fd=recovery)
                try:
                    if regular_contents(preserved, dir_fd=recovery) != step.original:
                        raise MemKBError("INSTALL_CONFLICT", f"File changed during upgrade: {path}")
                    atomic_create_text(root, str(path.relative_to(root)), contents)
                except BaseException as error:
                    try:
                        os.link(path.name, path.name, src_dir_fd=recovery, dst_dir_fd=parent, follow_symlinks=False)
                    except OSError as restore_error:
                        raise MemKBError(
                            "INSTALL_CONFLICT", f"Upgrade interrupted for {path}; previous contents saved at {preserved}",
                            preserved_path=str(preserved),
                        ) from restore_error
                    os.unlink(path.name, dir_fd=recovery)
                    if isinstance(error, FileExistsError):
                        raise MemKBError("INSTALL_CONFLICT", f"File appeared during upgrade: {path}") from error
                    raise
                # Retain a captured inode if an editor holding it open has changed its bytes.
                if regular_contents(preserved, dir_fd=recovery) != step.original:
                    raise MemKBError(
                        "INSTALL_CONFLICT", f"Concurrent edit preserved at {preserved}",
                        preserved_path=str(preserved),
                    )
                os.unlink(path.name, dir_fd=recovery)
            finally:
                os.close(recovery)
        finally:
            try:
                os.rmdir(recovery_dir, dir_fd=parent)
            except OSError as error:
                if error.errno != errno.ENOTEMPTY:
                    raise


def _verify_binding(paths, plan, descriptor, upgrade, adopt):
    if (resolve_runtime_paths(state_lock=descriptor) != paths
            or regular_contents(plan.binding.path) != plan.binding.original):
        raise MemKBError("CONFIG_CONFLICT", f"Workspace binding changed: {plan.binding.path}")
    for directory, expected in plan.directories.items():
        if expected is None or _directory_identity(directory) != expected:
            raise MemKBError("INSTALL_CONFLICT", f"Workspace directory changed: {directory}")
    for step in plan.prepare:
        if step.path in plan.directories or step.path == paths.vault_root / ".git":
            continue
        if not step.path.is_file() or step.path.is_symlink():
            raise MemKBError("INSTALL_CONFLICT", f"Prepared file changed: {step.path}")
    _case_step(paths, upgrade, adopt, preview=False)


def _execute(paths, plan, descriptor, *, home, upgrade, adopt):
    vault = paths.vault_root
    completed = []
    try:
        for step in plan.steps():
            path = step.path
            if path in plan.directories:
                if step.action in ("confirm", "adopt"):
                    continue
                identity = plan.directories[path]
                if identity is None:
                    path.mkdir(parents=path == vault)
                    plan.directories[path] = _directory_identity(path)
                elif _directory_identity(path) != identity:
                    raise MemKBError("INSTALL_CONFLICT", f"Directory changed: {path}")
            elif path == vault / ".git":
                _init_git(vault)
            elif step is plan.binding:
                _verify_binding(paths, plan, descriptor, upgrade, adopt)
                if paths.config is None:
                    publish_workspace_config(paths, tools_root=plan.tools_root)
                else:
                    _apply_install_step(paths, home, step)
            else:
                _apply_install_step(paths, home, step)
            if step.action != "skip":
                completed.append(str(path))
        return resolve_runtime_paths(state_lock=descriptor).config
    except (MemKBError, OSError, ValueError) as error:
        # A failed syscall does not prove that the binding is still the old one.
        try:
            config = resolve_runtime_paths(state_lock=descriptor).config
            version = config.template_version if config else "unbound"
        except (MemKBError, OSError):
            version = "unknown"
        code = "INIT_FAILED" if home is None else "INSTALL_FAILED"
        details = {}
        if isinstance(error, MemKBError):
            code, details = error.code, error.details
        raise MemKBError(
            code, f"{error}. Failed at {path}. Active template version: {version}. "
                  "Check the files, preview again and retry to finish remaining steps.",
            completed=completed, failed_path=str(path), template_version=version, **details,
        ) from error


def _deliver(*, home, tools_root=None, dry_run=False, upgrade_templates=False,
             adopt_existing_cases=None, sync_skill=False, release_entry=None):
    options = dict(home=home, tools_root=tools_root, upgrade=upgrade_templates,
                   adopt=adopt_existing_cases, sync_skill=sync_skill, release_entry=release_entry)
    try:
        paths = resolve_runtime_paths()
        plan = _install_plan(paths, preview=dry_run, **options)
        trigram = run_checked(_check_trigram) if home else {}
        if dry_run:
            return InstallReport(plan.steps(), trigram, paths.config)

        try:
            paths.state_root.mkdir(parents=True)
            created_state = True
        except FileExistsError:
            created_state = False
        with ExitStack() as stack:
            guard_drafts = paths.config is not None and (upgrade_templates or bool(plan.missing))
            if guard_drafts:
                stack.enter_context(kb_draft.draft_lock(paths))
            descriptor = stack.enter_context(lock_directory(paths.state_root))
            current = resolve_runtime_paths(state_lock=descriptor)
            if current != paths:
                raise MemKBError("CONFIG_CONFLICT", "Workspace changed while waiting. Preview and retry.")
            plan = _install_plan(current, preview=False, state_lock=descriptor,
                                 created_state=created_state, **options)
            if plan.missing and not guard_drafts:
                raise MemKBError("INSTALL_CONFLICT", "A knowledge directory disappeared. Preview and retry.")
            config = _execute(current, plan, descriptor, home=home, upgrade=upgrade_templates,
                              adopt=adopt_existing_cases)
        return InstallReport(plan.steps(), trigram, config)
    except (OSError, RuntimeError, ValueError) as error:
        code = "INIT_FAILED" if home is None else "INSTALL_FAILED"
        raise MemKBError(code, f"Workspace installation failed: {error}") from error


def install_workspace(*, dry_run=False, upgrade_templates=False, adopt_existing_cases=None,
                      sync_skill=False, tools_root=None, release_entry=None) -> InstallReport:
    """Install from a checkout or a staged release using the same workspace plan."""
    return _deliver(home=home_path(), dry_run=dry_run, upgrade_templates=upgrade_templates,
                    adopt_existing_cases=adopt_existing_cases, sync_skill=sync_skill,
                    tools_root=tools_root, release_entry=release_entry)


def run_checked(check, *args):
    try:
        return check(*args)
    except MemKBError as error:
        return {"status": "error", "code": error.code, "message": str(error), **error.details}
    except (OSError, sqlite3.Error, subprocess.SubprocessError, UnicodeError) as error:
        return {"status": "error", "message": str(error)}


def _check_trigram() -> dict:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='trigram')")
    return {"status": "ready"}


def check_trigram() -> dict:
    """Probe SQLite FTS5 trigram availability."""
    return _check_trigram()




def bound_workspace(*, restoring=False):
    paths = resolve_runtime_paths(allow_restore=restoring)
    if paths.config is None:
        raise MemKBError("CONFIG_CONFLICT", "Initialize the workspace before backing up or restoring it")
    return paths


def vault_snapshot():
    """Stage and commit the current Vault in its own local Git repository."""
    paths = bound_workspace()
    try:
        with db.state_access(paths.state_root):
            if not paths.vault_root.is_dir():
                raise MemKBError("VAULT_UNAVAILABLE", f"Vault is unavailable: {paths.vault_root}")
            if not has_valid_git_repository(paths.vault_root):
                raise MemKBError("CONFIG_CONFLICT", "Initialize the Vault Git repository first")
            env = {
                key: value for key, value in os.environ.items()
                if not key.startswith("GIT_") or key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))
            }
            command = [
                "git", "-C", str(paths.vault_root), "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false",
            ]

            def git(*arguments, check=True):
                return subprocess.run(
                    [*command, *arguments], env=env, check=check, capture_output=True, text=True,
                )

            git("add", "-A", "--", ".")
            different = git("diff", "--cached", "--quiet", "--exit-code", check=False)
            if different.returncode == 1:
                git("commit", "-m", "Snapshot memKB Vault")
            elif different.returncode != 0:
                raise MemKBError("GIT_SNAPSHOT_FAILED", different.stderr.strip())
            return {"committed": different.returncode == 1, "commit": git("rev-parse", "HEAD").stdout.strip()}
    except subprocess.CalledProcessError as error:
        raise MemKBError("GIT_SNAPSHOT_FAILED", error.stderr.strip() or str(error)) from error
    except OSError as error:
        raise MemKBError("GIT_SNAPSHOT_FAILED", str(error)) from error
