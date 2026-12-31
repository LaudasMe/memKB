"""Shared business tool definitions, argument validation and dispatch."""

import sqlite3
import subprocess
from dataclasses import dataclass
from importlib import import_module

from .kb_parser import DEFAULT_INVOCATION_MODE, DOC_TYPES, INVOCATION_MODES
from .runtime import MemKBError


@dataclass(frozen=True)
class Tool:
    name: str
    command: str
    description: str
    parameters: dict
    required: tuple = ()

    @property
    def domain(self):
        return self.name.split("_", 1)[0]

    def descriptor(self):
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": self.parameters,
                "required": list(self.required),
                "additionalProperties": False,
            },
        }


def _string(description, **constraints):
    return {"type": "string", "description": description, **constraints}


def _integer(description, **constraints):
    return {"type": "integer", "description": description, "minimum": 1, **constraints}


def _flag(description):
    return {"type": "boolean", "description": description, "default": False}


def _strings(description, **constraints):
    return {"type": "array", "items": {"type": "string"}, "description": description, **constraints}


_SCOPE = _string("Preference scope. V1 supports GLOBAL.", default="GLOBAL")
_CLIENTS = ("codex", "agy", "dsh", "cli")
_REQUEST_ID = _string("Unique identifier for this write. Reuse only for an identical retry.")
_DRAFT_REQUEST_ID = _string(
    "Unique identifier for this draft write. Retry an uncertain outcome with the same ID and "
    "identical arguments, including whether invocation_mode was supplied. If the body failed validation, "
    "follow details.retry_with_new_request_id: false allows one correction with this ID, true requires "
    "a new ID for the correction. Do not change IDs if the flag is absent."
)
_PREF_ID = _string("Stable preference ID.")
_CANDIDATE_ID = _string("Stable candidate ID.")
_EXPECTED_VERSION = _integer("Current version of the record being changed.")
_INCLUDE_DRAFTS = _flag("Include unreviewed drafts.")
_INCLUDE_EXPLICIT = _flag("Include explicit notes only when the user asks to find or use them.")
_REVOKED_CONFIRMATION = {
    "confirm_revoked_pref_id": _string("Explicitly confirmed revoked preference ID. Supply with its version."),
    "confirm_revoked_version": _integer("Explicitly confirmed revoked version. Supply with its preference ID."),
}

TOOLS = {
    tool.name: tool for tool in (
        Tool("pref_read", "read", "Read saved global preferences and candidate reminders.", {
            "scope": _SCOPE,
            "render_markdown": _flag("Include a Markdown rendering in the response."),
            "include_revoked_matches_for": _strings("Statements to check against revoked preference history."),
        }),
        Tool("pref_upsert_direct", "upsert", "Save or revise an explicitly stated user preference.", {
            "request_id": _REQUEST_ID,
            "scope": _SCOPE,
            "statement": _string("The preference statement to save."),
            "source_quote": _string("The user's exact words. Required unless a linked candidate supplies context "
                                    "and confirmation_note records the user's confirmation.", type=["string", "null"]),
            "confirmation_note": _string("The user's explicit confirmation when resolving a linked candidate."),
            "source_client": _string("Client saving the preference.", enum=_CLIENTS),
            "pref_id": _PREF_ID,
            "expected_version": _integer("Required with pref_id for a revision."),
            "source_candidate_id": _string("Pending candidate to resolve as part of a preference revision."),
            "expected_candidate_version": _integer("Required with source_candidate_id."),
            **_REVOKED_CONFIRMATION,
        }, ("request_id", "statement", "source_client")),
        Tool("pref_revoke", "revoke", "Revoke a saved user preference.", {
            "request_id": _REQUEST_ID,
            "pref_id": _PREF_ID,
            "expected_version": _EXPECTED_VERSION,
            "source_client": _string("Client recording the revocation.", enum=_CLIENTS),
            "reason": _string("Reason for revoking the preference."),
        }, ("request_id", "pref_id", "expected_version", "source_client")),
        Tool("candidate_append", "append", "Queue a possible preference for the user's review.", {
            "request_id": _REQUEST_ID,
            "scope": _SCOPE,
            "proposed_statement": _string("Proposed preference statement."),
            "evidence_summary": _string("Brief redacted evidence for the proposal."),
            "source_client": _string("Client that observed the evidence.", enum=_CLIENTS),
            "source_session_ref": _string("Reference to the source session.", default=""),
            "related_pref_id": _string("Existing preference the candidate concerns."),
        }, ("request_id", "proposed_statement", "evidence_summary", "source_client")),
        Tool("candidate_list", "list", "List preference candidates and review hints.", {
            "status": _string("Candidate status.", default="PENDING", enum=(
                "PENDING", "ACCEPTED", "REJECTED", "SUPERSEDED", "MERGED_INTO_EXISTING",
            )),
            "scope": _SCOPE,
            "limit": _integer("Maximum number of candidates to return.", default=20, maximum=100),
            "cursor": _string("Next cursor from the previous page."),
        }),
        Tool("candidate_adjudicate", "adjudicate", "Record the user's decision about a preference candidate.", {
            "request_id": _REQUEST_ID,
            "candidate_id": _CANDIDATE_ID,
            "expected_version": _EXPECTED_VERSION,
            "decision": _string("The user's decision.", enum=("ACCEPT", "REJECT")),
            "resolved_by_client": _string("Client recording the decision.", enum=_CLIENTS),
            "final_statement": _string("Optional revised wording when accepting a candidate."),
            "user_confirmation_note": _string("The user's decision in context. Required for ACCEPT."),
            **_REVOKED_CONFIRMATION,
        }, ("request_id", "candidate_id", "expected_version", "decision", "resolved_by_client")),
        Tool("kb_map", "map", "Return Vault counts, recent notes and exception counts.", {
            "include_drafts": _INCLUDE_DRAFTS,
            "include_explicit": _INCLUDE_EXPLICIT,
            "max_recent_per_type": _integer("Maximum recent notes per type.", default=5, maximum=20),
        }),
        Tool("kb_search", "search", "Search the Vault and return matching note summaries.", {
            "query": _string("Search terms."),
            "doc_type": _string("Restrict results to one note type.", enum=DOC_TYPES),
            "tags": _strings("Tags that all results must have."),
            "include_drafts": _INCLUDE_DRAFTS,
            "include_deprecated": _flag("Include deprecated notes."),
            "include_explicit": _INCLUDE_EXPLICIT,
            "limit": _integer("Maximum number of matches to return.", default=10, maximum=50),
        }, ("query",)),
        Tool("kb_read", "read", "Read a current Vault note or its named Markdown section.", {
            "target": _string("Stable note ID or Vault-relative Markdown path."),
            "target_kind": _string("How to interpret target.", enum=("id", "path"), default="id"),
            "section": _string("Markdown section heading to read."),
            "allow_draft": _flag("Allow reading an unreviewed draft."),
            "allow_deprecated": _flag("Allow reading a deprecated note."),
        }, ("target",)),
        Tool("kb_write_draft", "write-draft", "Save a new Markdown draft for manual review.", {
            "request_id": _DRAFT_REQUEST_ID,
            "title": _string("Draft title."),
            "doc_type": _string("Intended note type.", enum=DOC_TYPES),
            "invocation_mode": _string(
                f"Optional per-note mode. Omit to leave the field absent (read as {DEFAULT_INVOCATION_MODE}). "
                "Explicit notes require user selection. Reference notes are for information only.",
                enum=INVOCATION_MODES,
            ),
            "summary": _string("Short summary of the note."),
            "body_md": _string(
                "Draft body in Markdown aligned with the Vault template's required H2 sections "
                "(H1 optional; extra H2 allowed; each required section must have substantive content). "
                "Default H2 skeletons: "
                "research=[调研问题, 发现与证据, 结论]; "
                "decision=[背景, 决策与理由, 影响]; "
                "playbook=[适用条件, 操作步骤, 结果验证]; "
                "concept=[定义, 使用场景, 示例]; "
                "kit=[适用场景, 使用方法, 结构与占位符说明]; "
                "case=[背景与目标, 具体做法, 结果与证据, 经验与启示]."
            ),
            "tags": _strings("One or more tags.", minItems=1),
            "sources": _strings("Sources used to write this draft."),
            "source_note": _string("Explanation of missing external sources. Required if sources is empty."),
            "supersedes": _string("Stable ID of the note this draft would replace."),
            "template_files": _strings(
                "Vault-relative asset paths under _assets/ (files or subdirectories, trailing / "
                "preserves directory intent). Required and nonempty for doc_type='kit'; forbidden otherwise.",
                minItems=1,
            ),
            "file_format": _string(
                "Optional user-declared format for doc_type='kit' (e.g. md, docx, xlsx, pptx, "
                "drawio, multi, bundle). Forbidden for other doc_types."
            ),
            "template_version": _string(
                "Optional user-maintained business version for doc_type='kit' (leave unset if unknown). "
                "Forbidden for other doc_types."
            ),
            "tool_entrypoint": _string(
                "Optional relative path to a single regular tool file under tools_root. "
                "Only allowed when doc_type='playbook'."
            ),
        }, ("request_id", "title", "doc_type", "summary", "body_md", "tags")),
    )
}

_TYPES = {"string": str, "boolean": bool, "integer": int, "array": list, "null": type(None)}


def _validate_value(name, value, schema):
    kind = schema["type"]
    kinds = (kind,) if isinstance(kind, str) else kind
    if not any(type(value) is _TYPES[allowed] for allowed in kinds):
        raise MemKBError("INVALID_ARGUMENT", f"{name} must have type {' or '.join(kinds)}", parameter=name)
    if kind == "array":
        if len(value) < schema.get("minItems", 0):
            raise MemKBError("INVALID_ARGUMENT", f"{name} must contain at least one item", parameter=name)
        for item in value:
            _validate_value(f"{name} item", item, schema["items"])
    if "enum" in schema and value not in schema["enum"]:
        raise MemKBError(
            "INVALID_ARGUMENT", f"{name} must be one of {', '.join(schema['enum'])}", parameter=name,
        )
    if "minimum" in schema and value < schema["minimum"]:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be at least {schema['minimum']}", parameter=name)
    if "maximum" in schema and value > schema["maximum"]:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be at most {schema['maximum']}", parameter=name)


def dispatch(name, arguments, *, client="unknown"):
    """Validate public arguments before calling the current business entry point."""
    tool = TOOLS.get(name)
    if tool is None:
        raise MemKBError("INVALID_ARGUMENT", f"Unknown tool: {name}")
    if not isinstance(arguments, dict):
        raise MemKBError("INVALID_ARGUMENT", "Tool arguments must be an object")
    for key in arguments:
        if key not in tool.parameters:
            raise MemKBError("INVALID_ARGUMENT", f"Unknown parameter: {key!r}", parameter=key)
    for key in tool.required:
        if key not in arguments:
            raise MemKBError("INVALID_ARGUMENT", f"Required parameter missing: {key}", parameter=key)
    for key, value in arguments.items():
        _validate_value(key, value, tool.parameters[key])

    # Business rules and defaults live with the business operation. Lookup on
    # each call also keeps state resolution current and imports inert.
    if tool.domain in ("pref", "candidate"):
        module = import_module(".pref_store", __package__)
        try:
            return getattr(module, name)(**arguments)
        except (sqlite3.Error, OSError, subprocess.SubprocessError) as error:
            raise MemKBError("PREFERENCE_UNAVAILABLE", f"Preference database is unavailable: {error}") from error
    module = import_module(".kb_draft" if name == "kb_write_draft" else ".kb_store", __package__)
    if name == "kb_read":
        return module.kb_read(**arguments, client=client)
    return getattr(module, name)(**arguments)
