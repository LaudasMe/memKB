#!/bin/sh
set -eu

usage() {
    cat <<'EOF'
Usage:
  scripts/upgrade.sh <memkb-vX.Y.Z.tar.gz> [options]
  scripts/upgrade.sh --rollback <vX.Y.Z> [--restore-skill <backup>] [--dry-run]

Options:
  --dry-run                Preview upgrade/rollback actions without writing files
  --sync-skill             Back up and replace ~/.agents/skills/memory-kb/SKILL.md
  --adopt-existing-cases <absolute_vault_path>
                           Include all of 60-cases/ and its subdirectories
  --tools-root <abs_path>  Bind optional external tools_root during upgrade
  --rollback <vX.Y.Z>      Switch ~/.local/bin/memkb back to an existing version dir
  --restore-skill <file>   With --rollback, restore SKILL.md from a backup file
  -h, --help               Show this help message
EOF
}

die() {
    printf 'UPGRADE_ERROR: %s\n' "$1" >&2
    exit 1
}

verify_python() {
    if ! command -v python3 >/dev/null 2>&1 || ! python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
        die "memKB requires Python 3.9 or later"
    fi
}

verify_checksum() {
    tarball_path="$1"
    sha_file="${tarball_path}.sha256"
    if [ ! -f "$sha_file" ]; then
        printf 'WARN: checksum file not found (%s); skipping SHA-256 verification\n' "$sha_file"
        return 0
    fi
    tar_dir="$(dirname -- "$tarball_path")"
    if command -v shasum >/dev/null 2>&1; then
        (cd -- "$tar_dir" && shasum -a 256 -c "$(basename -- "$sha_file")") || die "SHA-256 checksum mismatch"
    elif command -v sha256sum >/dev/null 2>&1; then
        (cd -- "$tar_dir" && sha256sum -c "$(basename -- "$sha_file")") || die "SHA-256 checksum mismatch"
    else
        die "neither shasum nor sha256sum is available to verify $sha_file"
    fi
}

atomic_link() {
    target="$1"
    link_path="$2"
    link_dir="$(dirname -- "$link_path")"
    mkdir -p -- "$link_dir"
    tmp_link="$link_dir/.memkb.$$.tmp"
    rm -f -- "$tmp_link"
    ln -s -- "$target" "$tmp_link"
    mv -f -- "$tmp_link" "$link_path"
}

atomic_copy_skill() {
    src="$1"
    dst="$2"
    dst_dir="$(dirname -- "$dst")"
    mkdir -p -- "$dst_dir"
    tmp_skill="$dst_dir/.SKILL.md.$$.tmp"
    rm -f -- "$tmp_skill"
    cp -- "$src" "$tmp_skill"
    chmod 600 "$tmp_skill"
    mv -f -- "$tmp_skill" "$dst"
}

DRY_RUN=0
SYNC_SKILL=0
ADOPT=""
TOOLS_ROOT=""
ROLLBACK_VER=""
RESTORE_SKILL=""
TARBALL=""

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            ;;
        --sync-skill)
            SYNC_SKILL=1
            ;;
        --adopt-existing-cases)
            [ $# -ge 2 ] && [ -n "$2" ] || die "--adopt-existing-cases requires an absolute Vault path"
            ADOPT="$2"
            shift
            ;;
        --tools-root)
            [ $# -ge 2 ] || die "--tools-root requires a path"
            TOOLS_ROOT="$2"
            shift
            ;;
        --rollback)
            [ $# -ge 2 ] || die "--rollback requires a version name (e.g. v1.1.0)"
            ROLLBACK_VER="$2"
            shift
            ;;
        --restore-skill)
            [ $# -ge 2 ] || die "--restore-skill requires a backup file path"
            RESTORE_SKILL="$2"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --*)
            die "unknown option: $1"
            ;;
        *)
            [ -z "$TARBALL" ] || die "unexpected extra argument: $1"
            TARBALL="$1"
            ;;
    esac
    shift
done

verify_python

VERSIONS_DIR="$HOME/.local/share/memkb/versions"
BIN_LINK="$HOME/.local/bin/memkb"
SKILL_DST="$HOME/.agents/skills/memory-kb/SKILL.md"

# Rollback mode
if [ -n "$ROLLBACK_VER" ]; then
    [ -z "$ADOPT" ] || die "--rollback cannot adopt cases"
    [ -z "$TARBALL" ] || die "--rollback cannot be combined with a tarball path"
    case "$ROLLBACK_VER" in
        */*|"."|".."|"") die "invalid rollback version: $ROLLBACK_VER" ;;
    esac
    PREV_BIN="$VERSIONS_DIR/$ROLLBACK_VER/bin/memkb"
    [ -x "$PREV_BIN" ] || die "rollback target not found or not executable: $PREV_BIN"
    if [ -n "$RESTORE_SKILL" ] && [ ! -f "$RESTORE_SKILL" ]; then
        die "backup Skill file not found: $RESTORE_SKILL"
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] link   %s -> %s\n' "$BIN_LINK" "$PREV_BIN"
        if [ -n "$RESTORE_SKILL" ]; then
            printf '[dry-run] skill  restore %s <- %s\n' "$SKILL_DST" "$RESTORE_SKILL"
        fi
        printf '[dry-run] check  %s doctor\n' "$BIN_LINK"
        exit 0
    fi

    atomic_link "$PREV_BIN" "$BIN_LINK"
    printf 'link   %s -> %s\n' "$BIN_LINK" "$PREV_BIN"
    if [ -n "$RESTORE_SKILL" ]; then
        atomic_copy_skill "$RESTORE_SKILL" "$SKILL_DST"
        printf 'skill  restored %s <- %s\n' "$SKILL_DST" "$RESTORE_SKILL"
    fi
    "$BIN_LINK" doctor
    printf '\nRollback complete. Restart running memkb MCP hosts (Codex / Antigravity / DSH).\n'
    exit 0
fi

# Upgrade mode
[ -n "$TARBALL" ] || { usage >&2; exit 1; }
[ -z "$RESTORE_SKILL" ] || die "--restore-skill is only valid with --rollback"
[ -f "$TARBALL" ] || die "tarball not found: $TARBALL"

TARBALL_ABS="$(python3 -I -B -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$TARBALL")"
TAR_NAME="$(basename -- "$TARBALL_ABS")"
case "$TAR_NAME" in
    memkb-*.tar.gz)
        VER="${TAR_NAME#memkb-}"
        VER="${VER%.tar.gz}"
        ;;
    *.tar.gz)
        VER="${TAR_NAME%.tar.gz}"
        ;;
    *)
        die "expected a .tar.gz archive: $TAR_NAME"
        ;;
esac
case "$VER" in
    */*|"."|".."|"") die "invalid version derived from archive name: $VER" ;;
esac

verify_checksum "$TARBALL_ABS"

# Run the package's own core, even for a preview. Never call the old installed
# command to decide which Vault resources can be delivered.
python3 -I -B - "$TARBALL_ABS" "$VER" "$DRY_RUN" "$SYNC_SKILL" "$TOOLS_ROOT" "$ADOPT" <<'PY'
import json
import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

archive, version, dry, sync, tools, adopt = sys.argv[1:]
preview = dry == "1"
home = Path.home().resolve()
versions = home / ".local/share/memkb/versions"
target = versions / version


def extract(staging):
    with tarfile.open(archive, "r:gz") as package:
        for entry in package:
            path = Path(entry.name)
            if path.is_absolute() or ".." in path.parts or not (entry.isfile() or entry.isdir()):
                raise ValueError(f"Unsafe release entry: {entry.name}")
            if len(path.parts) < 2:
                if entry.isdir():
                    continue
                raise ValueError(f"Missing release directory: {entry.name}")
            item = staging.joinpath(*path.parts[1:])
            if entry.isdir():
                item.mkdir(parents=True, exist_ok=True)
            else:
                item.parent.mkdir(parents=True, exist_ok=True)
                with package.extractfile(entry) as source, item.open("xb") as destination:
                    shutil.copyfileobj(source, destination)
                item.chmod(0o755 if entry.mode & 0o111 else 0o644)
    (staging / "bin/memkb").chmod(0o755)


def install(staging):
    sys.path.insert(0, str(staging))
    import memkb
    if version != f"v{memkb.__version__}" or memkb.__version__ != "1.4.0":
        raise ValueError(f"Expected the v1.4.0 release, got {version} ({memkb.__version__})")
    from memkb import ops, runtime
    try:
        paths = runtime.resolve_runtime_paths()
        for root in (paths.state_root, paths.vault_root):
            if runtime.paths_overlap(root, target):
                raise runtime.MemKBError("PATH_BOUNDARY_VIOLATION", f"Release overlaps workspace: {target}")
        parent = home
        for part in target.relative_to(home).parts:
            parent = parent / part
            ops.check_real_directory(parent)
        if target.exists():
            command = target / "bin/memkb"
            if not os.access(command, os.X_OK):
                raise ValueError(f"Restore the missing or non-executable release command: {command}")
            # Never silently combine different packages published under the same name.
            for item in staging.rglob("*"):
                relative = item.relative_to(staging)
                existing = target / relative
                if item.is_dir():
                    ops.check_real_directory(existing)
                elif ops.regular_contents(existing) != item.read_bytes():
                    raise ValueError(f"Existing release differs from archive: {existing}")
            print(f"skip    {target} (already extracted)")
        else:
            print(f"unpack  {archive} -> {target}")
            if not preview:
                with ops.ensure_private_directory(home, versions):
                    with tempfile.TemporaryDirectory(dir=versions) as parent:
                        incoming = Path(parent) / version
                        shutil.copytree(staging, incoming)
                        incoming.rename(target)
        report = ops.install_workspace(
            dry_run=preview, upgrade_templates=True, adopt_existing_cases=adopt or None,
            sync_skill=sync == "1", tools_root=tools or None, release_entry=target / "bin/memkb",
        )
        for step in report.steps:
            print(f"{step.action:7} {step.path} ({step.reason})")
    except runtime.MemKBError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        if error.details:
            print(json.dumps(error.details, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


try:
    with tempfile.TemporaryDirectory(prefix="memkb-release-", dir="/tmp") as directory:
        staging = Path(directory)
        extract(staging)
        install(staging)
except (OSError, ValueError, tarfile.TarError, ImportError) as error:
    raise SystemExit(f"UPGRADE_ERROR: {error}")
PY

if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] check  %s doctor\n' "$BIN_LINK"
    exit 0
fi
"$BIN_LINK" doctor
printf '\nUpgrade complete. Restart running memkb MCP hosts (Codex / Antigravity / DSH).\n'
