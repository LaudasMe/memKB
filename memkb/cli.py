"""Parse memKB commands and route them to their implementations."""

import argparse
import json
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Optional, Sequence

from . import contracts, kb_store, ops, ops_doctor, ops_hosts, ops_recovery, stats_report
from .runtime import MemKBError, resolve_runtime_paths

_MAX_ARGUMENT_BYTES = 4 * 1024 * 1024


class _ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        super().error(f"INVALID_ARGUMENT: {message}")


def _add_business_commands(commands):
    for domain in ("pref", "candidate", "kb"):
        group = commands.add_parser(domain, help=f"run a {domain} tool")
        subcommands = group.add_subparsers(required=True)
        for tool in contracts.TOOLS.values():
            if tool.domain != domain:
                continue
            command = subcommands.add_parser(
                tool.command, help=tool.description, description=tool.description,
            )
            command.set_defaults(tool=tool.name)
            command.add_argument(
                "--arguments-json", metavar="FILE", default=argparse.SUPPRESS,
                help="read one UTF-8 JSON object (up to 4 MiB) from a file or '-' for stdin",
            )
            for name, schema in tool.parameters.items():
                options = {"default": argparse.SUPPRESS, "help": schema["description"]}
                if domain == "kb" and "enum" in schema:
                    options["help"] += " Choices: " + ", ".join(schema["enum"]) + "."
                if name in tool.required:
                    options["help"] += " Required."
                kind = schema["type"]
                if kind == "integer":
                    options["type"] = int
                elif kind == "boolean":
                    options["action"] = argparse.BooleanOptionalAction
                elif kind == "array":
                    options.update(action="extend", nargs="*")
                command.add_argument("--" + name.replace("_", "-"), **options)


def _read_arguments(source):
    try:
        with (nullcontext(sys.stdin.buffer) if source == "-" else open(source, "rb")) as stream:
            raw = stream.read(_MAX_ARGUMENT_BYTES + 1)
        if len(raw) > _MAX_ARGUMENT_BYTES:
            raise MemKBError("INVALID_ARGUMENT", "JSON arguments exceed the 4 MiB limit")
        arguments = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise MemKBError("INVALID_ARGUMENT", f"Cannot read JSON arguments: {error}") from error
    if not isinstance(arguments, dict):
        raise MemKBError("INVALID_ARGUMENT", "JSON arguments must be an object")
    return arguments


def _positive_integer(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def main(argv: Optional[Sequence[str]] = None, *, as_of_utc: Optional[datetime] = None) -> int:
    parser = _ArgumentParser(prog="memkb")
    commands = parser.add_subparsers(dest="command", required=True)
    init_parser = commands.add_parser("init", help="initialize the local state and Vault")
    init_parser.add_argument(
        "--tools-root", default=None, metavar="DIR",
        help="optional absolute path to a controlled external tools root directory",
    )
    commands.add_parser("print-config", help="print copyable MCP settings for the three hosts")
    doctor = commands.add_parser("doctor", help="inspect local and host health without writes")
    doctor.add_argument("--dsh-config", metavar="FILE", help="inspect an explicit DSH profile or overlay")
    stats = commands.add_parser("stats", help="inspect knowledge read statistics without writes")
    stats.add_argument("--window", choices=stats_report.WINDOW_DAYS, default="30d", help="active ranking window")
    stats.add_argument("--type", dest="doc_type", choices=stats_report.DOC_TYPES, help="filter by document type")
    stats.add_argument("--top", type=_positive_integer, default=20, metavar="N", help="limit active ranking rows")
    stats.add_argument("--json", action="store_true", help="print the statistics as JSON")
    install = commands.add_parser("install", help="install the checkout, workspace assets and Skill")
    install.add_argument("--dry-run", action="store_true", help="preview files without writing")
    install.add_argument("--upgrade-templates", action="store_true", help="upgrade backed-up original assets")
    install.add_argument(
        "--adopt-existing-cases", metavar="ABSOLUTE_VAULT",
        help="with --upgrade-templates, include the entire existing 60-cases directory and subdirectories",
    )
    install.add_argument("--sync-skill", action="store_true", help="back up and replace a different memory-kb Skill")
    commands.add_parser("mcp", help="serve the MCP stdio interface")
    backup = commands.add_parser("backup", help="save online snapshots of the two persistent databases")
    backup.add_argument("--out", required=True, metavar="DIR")
    restore = commands.add_parser("restore", help=f"restore both persistent databases. {ops_recovery.RESTORE_WARNING}")
    restore.add_argument("--from", dest="source", required=True, metavar="FILE")
    restore.add_argument("--confirm", action="store_true")
    purge = commands.add_parser("purge-pref", help=f"permanently clear one preference. {ops_recovery.PURGE_BACKUP_WARNING}")
    purge.add_argument("--pref-id", required=True, metavar="ID")
    purge.add_argument("--confirm", action="store_true")
    commands.add_parser("reindex", help="rebuild the derived knowledge index from the Vault")
    commands.add_parser("vault-snapshot", help="explicitly commit the current Vault to its local Git repository")
    _add_business_commands(commands)
    arguments = vars(parser.parse_args(argv))
    command = arguments.pop("command")
    if command == "mcp":
        from . import mcp_server

        return mcp_server.serve()

    try:
        if command == "init":
            config = ops.init_workspace(tools_root=arguments["tools_root"])
            print(f"Vault ready: {config.vault_path} ({config.vault_id})")
            if config.template_version != ops.TEMPLATE_VERSION:
                print("Cases remain disabled. Preview with install --dry-run --upgrade-templates.")
            print(ops_hosts.print_config())
        elif command == "print-config":
            print(ops_hosts.print_config())
        elif command == "doctor":
            print(json.dumps(ops_doctor.doctor(dsh_config=arguments["dsh_config"]), indent=2, ensure_ascii=False))
        elif command == "stats":
            report = stats_report.build_report(
                resolve_runtime_paths(),
                as_of_utc=as_of_utc if as_of_utc is not None else datetime.now(timezone.utc),
                window=arguments["window"],
                doc_type=arguments["doc_type"],
            )
            report["active_ranking"] = report["active_ranking"][:arguments["top"]]
            if arguments["json"]:
                print(json.dumps(report, ensure_ascii=True))
            else:
                print(stats_report.format_text(report))
        elif command == "install":
            report = ops.install_workspace(**arguments)
            if report.trigram["status"] == "ready":
                print("SQLite FTS5 trigram: available")
            else:
                print(f"SQLite FTS5 trigram: unavailable ({report.trigram['message']})")
                print("Preference tools remain available. Knowledge tools require SQLite with FTS5 trigram.")
            for step in report.steps:
                print(f"{step.action:7} {step.path} ({step.reason})")
            if not arguments["dry_run"]:
                print(ops_hosts.print_config())
                print(json.dumps(ops_doctor.doctor(), indent=2, ensure_ascii=False))
        elif command in ("backup", "restore", "purge-pref", "reindex", "vault-snapshot"):
            operation = {
                "backup": ops_recovery.backup, "restore": ops_recovery.restore, "reindex": kb_store.reindex,
                "vault-snapshot": ops.vault_snapshot, "purge-pref": ops_recovery.purge_pref,
            }[command]
            if command == "restore" and arguments["confirm"]:
                print(ops_recovery.RESTORE_WARNING, file=sys.stderr)
            result = operation(**arguments)
            print(json.dumps(result, ensure_ascii=False))
            if command == "purge-pref" and result["status"] == "maintenance_pending":
                return 1
        else:
            tool = arguments.pop("tool")
            source = arguments.pop("arguments_json", None)
            if source is not None:
                if arguments:
                    raise MemKBError("INVALID_ARGUMENT", "--arguments-json cannot be combined with tool flags")
                arguments = _read_arguments(source)
            client = "cli" if tool == "kb_read" else "unknown"
            print(json.dumps(contracts.dispatch(tool, arguments, client=client)))
    except MemKBError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        if error.details:
            print(json.dumps(error.details), file=sys.stderr)
        return 1
    return 0
