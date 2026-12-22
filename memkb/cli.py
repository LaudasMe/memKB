"""Parse memKB commands and route them to their implementations."""

import argparse
import sys
from typing import Optional, Sequence

from . import ops
from .runtime import MemKBError


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="memkb")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialize the local state and Vault")
    parser.parse_args(argv)

    try:
        config = ops.init_workspace()
    except MemKBError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    print(f"Vault ready: {config.vault_path} ({config.vault_id})")
    return 0
