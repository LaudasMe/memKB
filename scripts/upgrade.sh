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
  --tools-root <abs_path>  Bind optional external tools_root via `memkb init --tools-root`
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
BACKUP_DIR="$HOME/.memkb/backups"

# Rollback mode
if [ -n "$ROLLBACK_VER" ]; then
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

TARGET_DIR="$VERSIONS_DIR/$VER"
STAGING_DIR=""
cleanup() {
    if [ -n "$STAGING_DIR" ] && [ -d "$STAGING_DIR" ]; then
        rm -rf -- "$STAGING_DIR"
    fi
}
trap cleanup EXIT INT TERM

if [ "$DRY_RUN" -eq 1 ]; then
    if [ -d "$TARGET_DIR" ]; then
        printf '[dry-run] skip   %s (already extracted)\n' "$TARGET_DIR"
    else
        printf '[dry-run] unpack %s -> %s\n' "$TARBALL_ABS" "$TARGET_DIR"
    fi
    printf '[dry-run] link   %s -> %s/bin/memkb\n' "$BIN_LINK" "$TARGET_DIR"
    if [ ! -f "$SKILL_DST" ]; then
        printf '[dry-run] skill  create %s (missing)\n' "$SKILL_DST"
    elif [ "$SYNC_SKILL" -eq 1 ]; then
        printf '[dry-run] skill  backup and sync %s (if changed)\n' "$SKILL_DST"
    else
        printf '[dry-run] skill  preserve %s (pass --sync-skill to back up & update)\n' "$SKILL_DST"
    fi
    if [ -n "$TOOLS_ROOT" ]; then
        printf '[dry-run] init   %s init --tools-root %s\n' "$BIN_LINK" "$TOOLS_ROOT"
    fi
    printf '[dry-run] check  %s doctor\n' "$BIN_LINK"
    exit 0
fi

# 1. Extract into staging and verify version before moving into place
if [ -d "$TARGET_DIR" ]; then
    [ -x "$TARGET_DIR/bin/memkb" ] || die "existing directory is incomplete: $TARGET_DIR"
    printf 'skip   %s (already extracted)\n' "$TARGET_DIR"
else
    mkdir -p -- "$VERSIONS_DIR"
    STAGING_DIR="$VERSIONS_DIR/.${VER}.$$.staging"
    mkdir -p -- "$STAGING_DIR"
    tar -xzf "$TARBALL_ABS" --strip-components=1 -C "$STAGING_DIR"
    [ -f "$STAGING_DIR/bin/memkb" ] || die "archive is missing bin/memkb"
    chmod +x "$STAGING_DIR/bin/memkb"
    if [ -f "$STAGING_DIR/scripts/install.sh" ]; then
        chmod +x "$STAGING_DIR/scripts/install.sh"
    fi
    if [ -f "$STAGING_DIR/scripts/upgrade.sh" ]; then
        chmod +x "$STAGING_DIR/scripts/upgrade.sh"
    fi
    PKG_VER="$(python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import memkb; print(memkb.__version__)' "$STAGING_DIR")" \
        || die "failed to import memkb from extracted archive"
    printf 'unpack %s -> %s (version %s)\n' "$TAR_NAME" "$TARGET_DIR" "$PKG_VER"
    mv -- "$STAGING_DIR" "$TARGET_DIR"
    STAGING_DIR=""
fi

# 2. Switch command symlink atomically
atomic_link "$TARGET_DIR/bin/memkb" "$BIN_LINK"
printf 'link   %s -> %s/bin/memkb\n' "$BIN_LINK" "$TARGET_DIR"

# 3. Handle Skill safely (never silently overwrite customized Skill)
NEW_SKILL="$TARGET_DIR/assets/skill/memory-kb/SKILL.md"
if [ -f "$NEW_SKILL" ]; then
    if [ ! -f "$SKILL_DST" ]; then
        atomic_copy_skill "$NEW_SKILL" "$SKILL_DST"
        printf 'skill  created %s\n' "$SKILL_DST"
    elif cmp -s -- "$SKILL_DST" "$NEW_SKILL"; then
        printf 'skill  up-to-date %s\n' "$SKILL_DST"
    elif [ "$SYNC_SKILL" -eq 1 ]; then
        mkdir -p -- "$BACKUP_DIR"
        STAMP="$(date +%Y%m%d-%H%M%S)"
        BAK="$BACKUP_DIR/SKILL.md.pre-${VER}-${STAMP}.bak"
        cp -p -- "$SKILL_DST" "$BAK"
        atomic_copy_skill "$NEW_SKILL" "$SKILL_DST"
        printf 'skill  synced %s (backup: %s)\n' "$SKILL_DST" "$BAK"
    else
        printf 'skill  preserved %s (differs from %s; rerun with --sync-skill or merge manually)\n' "$SKILL_DST" "$VER"
    fi
fi

# 4. Optional tools_root binding
if [ -n "$TOOLS_ROOT" ]; then
    "$BIN_LINK" init --tools-root "$TOOLS_ROOT"
fi

# 5. Read-only health check
"$BIN_LINK" doctor
printf '\nUpgrade complete. Restart running memkb MCP hosts (Codex / Antigravity / DSH).\n'
