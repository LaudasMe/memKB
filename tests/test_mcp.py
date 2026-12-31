"""Real isolated MCP and CLI acceptance tests (AT-13 and AT-16)."""

import json
import os
import select
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing

from helpers import REPO, isolated_workspace, snapshot_paths
from test_v11 import COMPLIANT_BODIES

LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MODERN = "2026-07-28"
CASE_BODY = (
    "## 背景与目标\n缩短售后试点的分派时间。\n\n## 具体做法\n预分派后人工复查。\n\n"
    "## 结果与证据\n反馈更快，无耗时基线。\n\n## 经验与启示\n先采集基线。\n"
)
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_KEY = "io.modelcontextprotocol/serverInfo"
TOOLS = {
    "pref_read", "pref_upsert_direct", "pref_revoke", "candidate_append", "candidate_list",
    "candidate_adjudicate", "kb_map", "kb_search", "kb_read", "kb_write_draft",
}
DRAFT = {
    "request_id": "draft-1", "title": "Synthetic test note", "doc_type": "concept",
    "summary": "Synthetic summary",
    "body_md": "## 定义\nSynthetic definition.\n\n## 使用场景\nSynthetic scenario.\n\n## 示例\nSynthetic example.\n",
    "tags": ["sample", "test"], "source_note": "Synthetic test fixture",
}
DIRECT = {
    "request_id": "pref-1", "statement": "Prefer synthetic examples", "source_client": "cli",
    "source_quote": "Please use synthetic examples",
}
_NO_FTS = """
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
real_connect = sqlite3.connect
class ConnectionWithoutFTS(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sql.lstrip().upper().startswith('CREATE VIRTUAL TABLE') and 'fts5(' in sql.lower():
            raise sqlite3.OperationalError('no such module: fts5')
        return super().execute(sql, parameters)
def connect(*args, **kwargs):
    return real_connect(*args, factory=ConnectionWithoutFTS, **kwargs)
sqlite3.connect = connect
from memkb.cli import main
raise SystemExit(main(['mcp']))
"""


def request(request_id, method, params=None, *, version=None):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None or version is not None:
        message["params"] = {**(params or {})}
    if version is not None:
        message["params"]["_meta"] = {VERSION_KEY: version, CLIENT_KEY: {}}
    return message


def initialize(version):
    return request("init", "initialize", {
        "protocolVersion": version, "capabilities": {},
        "clientInfo": {"name": "isolated-test", "version": "1"},
    })


def call(request_id, name, arguments=None, *, version=MODERN):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return request(request_id, "tools/call", params, version=version)


def wire(message):
    return message if isinstance(message, bytes) else json.dumps(message).encode("utf-8") + b"\n"


class MCPAcceptance(unittest.TestCase):
    def setUp(self):
        isolated = isolated_workspace()
        self.workspace = isolated.__enter__()
        self.addCleanup(isolated.__exit__, None, None, None)
        self.entry = str(self.workspace.entry)
        self.external_before = snapshot_paths(*self.workspace.external_paths)
        self.addCleanup(self.assert_external_paths_unchanged)

    def assert_external_paths_unchanged(self):
        self.assertEqual(self.external_before, snapshot_paths(*self.workspace.external_paths))

    def init_workspace(self):
        result = self.workspace.init()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Vault ready:", result.stdout)

    def exchange(self, *messages, command=None, success=True):
        completed = subprocess.run(
            command or [self.entry, "mcp"], input=b"".join(map(wire, messages)),
            capture_output=True, cwd=self.workspace.working_directory, env=self.workspace.env, timeout=25,
        )
        if not success:
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(completed.stdout, b"")
            return completed.stderr.decode("utf-8")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, b"")
        return [json.loads(line) for line in completed.stdout.splitlines()]

    def payload(self, response, error=None):
        self.assertIn("result", response, response)
        result = response["result"]
        payload = json.loads(result["content"][0]["text"])
        self.assertIs(result["isError"], error is not None, response)
        if "structuredContent" in result:
            self.assertEqual(payload, result["structuredContent"])
        if error is not None:
            self.assertEqual(payload["code"], error)
        return payload

    def send_request(self, process, message):
        process.stdin.write(wire(message))
        process.stdin.flush()
        self.assertTrue(select.select([process.stdout], [], [], 10)[0], "Timed out waiting for an MCP response")
        return json.loads(process.stdout.readline())

    def cli(self, domain, command, **arguments):
        args = [self.entry, domain, command]
        for name, value in arguments.items():
            flag = "--" + name.replace("_", "-")
            if type(value) is bool:
                args.append(flag if value else "--no-" + flag[2:])
            else:
                args.append(flag)
                args.extend(value if isinstance(value, list) else [str(value)])
        completed = self.workspace.run(args)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")
        return json.loads(completed.stdout)

    def kb_json(self, command, arguments, *, error=None):
        completed = subprocess.run(
            [self.entry, "kb", command, "--arguments-json", "-"],
            input=json.dumps(arguments), capture_output=True, text=True, timeout=15,
            cwd=self.workspace.working_directory, env=self.workspace.env,
        )
        if error:
            self.assertEqual(completed.returncode, 1, completed)
            self.assertTrue(completed.stderr.startswith(error + ":"), completed.stderr)
            return json.loads(completed.stderr.splitlines()[-1])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def kb_mcp(self, command, arguments, *, error=None):
        response, = self.exchange(call("one", "kb_" + command.replace("-", "_"), arguments))
        return self.payload(response, error)

    def test_at_case_01_help_mcp_and_empty_map(self):
        self.init_workspace()
        listed, = self.exchange(request("list", "tools/list", version=MODERN))
        tools = {row["name"]: row["inputSchema"]["properties"] for row in listed["result"]["tools"]}
        self.assertEqual(TOOLS, set(tools))
        types = ["research", "decision", "playbook", "concept", "kit", "case"]
        for tool in ("kb_write_draft", "kb_search"):
            self.assertEqual(types, tools[tool]["doc_type"]["enum"])
        modes = ["auto", "explicit", "reference"]
        self.assertEqual(modes, tools["kb_write_draft"]["invocation_mode"]["enum"])
        self.assertNotIn("default", tools["kb_write_draft"]["invocation_mode"])
        for tool in ("kb_map", "kb_search"):
            self.assertIs(False, tools[tool]["include_explicit"]["default"])
        self.assertNotIn("include_explicit", tools["kb_read"])
        self.assertEqual({"include_drafts", "include_explicit", "max_recent_per_type"}, set(tools["kb_map"]))
        for command, terms in (
            ("write-draft", [*types, *modes, "--invocation-mode", "retry_with_new_request_id"]),
            ("search", [*types, "--include-explicit", "--no-include-explicit"]),
            ("map", ["--include-explicit", "--no-include-explicit"]),
        ):
            result = self.workspace.run([self.entry, "kb", command, "--help"])
            self.assertEqual(0, result.returncode, result.stderr)
            for term in terms:
                self.assertIn(term, result.stdout)
        empty = self.kb_mcp("map", {})
        self.assertEqual(self.cli("kb", "map"), empty)
        self.assertEqual(set(types), set(empty["types"]))
        self.assertEqual({"verified_count": 0, "unmarked_formal_count": 0, "recent": []}, empty["types"]["case"])
        for kind in types:
            template = (self.workspace.vault / "_templates" / (kind + ".md")).read_text(encoding="utf-8")
            self.assertNotIn("invocation_mode:", template)
        self.assertEqual(["## 背景与目标", "## 具体做法", "## 结果与证据", "## 经验与启示"],
                         [line for line in template.splitlines() if line.startswith("## ")])

    def test_at_mode_01_six_types_three_modes_two_writers_and_defaults(self):
        self.init_workspace()
        (self.workspace.vault / "_assets/kits/fixture.md").write_text("Fixture", encoding="utf-8")
        identifiers = set()
        for kind, body in {**COMPLIANT_BODIES, "case": CASE_BODY}.items():
            for mode in ("auto", "reference", "explicit", None):
                for writer in (("cli", "mcp") if mode else ("json",)):
                    with self.subTest(kind=kind, mode=mode, writer=writer):
                        key = f"mode-{kind}-{mode}-{writer}"
                        args = dict(DRAFT, request_id=key, doc_type=kind, title=key, body_md=body)
                        if mode:
                            args["invocation_mode"] = mode
                        if kind == "kit":
                            args["template_files"] = ["_assets/kits/fixture.md"]
                        if writer == "cli":
                            receipt = self.cli("kb", "write-draft", **args)
                        elif writer == "json":
                            receipt = self.kb_json("write-draft", args)
                        else:
                            receipt = self.kb_mcp("write-draft", args)
                        self.assertTrue(receipt["saved"] and receipt["indexed"])
                        identifiers.add(receipt["note_id"])
                        raw = (self.workspace.vault / receipt["rel_path"]).read_text(encoding="utf-8")
                        header = raw.split("\n---\n", 1)[0]
                        if mode:
                            self.assertRegex(header, rf'(?m)^invocation_mode: "?{mode}"?$')
                        else:
                            self.assertNotIn("invocation_mode:", header)
                        read = {"target": receipt["note_id"], "allow_draft": True}
                        actual = self.kb_json("read", read) if writer == "mcp" else self.kb_mcp("read", read)
                        self.assertEqual((kind, "draft", mode or "auto", key, body), (
                            actual["doc_type"], actual["effective_status"], actual["invocation_mode"],
                            actual["title"], actual["body_md"],
                        ))
                        if kind == "kit":
                            self.assertTrue(actual["resolved_assets"][0]["exists"])
                        if kind == "case":
                            query = dict(query=key, include_drafts=True, include_explicit=True)
                            results = (self.kb_json if writer == "mcp" else self.kb_mcp)("search", query)
                            self.assertEqual([receipt["note_id"]], [r["target"] for r in results["results"]])
        self.assertEqual(42, len(identifiers))
        self.assertEqual(42, len(list((self.workspace.vault / "00-inbox").glob("*.md"))))

    def test_at_mode_02_long_short_terms_cli_json_and_mcp(self):
        self.init_workspace()
        modes = {"E": "explicit", "R": "reference", "A": "auto", "U": "auto"}
        for day, key in enumerate("UARE", 1):
            mode = "" if key == "U" else f"invocation_mode: {modes[key]}\n"
            (self.workspace.vault / f"60-cases/{key}.md").write_text(
                f"---\nid: {key}\ntitle: 售后试点 {key}\ntags: [售后, 试点]\ntype: case\nstatus: verified\n"
                f"updated_at: 2026-12-0{day}\n{mode}---\n{CASE_BODY}", encoding="utf-8",
            )
        for value in (None, False, True):
            expected = list("ERAU" if value else "RAU")
            for query in ("售后", "售后试点", None):
                args = {} if value is None else {"include_explicit": value}
                command = "search" if query else "map"
                if query:
                    args["query"] = query
                actual = self.cli("kb", command, **args)
                self.assertEqual(actual, self.kb_json(command, args))
                self.assertEqual(actual, self.kb_mcp(command, args))
                if query:
                    items = actual["results"]
                else:
                    self.assertEqual(4, actual["types"]["case"]["verified_count"])
                    items = actual["types"]["case"]["recent"]
                self.assertEqual(expected, [row["target"] for row in items])
                self.assertEqual([modes[k] for k in expected], [row["invocation_mode"] for row in items])
                self.assertTrue(all(row["effective_status"] == "verified" and not row["anomalies"] for row in items))
        self.assertEqual("not_started", json.loads(self.workspace.run(["memkb", "stats", "--json"]).stdout)["status"])
        for command, args in (
            ("search", {"query": "售后", "include_explicit": "false"}),
            ("search", {"query": "售后", "limit": 51}),
            ("map", {"max_recent_per_type": 21}), ("map", {"include_explicit": "true"}),
            ("map", {"doc_type": "case"}), ("map", {"include_deprecated": True}),
            ("read", {"target": "E", "include_explicit": True}),
        ):
            details = self.kb_json(command, args, error="INVALID_ARGUMENT")
            self.assertEqual(details, self.kb_mcp(command, args, error="INVALID_ARGUMENT")["details"])

    def test_at_mode_04_invalid_draft_modes_do_not_claim_ids(self):
        self.init_workspace()
        self.kb_mcp("map", {})  # Start the MCP preference store before comparing draft state.
        for index, invalid in enumerate(("", None, "unknown", "Auto", " auto ", True, 0, ["auto"])):
            args = dict(DRAFT, request_id=f"invalid-{index}", invocation_mode=invalid)
            draft = self.workspace.state / "draft_state.sqlite"
            before = snapshot_paths(draft, self.workspace.vault)
            details = self.kb_json("write-draft", args, error="INVALID_ARGUMENT")
            self.assertEqual({"parameter": "invocation_mode"}, details)
            self.assertEqual(details, self.kb_mcp("write-draft", args, error="INVALID_ARGUMENT")["details"])
            self.assertEqual(before, snapshot_paths(draft, self.workspace.vault))
            args["invocation_mode"] = "reference"
            self.assertTrue(self.kb_mcp("write-draft", args)["saved"])

    def test_four_legacy_handshakes(self):
        for version in LEGACY:
            with self.subTest(version=version):
                ping, before, handshake, waiting, listed, read = self.exchange(
                    request("ping", "ping"), request("before", "tools/list"), initialize(version),
                    call("waiting", "pref_read", version=None), request(None, "notifications/initialized"),
                    request("listed", "tools/list"), call("read", "pref_read", version=None),
                )
                self.assertEqual(ping["result"], {})
                self.assertEqual(before["error"]["code"], -32602)
                self.assertEqual(waiting["error"]["code"], -32602)
                self.assertEqual(handshake["result"]["protocolVersion"], version)
                self.assertIn("tools", handshake["result"]["capabilities"])
                self.assertEqual({tool["name"] for tool in listed["result"]["tools"]}, TOOLS)
                for result in (handshake["result"], listed["result"]):
                    self.assertNotIn("ttlMs", result)
                    self.assertNotIn("cacheScope", result)
                self.assertNotIn("resultType", read["result"])
                self.assertEqual("structuredContent" in read["result"], version in LEGACY[:2])
                self.assertEqual(self.payload(read)["preferences"], [])
        for version in ("2099-01-01", MODERN):
            with self.subTest(fallback=version):
                handshake, = self.exchange(initialize(version))
                self.assertEqual(handshake["result"]["protocolVersion"], LEGACY[0])

    def test_modern_direct_calls_discovery_and_negotiation(self):
        direct, discovered, listed, missing, missing_capabilities, malformed_capabilities, unsupported, unknown = self.exchange(
            call(0, "pref_read"), request("discovery", "server/discover", version=MODERN),
            request("tools", "tools/list", version=MODERN), request("missing", "server/discover"),
            request("missing-capabilities", "tools/list", {"_meta": {VERSION_KEY: MODERN}}),
            request("malformed-capabilities", "tools/list", {"_meta": {VERSION_KEY: MODERN, CLIENT_KEY: []}}),
            request("unsupported", "server/discover", version="2099-01-01"),
            request("unknown", "no/such/method", version=MODERN),
        )
        self.assertEqual(direct["id"], 0)
        self.assertEqual(self.payload(direct)["preferences"], [])
        for response in (direct, discovered, listed):
            self.assertEqual(response["result"]["resultType"], "complete")
            self.assertEqual(response["result"]["_meta"][SERVER_KEY]["name"], "memkb")
        for response in (discovered, listed):
            self.assertEqual(response["result"]["ttlMs"], 0)
            self.assertEqual(response["result"]["cacheScope"], "private")
        self.assertEqual(discovered["result"]["supportedVersions"], [MODERN, *LEGACY])
        self.assertIn("tools", discovered["result"]["capabilities"])
        tool_list = listed["result"]["tools"]
        self.assertEqual(len(tool_list), 10)
        self.assertEqual({tool["name"] for tool in tool_list}, TOOLS)
        schemas = {tool["name"]: tool["inputSchema"] for tool in tool_list}
        self.assertTrue(all(schema["additionalProperties"] is False for schema in schemas.values()))
        self.assertEqual(schemas["pref_read"]["properties"]["render_markdown"]["type"], "boolean")
        self.assertEqual(schemas["pref_upsert_direct"]["properties"]["source_quote"]["type"], ["string", "null"])
        self.assertEqual(schemas["kb_read"]["required"], ["target"])
        self.assertEqual(schemas["kb_search"]["properties"]["limit"]["maximum"], 50)
        for response in (missing, missing_capabilities, malformed_capabilities):
            self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(unsupported["error"]["code"], -32022)
        self.assertEqual(unsupported["error"]["data"], {"requested": "2099-01-01", "supported": [MODERN, *LEGACY]})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertTrue((self.workspace.state / "preferences.sqlite").is_file())
        self.assertFalse(self.workspace.vault.exists())

    def test_argument_errors_and_business_conflict(self):
        invalid = (
            ("pref_read", {"render_markdown": "false"}),
            ("pref_read", {"render_markdown": 1}),
            ("pref_read", {"include_revoked_matches_for": [1]}),
            ("pref_read", {"unknown": True}),
            ("pref_read", {"scope": None}),
            ("kb_read", {"target": "sample", "paths": {}}),
            ("kb_search", {}),
            ("kb_search", {"query": "sample", "limit": True}),
            ("kb_search", {"query": "sample", "limit": 51}),
            ("kb_map", {"max_recent_per_type": 0}),
            ("kb_write_draft", {**DRAFT, "tags": []}),
            ("kb_write_draft", {**DRAFT, "doc_type": "unknown"}),
            ("kb_write_draft", {**DRAFT, "source_note": "", "sources": []}),
            ("pref_upsert_direct", {**DIRECT, "source_quote": ""}),
            ("candidate_adjudicate", {"request_id": "no-note", "candidate_id": "sample",
                                      "expected_version": 1, "decision": "ACCEPT", "resolved_by_client": "cli"}),
        )
        self.init_workspace()
        replies = self.exchange(
            *(call(index, name, arguments) for index, (name, arguments) in enumerate(invalid)),
            call("scope", "pref_read", {"scope": "PROJECT:sample"}),
            call("create", "pref_upsert_direct", DIRECT),
            call("duplicate", "pref_upsert_direct", {**DIRECT, "request_id": "duplicate"}),
            call("unknown", "kb_delete"),
        )
        self.assertEqual([reply["id"] for reply in replies[:len(invalid)]], list(range(len(invalid))))
        for response in replies[:len(invalid)]:
            self.payload(response, "INVALID_ARGUMENT")
        scope, create, duplicate, unknown = replies[len(invalid):]
        self.payload(scope, "UNSUPPORTED_SCOPE")
        pref_id = self.payload(create)["pref_id"]
        self.assertEqual(self.payload(duplicate, "DUPLICATE_ACTIVE_PREFERENCE")["details"], {"pref_id": pref_id})
        self.assertEqual(unknown["error"]["code"], -32602)
        cli_conflict = self.workspace.run([
            self.entry, "pref", "upsert", "--request-id", "duplicate", "--statement", DIRECT["statement"],
            "--source-client", "cli", "--source-quote", DIRECT["source_quote"],
        ])
        self.assertEqual(cli_conflict.returncode, 1)
        self.assertEqual(cli_conflict.stdout, "")
        self.assertIn("DUPLICATE_ACTIVE_PREFERENCE", cli_conflict.stderr)
        self.assertIn(pref_id, cli_conflict.stderr)
        cli_invalid = self.workspace.run([self.entry, "kb", "search", "--limit", "true"])
        self.assertNotEqual(cli_invalid.returncode, 0)
        self.assertIn("INVALID_ARGUMENT", cli_invalid.stderr)
        cli_missing = self.workspace.run([self.entry, "kb", "search"])
        self.assertNotEqual(cli_missing.returncode, 0)
        self.assertIn("Required parameter missing: query", cli_missing.stderr)

    def test_tool_wrapper_errors_are_protocol_errors(self):
        array, null, invalid_field, omitted = self.exchange(
            call("array", "pref_read", []),
            request("null", "tools/call", {"name": "pref_read", "arguments": None}, version=MODERN),
            call("field", "pref_read", {"render_markdown": None}),
            call("omitted", "pref_read"),
        )
        for response in (array, null):
            self.assertEqual(response["error"]["code"], -32602)
            self.assertNotIn("result", response)
        self.payload(invalid_field, "INVALID_ARGUMENT")
        self.assertEqual(self.payload(omitted)["preferences"], [])

    def test_linked_confirmation_accepts_null_quote_like_cli_omission(self):
        original = self.cli("pref", "upsert", **DIRECT)
        candidate = self.cli("candidate", "append", request_id="linked-candidate", source_client="cli",
                             proposed_statement="Prefer short synthetic examples", evidence_summary="Synthetic evidence",
                             related_pref_id=original["pref_id"])
        revision = {
            "request_id": "linked-revision", "statement": "Prefer short synthetic examples", "source_client": "cli",
            "pref_id": original["pref_id"], "expected_version": original["version"],
            "source_candidate_id": candidate["candidate_id"], "expected_candidate_version": candidate["version"],
            "confirmation_note": "I confirm the candidate wording",
        }
        direct = {"request_id": "missing-quote", "statement": "Prefer test values", "source_client": "cli"}
        linked, missing, explicit_null = self.exchange(
            call("linked", "pref_upsert_direct", {**revision, "source_quote": None}),
            call("missing", "pref_upsert_direct", direct),
            call("direct-null", "pref_upsert_direct", {**direct, "source_quote": None}),
        )
        saved = self.payload(linked)
        self.assertIsNone(saved["source_quote"])
        self.assertEqual(saved["candidate_status"], "MERGED_INTO_EXISTING")
        self.assertEqual(self.cli("pref", "upsert", **revision), saved)
        self.payload(missing, "INVALID_ARGUMENT")
        self.payload(explicit_null, "INVALID_ARGUMENT")

    def test_cli_json_file_transports_a_body_larger_than_arg_max(self):
        self.init_workspace()
        arg_max = os.sysconf("SC_ARG_MAX")
        paragraph = "Synthetic large Markdown content.\n\n"
        body = DRAFT["body_md"] + "\n" + paragraph * (arg_max // len(paragraph) + 1)
        self.assertGreater(len(body.encode("utf-8")), arg_max)
        arguments = {**DRAFT, "body_md": body}
        argument_file = self.workspace.root / "draft-arguments.json"
        argument_file.write_text(json.dumps(arguments), encoding="utf-8")
        saved = self.cli("kb", "write-draft", arguments_json=argument_file)
        self.assertTrue(saved["saved"])
        self.assertLess(len(json.dumps(saved).encode("utf-8")), 4096)
        note = self.workspace.vault / saved["rel_path"]
        self.assertEqual(note.read_text(encoding="utf-8").split("\n---\n", 1)[1], body)
        replay, = self.exchange(wire(call("large-replay", "kb_write_draft", arguments)))
        self.assertEqual(self.payload(replay), saved)
        self.assertEqual(list(note.parent.glob("*.md")), [note])

    def test_cli_json_rejects_bad_payloads_and_mixed_flags(self):
        missing = self.workspace.root / "missing.json"
        args = [self.entry, "pref", "read", "--arguments-json"]
        completed = self.workspace.run([*args, str(missing)])
        self.assertIn("INVALID_ARGUMENT", completed.stderr)
        self.assertNotEqual(completed.returncode, 0)
        for data, flags, diagnostic in (
            (b"{broken", [], "Cannot read JSON arguments"),
            (b"null", [], "must be an object"),
            (b"[]", [], "must be an object"),
            (b" " * (4 * 1024 * 1024 + 1), [], "exceed the 4 MiB limit"),
            (b"{}", ["--no-render-markdown"], "cannot be combined"),
            (b'{"render_markdown":"false"}', [], "must have type boolean"),
        ):
            with self.subTest(diagnostic=diagnostic):
                result = subprocess.run(
                    [*args, "-", *flags], input=data, capture_output=True,
                    cwd=self.workspace.working_directory, env=self.workspace.env, timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"INVALID_ARGUMENT", result.stderr)
                self.assertIn(diagnostic.encode("utf-8"), result.stderr)
        result = subprocess.run(
            [*args, "-"], input=b'{"render_markdown":true}', capture_output=True,
            cwd=self.workspace.working_directory, env=self.workspace.env, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.cli("pref", "read", render_markdown=True))

    def test_utf8_frame_limit_and_resynchronization(self):
        maximum = 4 * 1024 * 1024
        ping = wire(request("exact", "ping", version=MODERN)).rstrip(b"\n")
        exact = ping + b" " * (maximum - len(ping))
        marker = wire(request("hidden-tail", "ping", version=MODERN)).rstrip(b"\n")
        large_unicode = b'"' + ("界".encode("utf-8") * (maximum // 3)) + b'"'
        replies = self.exchange(
            exact + b"\r\n", exact + b" \n", large_unicode + b"\n",
            b" " * (maximum + 10) + marker + b"\n", b"\xff\n", b'{"jsonrpc": "2.0", "id": true, "method": "ping"}\n',
            request("survived", "ping", version=MODERN),
        )
        self.assertEqual([reply["id"] for reply in replies], ["exact", None, None, None, None, None, "survived"])
        self.assertEqual(replies[0]["result"]["resultType"], "complete")
        self.assertEqual([reply["error"]["code"] for reply in replies[1:-1]], [-32700] * 4 + [-32600])
        self.assertEqual(replies[-1]["result"]["resultType"], "complete")

    def test_cli_and_mcp_share_all_ten_operations(self):
        self.init_workspace()
        direct = self.cli("pref", "upsert", **DIRECT)
        created_candidate = self.cli("candidate", "append", request_id="candidate-1", source_client="cli",
                                     proposed_statement="Prefer synthetic notes", evidence_summary="Synthetic evidence")
        candidate_args = dict(request_id="resolve-1", candidate_id=created_candidate["candidate_id"],
                              expected_version=created_candidate["version"], decision="ACCEPT",
                              resolved_by_client="cli", user_confirmation_note="I confirm this preference")
        revoke_args = dict(request_id="revoke-1", pref_id=direct["pref_id"], expected_version=direct["version"],
                           source_client="cli", reason="Synthetic revocation")
        draft = self.cli("kb", "write-draft", **DRAFT)
        read_args = {"target": draft["note_id"], "allow_draft": True, "section": "示例"}
        search_args = {"query": "Synthetic", "include_drafts": True, "tags": ["sample", "test"]}
        candidate_list_args = {"limit": 1}
        expected = {
            "upsert": direct,
            "list": self.cli("candidate", "list", **candidate_list_args),
            "map": self.cli("kb", "map", include_drafts=True),
            "write": draft,
            "search": self.cli("kb", "search", **search_args),
            "read-note": self.cli("kb", "read", **read_args),
        }
        replies = self.exchange(
            call("upsert", "pref_upsert_direct", DIRECT),
            call("list", "candidate_list", candidate_list_args),
            call("adjudicate", "candidate_adjudicate", candidate_args),
            call("append", "candidate_append", {"request_id": "candidate-2", "source_client": "cli",
                 "proposed_statement": "Prefer plain test labels", "evidence_summary": "Synthetic evidence"}),
            call("revoke", "pref_revoke", revoke_args),
            call("read", "pref_read", {"render_markdown": True, "include_revoked_matches_for": [DIRECT["statement"]]}),
            call("map", "kb_map", {"include_drafts": True}), call("write", "kb_write_draft", DRAFT),
            call("search", "kb_search", search_args), call("read-note", "kb_read", read_args),
        )
        payloads = {reply["id"]: self.payload(reply) for reply in replies}
        for identifier, value in expected.items():
            self.assertEqual(payloads[identifier], value, identifier)
        self.assertEqual(self.cli("candidate", "adjudicate", **candidate_args), payloads["adjudicate"])
        self.assertEqual(self.cli("candidate", "append", request_id="candidate-2", source_client="cli",
                                  proposed_statement="Prefer plain test labels", evidence_summary="Synthetic evidence"),
                         payloads["append"])
        self.assertEqual(self.cli("pref", "revoke", **revoke_args), {**payloads["revoke"], "code": "ALREADY_APPLIED"})
        self.assertEqual(self.cli("pref", "read", render_markdown=True, include_revoked_matches_for=[DIRECT["statement"]]),
                         payloads["read"])
        module = self.workspace.run([sys.executable, "-B", "-m", "memkb", "pref", "read", "--no-render-markdown"], cwd=REPO)
        self.assertEqual(module.returncode, 0, module.stderr)
        self.assertEqual(json.loads(module.stdout), self.cli("pref", "read"))
        self.assertEqual(len(list((self.workspace.vault / "00-inbox").glob("*.md"))), 1)

    def test_missing_vault_fault_isolation(self):
        self.assert_fault_isolation("VAULT_UNAVAILABLE", move_vault=True)

    def test_corrupt_index_fault_isolation(self):
        self.init_workspace()
        index = self.workspace.state / "kb-index.sqlite"
        index.write_bytes(b"Corrupt synthetic index")
        self.assert_fault_isolation("KB_DEGRADED", initialized=True)
        self.assertEqual(index.read_bytes(), b"Corrupt synthetic index")

    def test_missing_fts5_fault_isolation(self):
        self.assert_fault_isolation("KB_DEGRADED", command=[sys.executable, "-I", "-B", "-c", _NO_FTS, str(REPO)])

    def assert_fault_isolation(self, expected_error, *, initialized=False, move_vault=False, command=None):
        if not initialized:
            self.init_workspace()
        if move_vault:
            self.workspace.vault.rename(self.workspace.root / "offline-vault")
        written = self.cli("pref", "upsert", **DIRECT)
        base_args = (self.entry, "pref", "read")
        candidate = self.cli("candidate", "append", request_id="existing-candidate", source_client="cli",
                             proposed_statement="Prefer sample source labels", evidence_summary="Synthetic evidence")
        answers = self.exchange(
            call("read", "pref_read"),
            call("upsert", "pref_upsert_direct", {**DIRECT, "request_id": "pref-2", "statement": "Prefer plain text"}),
            call("append", "candidate_append", {"request_id": "append", "source_client": "cli",
                 "proposed_statement": "Prefer sample dates", "evidence_summary": "Synthetic evidence"}),
            call("list", "candidate_list"),
            call("adjudicate", "candidate_adjudicate", {"request_id": "accept", "candidate_id": candidate["candidate_id"],
                 "expected_version": candidate["version"], "decision": "ACCEPT", "resolved_by_client": "cli",
                 "user_confirmation_note": "Please save that preference"}),
            call("revoke", "pref_revoke", {"request_id": "revoke", "pref_id": written["pref_id"],
                 "expected_version": written["version"], "source_client": "cli"}),
            call("write", "kb_write_draft", DRAFT), call("map", "kb_map"),
            call("search", "kb_search", {"query": "Synthetic"}), call("note", "kb_read", {"target": "sample"}),
            call("after", "pref_read"), command=command,
        )
        read, upsert, append, listed, adjudicate, revoke, *knowledge, after = answers
        self.assertEqual(self.payload(read)["preferences"][0]["pref_id"], written["pref_id"])
        upserted_id = self.payload(upsert)["pref_id"]
        appended_id = self.payload(append)["candidate_id"]
        self.assertIn(appended_id, {item["candidate_id"] for item in self.payload(listed)["items"]})
        self.assertEqual(self.payload(adjudicate)["status"], "ACCEPTED")
        self.assertEqual(self.payload(revoke)["status"], "REVOKED")
        for answer in knowledge:
            self.payload(answer, expected_error)
        self.assertIn(upserted_id, {pref["pref_id"] for pref in self.payload(after)["preferences"]})
        self.assertNotIn(written["pref_id"], {pref["pref_id"] for pref in self.payload(after)["preferences"]})
        stored = self.workspace.run(base_args)
        self.assertEqual(stored.returncode, 0, stored.stderr)
        self.assertEqual(json.loads(stored.stdout), self.payload(after))

    def test_running_server_rechecks_vault_and_replays_existing_draft(self):
        self.init_workspace()
        with subprocess.Popen(
            [self.entry, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.workspace.working_directory, env=self.workspace.env,
        ) as process:
            try:
                # Wait for a complete response before changing the live workspace.
                saved = self.payload(self.send_request(process, call("saved", "kb_write_draft", DRAFT)))
                self.assertTrue(saved["saved"])
                self.workspace.vault.rename(self.workspace.root / "offline-vault")
                output, errors = process.communicate(input=b"".join(map(wire, (
                    call("existing", "kb_write_draft", DRAFT),
                    call("new", "kb_write_draft", {**DRAFT, "request_id": "draft-2"}),
                    call("read", "pref_read"),
                ))), timeout=15)
                self.assertEqual(process.returncode, 0, errors)
                self.assertEqual(errors, b"")
                existing, new, read = map(json.loads, output.splitlines())
                self.assertEqual(self.payload(existing), saved)
                self.payload(new, "VAULT_UNAVAILABLE")
                self.assertEqual(self.payload(read)["preferences"], [])
            finally:
                if process.poll() is None:
                    process.kill()

    def test_invalid_preference_database_refuses_startup(self):
        self.init_workspace()
        database = self.workspace.state / "preferences.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE unrelated (data TEXT)")
        self.assertIn("PREFERENCE_UNAVAILABLE", self.exchange(request("ping", "ping"), success=False))
        database.write_bytes(b"Corrupt preference database fixture")
        self.assertIn("PREFERENCE_UNAVAILABLE", self.exchange(request("ping", "ping"), success=False))
        self.assertEqual(database.read_bytes(), b"Corrupt preference database fixture")

    def test_preference_store_trigger_refuses_startup(self):
        existing = self.cli("pref", "upsert", **DIRECT)
        database = self.workspace.state / "preferences.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("""
                CREATE TRIGGER fixture_failure BEFORE INSERT ON shared_preferences
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
            """)
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchone(), ("ok",))
        stderr = self.exchange(request("ping", "ping"), success=False)
        self.assertIn("PREFERENCE_UNAVAILABLE", stderr)
        self.assertIn("unexpected trigger", stderr)
        self.assertEqual(self.cli("pref", "read")["preferences"][0]["pref_id"], existing["pref_id"])
        with closing(sqlite3.connect(database)) as connection:
            trigger = connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchone()
            self.assertEqual(trigger, ("fixture_failure",))

    def test_invalid_persisted_timestamp_keeps_server_running(self):
        candidate = self.cli("candidate", "append", request_id="candidate-time", source_client="cli",
                             proposed_statement="Prefer date examples", evidence_summary="Synthetic evidence")
        database = self.workspace.state / "preferences.sqlite"
        with subprocess.Popen(
            [self.entry, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.workspace.working_directory, env=self.workspace.env,
        ) as process:
            try:
                before = self.payload(self.send_request(process, call("before", "pref_read")))
                self.assertEqual(before["pending_candidate_count"], 1)
                for label, timestamp in (("malformed", "text"), ("timezone-missing", "2026-01-01T12:00:00")):
                    with closing(sqlite3.connect(database)) as connection:
                        connection.execute("UPDATE preference_candidates SET created_at = ? WHERE candidate_id = ?",
                                           (timestamp, candidate["candidate_id"]))
                        connection.commit()
                    response = self.send_request(process, call(label, "pref_read"))
                    self.payload(response, "PREFERENCE_UNAVAILABLE")
                response = self.send_request(process, request("still-running", "ping", version=MODERN))
                self.assertEqual(response["result"]["resultType"], "complete")
                self.assertEqual(process.communicate(timeout=10), (b"", b""))
                self.assertEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()

    def test_connected_mcp_blocks_all_domains_between_database_switches(self):
        self.init_workspace()
        earlier = self.cli("pref", "upsert", **DIRECT)
        draft = self.cli("kb", "write-draft", **DRAFT)
        destination = self.workspace.root / "backup"
        saved = self.workspace.run([self.entry, "backup", "--out", str(destination)])
        self.assertEqual(0, saved.returncode, saved.stderr)
        manifest = destination / "manifest.json"
        self.cli("pref", "upsert", **dict(DIRECT, request_id="later", statement="Later preference"))
        self.cli("kb", "write-draft", **dict(DRAFT, request_id="later", title="Later draft"))
        interrupt = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from memkb import ops_recovery
replace = ops_recovery._replace_live_database
def stop():
    os.kill(os.getpid(), signal.SIGKILL)
def stop_after_first(*args):
    replace(*args)
    stop()
if sys.argv[3] == "first-db":
    ops_recovery._replace_live_database = stop_after_first
else:
    ops_recovery._publish_restored_view = lambda *args: stop()
ops_recovery.restore(source=sys.argv[2], confirm=True)
"""
        with subprocess.Popen(
            [self.entry, "mcp"], cwd=self.workspace.working_directory, env=self.workspace.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as connected:
            try:
                result = self.send_request(connected, call("before", "pref_read"))
                self.assertEqual(2, len(self.payload(result)["preferences"]))
                for fault in ("first-db", "both-dbs"):
                    broken = self.workspace.run(
                        [sys.executable, "-I", "-B", "-c", interrupt, str(REPO), str(manifest), fault],
                    )
                    self.assertEqual(-9, broken.returncode, broken.stderr)
                    for index, (name, arguments) in enumerate((
                        ("pref_read", {}), ("candidate_list", {}), ("kb_map", {}),
                        ("pref_upsert_direct", DIRECT), ("kb_write_draft", DRAFT),
                    )):
                        response = self.send_request(connected, call(index, name, arguments))
                        self.payload(response, "RESTORE_IN_PROGRESS")
                restored = self.workspace.run([self.entry, "restore", "--from", str(manifest), "--confirm"])
                self.assertEqual(0, restored.returncode, restored.stderr)
                result = self.send_request(connected, call("after", "pref_read"))
                self.assertEqual([earlier["pref_id"]], [row["pref_id"] for row in self.payload(result)["preferences"]])
                self.assertEqual(draft, self.payload(self.send_request(connected, call("replay", "kb_write_draft", DRAFT))))
                previous = json.loads(restored.stdout)["previous_backup"]
                for name, table, request_id in (
                    ("draft_state.sqlite", "draft_idempotency", DRAFT["request_id"]),
                    ("preferences.sqlite", "idempotency_keys", DIRECT["request_id"]),
                ):
                    query = f"SELECT request_id FROM {table} ORDER BY request_id"
                    with closing(sqlite3.connect(self.workspace.state / name)) as database:
                        self.assertEqual([(request_id,)], database.execute(query).fetchall())
                    with closing(sqlite3.connect(os.path.join(os.path.dirname(previous), name))) as database:
                        self.assertEqual(sorted([(request_id,), ("later",)]), database.execute(query).fetchall())
            finally:
                connected.stdin.close()
                try:
                    connected.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    connected.kill()
                    connected.wait()


if __name__ == "__main__":
    unittest.main()
