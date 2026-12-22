#!/bin/sh
set -eu

if ! command -v python3 >/dev/null 2>&1 || ! python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    printf '%s\n' 'INSTALL_PREREQUISITE: Installing memKB requires Python 3.9 or later' >&2
    exit 1
fi

cd -P -- "${0%/*}/.."
exec python3 -I -B ./bin/memkb install "$@"
