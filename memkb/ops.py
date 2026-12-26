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
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Optional
from uuid import uuid4

from . import db
from .kb_parser import (
    ASSETS_ROOT,
    KIT_ASSETS_DIR,
    KNOWLEDGE_DIRECTORIES,
    TEMPLATES_DIR,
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
_VAULT_ASSETS_ROOT = _REPO / "assets/vault"
SKILL_SOURCE = _REPO / "assets/skill/memory-kb/SKILL.md"
COMMAND_SOURCE = _REPO / "bin/memkb"
_VAULT_IGNORE = ".DS_Store\n.obsidian/workspace.json\n.obsidian/workspace-mobile.json\n"
_VAULT_DIRS = (*KNOWLEDGE_DIRECTORIES, TEMPLATES_DIR, ASSETS_ROOT, KIT_ASSETS_DIR)
VAULT_ASSETS = (
    "INDEX.md",
    "治理看板.base",
    f"{TEMPLATES_DIR}/research.md",
    f"{TEMPLATES_DIR}/decision.md",
    f"{TEMPLATES_DIR}/playbook.md",
    f"{TEMPLATES_DIR}/concept.md",
    f"{TEMPLATES_DIR}/kit.md",
)
_VAULT_MARKERS = tuple(
    f"{directory}/.gitkeep" for directory in (*KNOWLEDGE_DIRECTORIES, KIT_ASSETS_DIR)
)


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
    vault = paths.vault_root
    check_directory(vault)
    for directory in _VAULT_DIRS:
        check_real_directory(vault / directory)
    for name in (".gitignore", *_VAULT_MARKERS, *VAULT_ASSETS):
        vault_file_exists(vault, name)
    has_valid_git_repository(vault)


def check_real_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real Vault directory: {path}")


def vault_file_exists(vault: Path, name: str) -> bool:
    mode = existing_path_mode(vault, name)
    if mode is not None and not stat.S_ISREG(mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {vault / name}")
    return mode is not None


def _init_vault_files(vault: Path) -> None:
    for directory in _VAULT_DIRS:
        path = vault / directory
        path.mkdir(exist_ok=True)
        check_real_directory(path)

    for name in (".gitignore", *_VAULT_MARKERS, *VAULT_ASSETS):
        if vault_file_exists(vault, name):
            continue
        relative = Path(name)
        if name == ".gitignore":
            contents = _VAULT_IGNORE
        elif relative.name == ".gitkeep":
            contents = ""
        else:
            contents = (_VAULT_ASSETS_ROOT / relative).read_text(encoding="utf-8")
        try:
            atomic_create_text(vault, name, contents)
        except FileExistsError:
            # A concurrent writer may have supplied the asset after our check.
            if not vault_file_exists(vault, name):
                raise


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
    try:
        paths = resolve_runtime_paths()
        if tools_root is not None:
            validate_tools_root(tools_root, state_root=paths.state_root, vault_root=paths.vault_root)
        _preflight(paths)
        paths.state_root.mkdir(parents=True, exist_ok=True)

        with lock_directory(paths.state_root) as state_lock:
            # A competing init may have bound the state while we waited.
            paths = resolve_runtime_paths(state_lock=state_lock)
            validated_tools_root = None
            if tools_root is not None:
                validated_tools_root = validate_tools_root(
                    tools_root, state_root=paths.state_root, vault_root=paths.vault_root
                )
            _preflight(paths)
            return _initialize_workspace(paths, tools_root=validated_tools_root)
    except (OSError, UnicodeError) as error:
        raise MemKBError("INIT_FAILED", f"Workspace initialization failed: {error}") from error


def _prepare_tools_root_update(paths: RuntimePaths, tools_root: Path) -> Optional[dict]:
    try:
        contents = regular_contents(paths.state_root / "config.json")
    except MemKBError as error:
        if error.code != "PATH_BOUNDARY_VIOLATION":
            raise
        raise MemKBError(error.code, "Workspace configuration path is unsafe") from None
    except OSError:
        raise MemKBError("INIT_FAILED", "Could not read workspace configuration") from None
    if contents is None:
        raise MemKBError("CONFIG_CONFLICT", "Workspace binding changed during initialization")
    try:
        data = json.loads(contents)
    except (ValueError, RecursionError):
        raise MemKBError("INVALID_CONFIG", "Invalid workspace configuration") from None
    if not isinstance(data, dict):
        raise MemKBError("INVALID_CONFIG", "Invalid workspace configuration")

    existing = data.get("tools_root")
    if existing is None:
        data["tools_root"] = str(tools_root)
        return data
    try:
        bound_root = validate_tools_root(existing, state_root=paths.state_root, vault_root=paths.vault_root)
    except MemKBError:
        raise MemKBError("CONFIG_CONFLICT", "Workspace already has an invalid tools_root configured") from None
    if not same_path(bound_root, tools_root):
        raise MemKBError("CONFIG_CONFLICT", "Workspace is already bound to a different tools_root")
    return None


def _initialize_workspace(paths: RuntimePaths, *, tools_root: Optional[Path] = None) -> WorkspaceConfig:
    config = paths.config
    config_update = None
    if config is not None and tools_root is not None:
        config_update = _prepare_tools_root_update(paths, tools_root)

    paths.vault_root.mkdir(parents=True, exist_ok=True)
    _init_git(paths.vault_root)
    _init_vault_files(paths.vault_root)
    if tools_root is None:
        return config if config is not None else publish_workspace_config(paths)
    if config is not None and config_update is None:
        return config

    try:
        if config is None:
            return publish_workspace_config(paths, tools_root=str(tools_root))
        atomic_replace_text(
            paths.state_root, "config.json", json.dumps(config_update, ensure_ascii=False, indent=2) + "\n"
        )
    except MemKBError as error:
        if error.code != "PATH_BOUNDARY_VIOLATION":
            raise
        raise MemKBError(error.code, "Workspace configuration path is unsafe") from None
    except (OSError, UnicodeError):
        raise MemKBError("INIT_FAILED", "Could not write workspace configuration") from None
    return replace(config, tools_root=config_update["tools_root"])


# Exact bytes from the published V1.0.0 skeleton (f44f201).
_ORIGINAL_ASSET_HASHES = {
    "INDEX.md": "137db1a12c640827d0df04874481e5d154e019a590be9a7eff2969790352c0d8",
    "_templates/concept.md": "eb907176f99a6c73c8b55b1673335d4155da4e95872ce90d872fb52a9d5174a3",
    "_templates/decision.md": "1d22049e326e915e421fb266c24646ff90500ed75e32ae15abd568952c16e188",
    "_templates/playbook.md": "a043fd7f21c072e05204123f1d247cd43e13c4a8bb5587f22464ccd72d10ad22",
    "_templates/research.md": "6810c5f2ed344aa4ea5eaa99be338bd4ccb808adb0f4d83bb8842f4db0b6be63",
    "治理看板.base": "607d624d7d466ab0e1ce319a5c48c48ec604a90e4f58457f453502b9704cd2ee",
}


@dataclass(frozen=True)
class InstallStep:
    action: str
    path: Path
    reason: str
    content: Optional[bytes] = None
    original: Optional[bytes] = None


@dataclass(frozen=True)
class InstallReport:
    steps: list
    trigram: dict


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
        return InstallStep("skip", path, "already matches")
    raise MemKBError("INSTALL_CONFLICT", f"Existing file conflicts with {reason}: {path}")


def _asset_steps(paths: RuntimePaths, upgrade: bool):
    vault = paths.vault_root
    for name in VAULT_ASSETS:
        asset = vault / name
        payload = (_VAULT_ASSETS_ROOT / name).read_bytes()
        previous = regular_contents(asset)
        if previous is None:
            yield InstallStep("create", asset, "initialize system asset")
        elif previous == payload:
            yield InstallStep("skip", asset, "current system asset")
        elif not upgrade:
            yield InstallStep("skip", asset, "preserve existing asset")
        else:
            digest = sha256(previous).hexdigest()
            if digest == _ORIGINAL_ASSET_HASHES.get(name):
                directory = paths.state_root / "backups/template-assets"
                _require_real_directories(paths.state_root, directory)
                backup = directory / f"{digest}-{asset.name}"
                yield _copy_step(backup, previous, "backup of original system asset")
                yield InstallStep("replace", asset, "upgrade backed-up system asset", payload, previous)
            else:
                version = TEMPLATE_VERSION
                current_digest = sha256(payload).hexdigest()[:12]
                reference = asset.with_name(f"{asset.stem}.memkb-{version}-{current_digest}{asset.suffix}")
                yield InstallStep("skip", asset, "preserve customized or unrecognized asset")
                yield _copy_step(reference, payload, "reference for customized asset")


def _install_plan(paths: RuntimePaths, home: Path, upgrade: bool) -> list:
    _preflight(paths)
    if sys.version_info < (3, 9) or shutil.which("git") is None:
        raise MemKBError("INSTALL_PREREQUISITE", "Installing memKB requires Python 3.9 or later and Git")
    entry, skill = install_targets(home)
    for path in (entry, skill):
        _require_real_directories(home, path.parent)
        if any(_overlap(root, path) for root in (paths.state_root, paths.vault_root)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Workspace overlaps install target: {path}")
        if any(_overlap(config, path) for config in protected_host_paths()):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Install target overlaps host configuration: {path}")

    steps = [_link_step(entry), _copy_step(skill, SKILL_SOURCE.read_bytes(), "bundled memory-kb Skill")]
    directories = (
        paths.state_root, paths.vault_root,
        *(paths.vault_root / name for name in _VAULT_DIRS),
    )
    for directory in directories:
        steps.append(InstallStep("skip" if directory.exists() else "create", directory, "workspace directory"))
    git = paths.vault_root / ".git"
    steps.append(InstallStep("skip" if has_valid_git_repository(paths.vault_root) else "create", git, "local Vault Git"))
    for name in (".gitignore", *_VAULT_MARKERS):
        exists = vault_file_exists(paths.vault_root, name)
        steps.append(InstallStep("skip" if exists else "create", paths.vault_root / name, "Vault marker"))
    steps.extend(_asset_steps(paths, upgrade))
    config_path = paths.state_root / "config.json"
    if paths.config is None:
        steps.append(InstallStep("create", config_path, "bind state to Vault"))
    elif upgrade and paths.config.template_version != TEMPLATE_VERSION:
        previous = regular_contents(config_path)
        if previous is None:
            raise MemKBError("INSTALL_CONFLICT", f"Workspace binding changed: {config_path}")
        contents = json.loads(previous)
        contents.update(
            template_version=TEMPLATE_VERSION,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        payload = (json.dumps(contents, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        steps.append(InstallStep("replace", config_path, "record template delivery version", payload, previous))
    else:
        steps.append(InstallStep("skip", config_path, "preserve workspace binding"))
    return steps


def _apply_install_step(paths: RuntimePaths, home: Path, step: InstallStep) -> None:
    if step.action == "link":
        with ensure_private_directory(home, step.path.parent) as parent:
            try:
                os.symlink(COMMAND_SOURCE, step.path.name, dir_fd=parent)
            except FileExistsError:
                _link_step(step.path)
        return
    if step.content is None:
        return
    root = next(directory for directory in (paths.state_root, paths.vault_root, home) if directory in step.path.parents)
    _require_real_directories(root, step.path.parent)
    name = str(step.path.relative_to(root))
    contents = step.content.decode("utf-8")
    if step.action == "create":
        with ensure_private_directory(root, step.path.parent):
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


def install_workspace(*, dry_run=False, upgrade_templates=False) -> InstallReport:
    """Preview or perform the same preflighted installation."""
    try:
        paths = resolve_runtime_paths()
        home = home_path()
        trigram = run_checked(_check_trigram)
        steps = _install_plan(paths, home, upgrade_templates)
        if dry_run:
            return InstallReport(steps, trigram)
        try:
            paths.state_root.mkdir(parents=True)
            created_state = True
        except FileExistsError:
            created_state = False
        with lock_directory(paths.state_root) as descriptor:
            paths = resolve_runtime_paths(state_lock=descriptor)
            steps = _install_plan(paths, home, upgrade_templates)
            if created_state:
                steps = [
                    InstallStep("create", step.path, step.reason) if step.path == paths.state_root else step
                    for step in steps
                ]
            _initialize_workspace(paths)
            for step in steps:
                _apply_install_step(paths, home, step)
        return InstallReport(steps, trigram)
    except (OSError, RuntimeError, ValueError) as error:
        raise MemKBError("INSTALL_FAILED", f"Installation failed: {error}") from error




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
