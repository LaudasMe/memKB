"""Parse the supported Frontmatter syntax and classify notes without filesystem IO."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import PurePosixPath
from typing import Dict, Iterable, Optional, Tuple, Union

from .runtime import TEMPLATE_VERSION, WorkspaceConfig

INBOX = "00-inbox"
CASE_DIRECTORY = "60-cases"
ASSETS_ROOT = "_assets"
KIT_ASSETS_DIR = "_assets/kits"
TEMPLATES_DIR = "_templates"
FORMAL_DIRECTORIES = {
    "10-research": "research",
    "20-decisions": "decision",
    "30-playbooks": "playbook",
    "40-concepts": "concept",
    "50-kits": "kit",
    CASE_DIRECTORY: "case",
}
DOC_TYPES = tuple(FORMAL_DIRECTORIES.values())
KNOWLEDGE_DIRECTORIES = (INBOX, *FORMAL_DIRECTORIES)
_LEGACY_DIRECTORIES = tuple(name for name in KNOWLEDGE_DIRECTORIES if name != CASE_DIRECTORY)
DEFAULT_INVOCATION_MODE = "auto"
EXPLICIT_INVOCATION_MODE = "explicit"
INVOCATION_MODES = (DEFAULT_INVOCATION_MODE, EXPLICIT_INVOCATION_MODE, "reference")
VISIBLE_STATUSES = ("verified", "unmarked_formal")
_STATUS_LABELS = {
    "verified": "已验证",
    "unmarked_formal": "状态未填写",
    "draft": "草稿-未审核",
    "deprecated": "已废弃",
    "invalid": "状态异常",
}
_FORMAT_ERROR = "格式错误"
_REQUIRED = ("id", "title", "type", "status", "tags", "updated_at", "summary")
_SCALAR_FIELDS = ("id", "title", "type", "status", "updated_at", "summary", "supersedes")
_KEY = re.compile(r"[\w][\w .-]*")
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"\\]|\\.)*\"")
_ESCAPE = re.compile(r"\\(?:x[\da-fA-F]{2}|u[\da-fA-F]{4}|U[\da-fA-F]{8}|.)")
_YAML_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f",
    "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85",
    "_": "\xa0", "L": "\u2028", "P": "\u2029",
}
_LIST_ITEM = re.compile(r"( *)-(?:[ \t]+(.*)|$)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_ASCII_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_PREFIX = re.compile(r"(?:^|/)[A-Za-z]:")
# The parser keeps bare numeric values as strings. Record their spelling only for tool_entrypoint.
_BARE_NUMERIC = re.compile(
    r"""
    [+-]?(?:
        (?:
            [0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?
            | \.[0-9](?:_?[0-9])*
        )
        (?:e[+-]?[0-9](?:_?[0-9])*)?
        | 0x[0-9a-f](?:_?[0-9a-f])*
        | 0o[0-7](?:_?[0-7])*
        | 0b[01](?:_?[01])*
        | \.inf
    ) | \.nan
    """,
    re.ASCII | re.IGNORECASE | re.VERBOSE,
)
Scalar = Union[str, bool, None]
Value = Union[Scalar, Tuple[Scalar, ...]]


def knowledge_directories(config: Optional[WorkspaceConfig]) -> Tuple[str, ...]:
    """Only a current binding enables cases. Unbound asset plans use the full layout."""
    if config is None or config.template_version == TEMPLATE_VERSION:
        return KNOWLEDGE_DIRECTORIES
    return _LEGACY_DIRECTORIES


@dataclass(frozen=True)
class Frontmatter:
    fields: Dict[str, Value]
    body: str
    parse_error: Optional[str] = None
    numeric_fields: Tuple[str, ...] = ()


def _decode_escape(match: re.Match) -> str:
    escape = match[0][1:]
    if len(escape) == 1:
        if escape in _YAML_ESCAPES:
            return _YAML_ESCAPES[escape]
    else:
        codepoint = int(escape[1:], 16)
        if codepoint <= 0x10FFFF and not 0xD800 <= codepoint <= 0xDFFF:
            return chr(codepoint)
    raise ValueError("invalid double-quoted escape")


def _quoted(text: str) -> Tuple[str, str]:
    match = _QUOTED.match(text)
    if match is None:
        raise ValueError("unterminated quoted scalar")
    inner = match[0][1:-1]
    value = inner.replace("''", "'") if text.startswith("'") else _ESCAPE.sub(_decode_escape, inner)
    return value, text[match.end():]


def _end_of_value(tail: str) -> None:
    if tail.strip() and not (tail[0].isspace() and tail.lstrip().startswith("#")):
        raise ValueError("unexpected text after value")


def _without_comment(text: str) -> str:
    return re.split(r"(?:^|[ \t]+)#", text, maxsplit=1)[0].rstrip()


def _plain(text: str) -> Scalar:
    if not text:
        return None
    if (
        text[0] in "&*!{[}]|>%@`'\""
        or re.match(r"^[-?:](?:\s|$)|^,", text)
        or re.search(r":(?:\s|$)", text)
    ):
        raise ValueError("unsupported scalar syntax")
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    return None if lowered in ("null", "~") else text


def _scalar(text: str) -> Scalar:
    if text.startswith(("'", '"')):
        value, tail = _quoted(text)
        _end_of_value(tail)
        return value
    return _plain(_without_comment(text))


def _flow_list(text: str) -> Tuple[Scalar, ...]:
    values = []
    remaining = text[1:].lstrip()
    while not remaining.startswith("]"):
        if remaining.startswith(("'", '"')):
            value, tail = _quoted(remaining)
            remaining = tail.lstrip()
        else:
            match = re.match(r"[^,\[\]{}]+", remaining)
            if match is None or _without_comment(match[0]) != match[0].rstrip():
                raise ValueError("expected a scalar list item")
            value = _plain(match[0].rstrip())
            remaining = remaining[match.end():]
        values.append(value)
        if remaining.startswith("]"):
            break
        if not remaining.startswith(","):
            raise ValueError("expected ',' or ']' in flow list")
        remaining = remaining[1:].lstrip()
    _end_of_value(remaining[1:])
    return tuple(values)


def _block_list(lines: list, index: int) -> Tuple[Tuple[Scalar, ...], int]:
    values = []
    indentation = None
    while index < len(lines):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        item = _LIST_ITEM.fullmatch(line)
        if item is None:
            break
        if indentation is None:
            indentation = item[1]
        if item[1] != indentation or not item[2] or item[2].startswith("#"):
            raise ValueError("invalid list item or indentation")
        values.append(_scalar(item[2]))
        index += 1
    return tuple(values), index


def _block_scalar(lines: list, index: int, marker: str) -> Tuple[str, int]:
    content = []
    indentation = None
    while index < len(lines):
        line = lines[index]
        spaces = len(line) - len(line.lstrip(" "))
        if line.strip():
            if not spaces:
                break
            if indentation is None:
                if any(len(blank) > spaces for blank in content):
                    raise ValueError("leading blank line exceeds block scalar indentation")
                indentation = spaces
            if spaces < indentation:
                if line.lstrip().startswith("#"):
                    break
                raise ValueError("inconsistent block scalar indentation")
        content.append(line)
        index += 1

    if indentation is None:
        return "", index
    content = [line[indentation:] for line in content]
    while content and not content[-1]:
        content.pop()
    if marker.startswith("|"):
        value = "\n".join(content)
    else:
        # Ordinary line breaks fold into spaces. Blank lines and more-indented
        # text keep their paragraph and indentation boundaries.
        pieces = []
        previous = None
        for pos, line in enumerate(content):
            if not line:
                continue
            if previous is None:
                pieces.append("\n" * pos)
            else:
                breaks = pos - previous
                if content[previous][0].isspace() or line[0].isspace():
                    pieces.append("\n" * breaks)
                else:
                    pieces.append(" " if breaks == 1 else "\n" * (breaks - 1))
            pieces.append(line)
            previous = pos
        value = "".join(pieces)
    if value and not marker.endswith("-"):
        value += "\n"
    return value, index


def _mapping_entry(line: str) -> Tuple[str, str]:
    if line.startswith(("'", '"')):
        key, tail = _quoted(line)
        space, separator, value = tail.partition(":")
        valid_key = not space.strip() and bool(key)
    else:
        key, separator, value = line.partition(":")
        key = key.rstrip()
        valid_key = _KEY.fullmatch(key) is not None
    if valid_key and separator and (not value or value[0].isspace()):
        return key, value.lstrip()
    raise ValueError("expected an unindented mapping entry")


def parse_frontmatter(text: str) -> Frontmatter:
    """Read a top-level YAML mapping at the start of a Markdown document."""
    pieces = re.split(r"(\r\n|\r|\n)", text)
    lines = pieces[::2]
    if lines[0].rstrip(" \t") != "---":
        return Frontmatter({}, text)
    end = next(
        (i for i in range(1, len(lines)) if lines[i].rstrip(" \t") in ("---", "...")),
        None,
    )
    if end is None:
        return Frontmatter({}, text, "line 1: closing Frontmatter delimiter is missing")

    fields = {}
    numeric_fields = []
    body = "".join(pieces[(end + 1) * 2:])
    yaml_lines = lines[1:end]
    for line_number, line in enumerate(yaml_lines, 2):
        if _CONTROL.search(line):
            return Frontmatter({}, body, f"line {line_number}: invalid control character")
    index = 0
    while index < len(yaml_lines):
        line = yaml_lines[index]
        line_number = index + 2
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            key, value = _mapping_entry(line)
            if key in fields:
                raise ValueError(f"duplicate key {key!r}")
            if value.startswith("["):
                fields[key] = _flow_list(value)
            elif value.startswith(("|", ">")):
                marker = _without_comment(value)
                if marker not in ("|", "|-", ">", ">-"):
                    raise ValueError("unsupported block scalar indicator")
                fields[key], index = _block_scalar(yaml_lines, index, marker)
            else:
                scalar = _scalar(value)
                if scalar is not None:
                    fields[key] = scalar
                    if (
                        key == "tool_entrypoint"
                        and isinstance(scalar, str)
                        and not value.startswith(("'", '"'))
                        and _BARE_NUMERIC.fullmatch(scalar)
                    ):
                        numeric_fields.append(key)
                elif not value or value.startswith("#"):
                    items, index = _block_list(yaml_lines, index)
                    fields[key] = items or None
                else:
                    # A literal null token is nonempty and is not a valid status.
                    fields[key] = _without_comment(value) if key == "status" else None
        except ValueError as error:
            return Frontmatter({}, body, f"line {line_number}: {error}")
    return Frontmatter(fields, body, numeric_fields=tuple(numeric_fields))


@dataclass(frozen=True)
class Note:
    rel_path: str
    doc_id: Optional[str]
    title: str
    doc_type: Optional[str]
    raw_type: Value
    raw_status: Value
    effective_status: str
    status_label: str
    default_visible: bool
    tags: Tuple[str, ...]
    updated_at: str
    summary: str
    sources: Tuple[str, ...]
    supersedes: str
    body_text: str
    missing_fields: Tuple[str, ...]
    invalid_fields: Tuple[str, ...]
    anomalies: Tuple[str, ...]
    parse_error: Optional[str] = None
    has_duplicate_id: bool = False
    template_files: Tuple[str, ...] = ()
    declared_file_format: str = ""
    template_version: str = ""
    tool_entrypoint: Optional[str] = None
    tool_entrypoint_error: Optional[str] = None
    invocation_mode: Optional[str] = DEFAULT_INVOCATION_MODE

    @property
    def labels(self) -> Tuple[str, ...]:
        return (self.status_label, _FORMAT_ERROR) if self.parse_error else (self.status_label,)


def _string(value: Value) -> str:
    return value if isinstance(value, str) and value.strip() else ""


def _string_list(value: Value) -> Tuple[str, ...]:
    if isinstance(value, tuple) and all(isinstance(item, str) and item.strip() and "\0" not in item for item in value):
        return value
    return ()


def _missing(value: Value, *, list_field: bool = False) -> bool:
    return value is None or value == "" or (list_field and value == ())


def _valid_date(value: str) -> bool:
    try:
        if len(value) == 10:
            date.fromisoformat(value)
        else:
            datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return True


def _summarize(body: str) -> str:
    paragraph = []
    for line in body.splitlines():
        line = line.strip()
        if not line or re.match(r"^#{1,6}(?:\s|$)", line):
            if paragraph:
                break
            continue
        paragraph.append(line)
    return " ".join(paragraph)[:200]


def classify_note(
    rel_path: str, parsed: Frontmatter, *, mtime_ns: int, config: Optional[WorkspaceConfig] = None,
) -> Note:
    path = PurePosixPath(rel_path)
    directory = path.parts[0] if len(path.parts) > 1 else ""
    fields = parsed.fields
    raw_type, raw_status = fields.get("type"), fields.get("status")
    doc_type = FORMAL_DIRECTORIES.get(directory)
    anomalies = []
    invalid_fields = []
    missing_fields = ()
    template_files = ()
    declared_file_format = ""
    template_version = ""
    tool_entrypoint = None
    tool_entrypoint_error = None
    directories = knowledge_directories(config)
    invocation_mode = None
    if directory not in directories:
        status = "ignored"
    elif parsed.parse_error:
        anomalies.append("YAML_PARSE_ERROR")
        status = "draft" if directory == INBOX else "invalid"
    else:
        mode = fields.get("invocation_mode", DEFAULT_INVOCATION_MODE)
        if mode in INVOCATION_MODES:
            invocation_mode = mode
        else:
            anomalies.append("INVALID_INVOCATION_MODE")
        missing_fields = tuple(
            key for key in _REQUIRED if _missing(fields.get(key), list_field=key == "tags")
        )
        for key in _SCALAR_FIELDS:
            if not _missing(fields.get(key)) and not _string(fields[key]):
                invalid_fields.append(key)
        for key in ("tags", "sources"):
            if not _missing(fields.get(key), list_field=True) and not _string_list(fields[key]):
                invalid_fields.append(key)
        scope = _string(fields.get("scope"))
        legacy_scope = scope.strip().lower().startswith("project:")
        if legacy_scope:
            anomalies.append("LEGACY_PROJECT_SCOPE")
        if not _missing(raw_status) and raw_status not in ("draft", "verified", "deprecated"):
            anomalies.append("INVALID_STATUS")
            if "status" not in invalid_fields:
                invalid_fields.append("status")
        if directory == INBOX:
            status = "draft"
            if raw_type in (FORMAL_DIRECTORIES[name] for name in directories if name != INBOX):
                doc_type = raw_type
            elif not _missing(raw_type) and "type" not in invalid_fields:
                invalid_fields.append("type")
        elif legacy_scope or "INVALID_STATUS" in anomalies:
            status = "invalid"
        else:
            status = raw_status if raw_status else "unmarked_formal"
        if doc_type and directory != INBOX and not _missing(raw_type) and raw_type != doc_type:
            anomalies.append("TYPE_DIR_MISMATCH")

        if (
            doc_type == "playbook"
            and "TYPE_DIR_MISMATCH" not in anomalies
            and "tool_entrypoint" in fields
        ):
            raw_entrypoint = fields["tool_entrypoint"]
            if not isinstance(raw_entrypoint, str) or "tool_entrypoint" in parsed.numeric_fields:
                tool_entrypoint_error = "invalid"
            else:
                error = validate_tool_entrypoint_rel_path(raw_entrypoint)
                if error is None:
                    tool_entrypoint = raw_entrypoint
                else:
                    tool_entrypoint_error = "invalid" if error[0] == "INVALID_ARGUMENT" else "blocked"

        if doc_type == "kit" or raw_type == "kit":
            raw_files = fields.get("template_files")
            if _missing(raw_files, list_field=True):
                missing_fields = (*missing_fields, "template_files")
            else:
                parsed_files = _string_list(raw_files)
                if not parsed_files:
                    invalid_fields.append("template_files")
                    anomalies.append("INVALID_TEMPLATE_FILES")
                    if directory != INBOX:
                        status = "invalid"
                else:
                    template_files = parsed_files
            for key in ("file_format", "template_version"):
                raw_value = fields.get(key)
                if _missing(raw_value):
                    continue
                if not _string(raw_value) or "\0" in raw_value:
                    invalid_fields.append(key)
                    if "INVALID_KIT_METADATA" not in anomalies:
                        anomalies.append("INVALID_KIT_METADATA")
                elif key == "file_format":
                    declared_file_format = raw_value.strip()
                else:
                    template_version = raw_value.strip()

    updated_at = _string(fields.get("updated_at"))
    if updated_at and not _valid_date(updated_at):
        if status != "ignored":
            invalid_fields.append("updated_at")
        updated_at = ""
    if invalid_fields:
        anomalies.append("INVALID_METADATA")
    if not updated_at:
        updated_at = datetime.fromtimestamp(mtime_ns // 1_000_000_000, tz=timezone.utc).date().isoformat()

    return Note(
        rel_path=rel_path,
        doc_id=_string(fields.get("id")) or None,
        title=_string(fields.get("title")) or path.stem,
        doc_type=doc_type,
        raw_type=raw_type,
        raw_status=raw_status,
        effective_status=status,
        status_label=_STATUS_LABELS.get(status, ""),
        default_visible=status in VISIBLE_STATUSES,
        tags=_string_list(fields.get("tags")),
        updated_at=updated_at,
        summary=_string(fields.get("summary")) or _summarize(parsed.body),
        sources=_string_list(fields.get("sources")),
        supersedes=_string(fields.get("supersedes")),
        body_text=parsed.body,
        missing_fields=missing_fields,
        invalid_fields=tuple(invalid_fields),
        anomalies=tuple(anomalies),
        parse_error=parsed.parse_error,
        template_files=template_files,
        declared_file_format=declared_file_format,
        template_version=template_version,
        tool_entrypoint=tool_entrypoint,
        tool_entrypoint_error=tool_entrypoint_error,
        invocation_mode=invocation_mode,
    )


def inspect_relationships(notes: Iterable[Note]) -> Tuple[Note, ...]:
    """Diagnose duplicate IDs and supersedes links without altering input notes."""
    notes = tuple(notes)
    by_id = defaultdict(list)
    for i, note in enumerate(notes):
        if note.doc_id:
            by_id[note.doc_id].append(i)

    relationship_codes = [list() for note in notes]
    links = {}
    for i, note in enumerate(notes):
        codes = relationship_codes[i]
        if note.doc_id and len(by_id[note.doc_id]) > 1:
            codes.append("DUPLICATE_ID")
        if not note.supersedes:
            continue
        targets = by_id.get(note.supersedes, [])
        if not targets:
            codes.append("SUPERSEDES_MISSING")
        elif note.doc_id == note.supersedes:
            codes.append("SUPERSEDES_SELF")
        else:
            if len(targets) == 1:
                links[i] = targets[0]
            else:
                codes.append("SUPERSEDES_AMBIGUOUS")
            if any(notes[target].default_visible for target in targets):
                codes.append("SUPERSEDES_TARGET_STILL_ACTIVE")

    visited = set()
    for start in links:
        positions = {}
        tail = start
        while tail in links and tail not in visited and tail not in positions:
            positions[tail] = len(positions)
            tail = links[tail]
        if tail in positions:
            for member in tuple(positions)[positions[tail]:]:
                relationship_codes[member].append("SUPERSEDES_CYCLE")
        visited.update(positions)

    result = []
    for note, codes in zip(notes, relationship_codes):
        base_codes = tuple(
            code for code in note.anomalies
            if code != "DUPLICATE_ID" and not code.startswith("SUPERSEDES_")
        )
        anomalies = base_codes + tuple(codes)
        duplicate = "DUPLICATE_ID" in codes
        if anomalies != note.anomalies or duplicate != note.has_duplicate_id:
            note = replace(note, anomalies=anomalies, has_duplicate_id=duplicate)
        result.append(note)
    return tuple(result)


_ATX_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_ATX_SUBHEADING = re.compile(r" {0,3}#{3,6}(?:[ \t]+.*|$)")
_SETEXT_UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_MARKDOWN_LIST_MARKER = re.compile(r" {0,3}(?:[-+*]|\d+[.)])(?:[ \t]+|$)")
_HORIZONTAL_RULE = re.compile(r" {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})")
_PLACEHOLDER_ONLY = re.compile(r"(?:\{\{[^{}]*\}\}[ \t]*)+")
_FORMAT_EXT = re.compile(r"[A-Za-z0-9]+")


def _strip_html_comments(line: str, in_comment: bool) -> Tuple[str, bool]:
    """Strip HTML comments on one line, preserving open/close transitions across lines."""
    was_in_comment = in_comment
    if in_comment:
        if "-->" not in line:
            return "", True
        _, _, line = line.partition("-->")
        in_comment = False
    if "<!--" in line and (was_in_comment or not line.startswith(("    ", "\t"))):
        visible, _, rest = line.partition("<!--")
        while "-->" in rest:
            _, _, tail = rest.partition("-->")
            prefix, opener, rest = tail.partition("<!--")
            visible += prefix
            if not opener:
                break
        else:
            in_comment = True
        return visible, in_comment
    return line, False


def _scan_markdown_headings_with_state(body: str) -> Tuple[list, list]:
    """Scan headings and return (headings, starts_in_comment) in O(n) time."""
    lines = body.splitlines(keepends=True)
    offsets = [0]
    for raw in lines:
        offsets.append(offsets[-1] + len(raw))

    raw_headings = []
    comment_states = []
    fence = None
    in_comment = False
    paragraph_start = None
    for index, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if in_comment:
            if "-->" not in line:
                continue
            line, in_comment = _strip_html_comments(line, True)
            if not line.strip():
                continue
        marker = _FENCE.fullmatch(line)
        if fence is not None:
            if (
                marker and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence) and not marker[2].strip()
            ):
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            paragraph_start = None
            continue
        line, in_comment = _strip_html_comments(line, False)
        heading_in_comment = in_comment
        heading = _ATX_HEADING.fullmatch(line)
        underline = _SETEXT_UNDERLINE.fullmatch(line)
        if heading:
            text = re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", heading[2] or "").strip()
            raw_headings.append((len(heading[1]), text, index, index + 1))
            comment_states.append(heading_in_comment)
            paragraph_start = None
        elif underline and paragraph_start is not None:
            text = " ".join(piece.strip() for piece in lines[paragraph_start:index])
            raw_headings.append((1 if underline[1][0] == "=" else 2, text, paragraph_start, index + 1))
            comment_states.append(False)
            paragraph_start = None
        elif not line.strip() or line.startswith(("    ", "\t")) or (
            line.lstrip().startswith((">", "<")) or _MARKDOWN_LIST_MARKER.match(line)
        ):
            paragraph_start = None
        elif paragraph_start is None:
            paragraph_start = index

    stack = []
    end_lines = [len(lines)] * len(raw_headings)
    for position in range(len(raw_headings) - 1, -1, -1):
        level, _, heading_line, _ = raw_headings[position]
        while stack and stack[-1][0] > level:
            stack.pop()
        if stack:
            end_lines[position] = stack[-1][1]
        stack.append((level, heading_line))

    result = [
        (level, text, offsets[heading_line], offsets[content_line], offsets[end_line])
        for (level, text, heading_line, content_line), end_line in zip(raw_headings, end_lines)
    ]
    return result, comment_states


def _scan_markdown_headings(body: str) -> list:
    """Scan headings and return (level, title, heading_start, content_start, section_end)."""
    headings, _ = _scan_markdown_headings_with_state(body)
    return headings


def markdown_sections(body: str, title: str) -> Tuple[list, list]:
    """Return heading names and matching source sections, preserving line endings."""
    headings = _scan_markdown_headings(body)
    sections = [
        body[heading_start:section_end]
        for _, heading, heading_start, _, section_end in headings
        if heading == title
    ]
    return [heading for _, heading, _, _, _ in headings], sections


def extract_template_h2_sections(template_body: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Extract required H2 headings and any duplicate names from a template body."""
    expected = []
    seen = set()
    duplicates = []
    for level, title, _, _, _ in _scan_markdown_headings(template_body):
        if level != 2:
            continue
        cleaned = title.strip()
        if not cleaned or _PLACEHOLDER_ONLY.fullmatch(cleaned):
            continue
        if cleaned in seen:
            if cleaned not in duplicates:
                duplicates.append(cleaned)
        else:
            seen.add(cleaned)
            expected.append(cleaned)
    return tuple(expected), tuple(duplicates)


def _has_substantive_content(section_body: str, *, starts_in_comment: bool = False) -> bool:
    fence = None
    in_comment = starts_in_comment
    for raw in section_body.splitlines():
        line = raw.rstrip("\r\n")
        if in_comment:
            if "-->" not in line:
                continue
            line, in_comment = _strip_html_comments(line, True)
            if not line.strip():
                continue
        if fence is not None:
            marker = _FENCE.fullmatch(line)
            if (
                marker and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence) and not marker[2].strip()
            ):
                fence = None
                continue
            if line.strip():
                return True
            continue
        marker = _FENCE.fullmatch(line)
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            continue
        line, in_comment = _strip_html_comments(line, False)
        stripped = line.strip()
        if not stripped:
            continue
        if _PLACEHOLDER_ONLY.fullmatch(stripped):
            continue
        if _ATX_SUBHEADING.fullmatch(line):
            continue
        if _HORIZONTAL_RULE.fullmatch(line):
            continue
        inner = line
        while True:
            leading = inner.lstrip(" \t")
            if leading.startswith(">"):
                inner = leading[1:]
                continue
            bullet = _MARKDOWN_LIST_MARKER.match(leading)
            if bullet:
                inner = leading[bullet.end():]
                if inner.startswith(("[ ]", "[x]", "[X]")) and (len(inner) == 3 or inner[3].isspace()):
                    inner = inner[3:]
                continue
            break
        candidate = inner.strip()
        if (
            not candidate
            or _PLACEHOLDER_ONLY.fullmatch(candidate)
            or _ATX_SUBHEADING.fullmatch(candidate)
            or _HORIZONTAL_RULE.fullmatch(candidate)
        ):
            continue
        return True
    return False


def validate_body_against_template(body_md: str, expected_sections: Iterable[str]) -> dict:
    """Validate required H2 completeness, uniqueness and non-empty substantive content."""
    expected = tuple(expected_sections)
    headings, comment_states = _scan_markdown_headings_with_state(body_md)
    matches = defaultdict(list)
    for (level, title, _, content_start, section_end), starts_in_comment in zip(headings, comment_states):
        if level == 2:
            matches[title.strip()].append((body_md[content_start:section_end], starts_in_comment))

    missing = []
    empty = []
    duplicate = []
    for name in expected:
        found = matches.get(name, [])
        if not found:
            missing.append(name)
            continue
        if len(found) > 1:
            duplicate.append(name)
        if any(not _has_substantive_content(content, starts_in_comment=state) for content, state in found):
            empty.append(name)
    return {
        "ok": not (missing or empty or duplicate),
        "missing_sections": missing,
        "empty_sections": empty,
        "duplicate_sections": duplicate,
        "expected_sections": list(expected),
    }


def _has_invalid_relative_path_segments(parts: Iterable[str]) -> bool:
    return any(part in ("", ".", "..") for part in parts)


def validate_kit_asset_rel_path(raw: object) -> Optional[Tuple[str, str]]:
    """Return (error_code, message) if a kit asset relative path is invalid, else None."""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        return ("INVALID_ARGUMENT", "template_files entries must be nonempty strings without NUL")
    if raw != raw.strip():
        return ("INVALID_ARGUMENT", "template_files entries must not have leading or trailing whitespace")
    if raw.startswith("/") or "\\" in raw or "//" in raw:
        return ("PATH_BOUNDARY_VIOLATION", "template_files path must be a relative path inside _assets/")
    trimmed = raw[:-1] if raw.endswith("/") else raw
    parts = trimmed.split("/")
    if _has_invalid_relative_path_segments(parts):
        return ("PATH_BOUNDARY_VIOLATION", "template_files path must stay within _assets/")
    if parts[0] != ASSETS_ROOT or trimmed in (ASSETS_ROOT, KIT_ASSETS_DIR):
        return (
            "PATH_BOUNDARY_VIOLATION",
            "template_files path must point to a file or subdirectory inside _assets/",
        )
    return None


def validate_tool_entrypoint_rel_path(raw: object) -> Optional[Tuple[str, str]]:
    """Return a sanitized (error_code, message) for an invalid tool entrypoint."""
    if not isinstance(raw, str) or not raw or raw != raw.strip() or _ASCII_CONTROL.search(raw):
        return (
            "INVALID_ARGUMENT",
            "tool_entrypoint must be a nonempty string without surrounding whitespace or ASCII control characters",
        )
    if (
        raw.startswith("~")
        or "\\" in raw
        or _WINDOWS_DRIVE_PREFIX.search(raw)
        or _has_invalid_relative_path_segments(raw.split("/"))
    ):
        return ("PATH_BOUNDARY_VIOLATION", "tool_entrypoint must point to a relative file path inside tools_root")
    return None


def file_extension(raw_path: str) -> Optional[str]:
    name = raw_path.rstrip("/").rsplit("/", 1)[-1]
    if not name or name.startswith(".") or "." not in name:
        return None
    ext = name.rsplit(".", 1)[1]
    return ext.lower() if _FORMAT_EXT.fullmatch(ext) else None


def infer_file_format(raw_paths: Iterable[str], existing_is_dir: Optional[Dict[str, bool]] = None) -> str:
    """Infer kit file_format using the frozen SPEC priority order."""
    paths = list(raw_paths)
    dir_flags = existing_is_dir or {}
    if any(dir_flags.get(path) is True for path in paths):
        return "bundle"
    if any(path.endswith("/") for path in paths):
        return "bundle"
    extensions = set()
    for path in paths:
        ext = file_extension(path)
        if ext:
            extensions.add(ext)
    if len(extensions) >= 2:
        return "multi"
    if len(extensions) == 1:
        return next(iter(extensions))
    return "unknown"


def resolve_kit_format(declared: str, inferred: str) -> Tuple[str, bool]:
    """Return (effective_file_format, has_mismatch)."""
    effective = declared or inferred
    mismatch = bool(declared and inferred != "unknown" and declared.lower() != inferred.lower())
    return effective, mismatch
