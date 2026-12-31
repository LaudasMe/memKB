"""Build a read-only report from the current Vault and committed usage statistics."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import kb_store, usage_stats
from .runtime import MemKBError, RuntimePaths, resolve_runtime_paths

WINDOW_DAYS = {"30d": 30, "90d": 90}
DOC_TYPES = kb_store.DOC_TYPES
_OBSERVATION_PERIOD = timedelta(days=usage_stats.OBSERVATION_DAYS)
_GOVERNANCE_LABELS = {
    "active": "活跃知识",
    "identity_pending": "身份连续性待确认",
    "observation_unknown": "观察时间未知",
    "observation_pending": "观察期未满",
    "candidates": "满 90 天未记录到读取",
}
_STATUS_LABELS = {
    "not_started": "统计尚未启用，首次符合统计条件且写入成功的 kb_read 后开始统计。",
    "corrupt": "统计库损坏，读取指标不可用。",
    "vault_mismatch": "统计库属于另一个 Vault，读取指标不可用。",
    "unavailable": "统计库暂时无法读取，读取指标不可用。",
    "clock_invalid": "统计时间异常，读取指标不可用。",
    "vault_incomplete": "Vault 扫描失败或缺少必要目录，读取指标不可用。",
    "warming_up": "正在积累观察记录，读取指标可用。",
    "ready": "已满 90 天，读取指标和治理分档可用。",
}
_MARKER_LABELS = {
    "path_identity": "按路径统计",
    "unmarked_formal": "状态未填写",
    "kit_card": "kit 说明卡，不代表附件复用",
}
_SCOPE = (
    "按 UTC 自然日统计当前范围内合格正式笔记的成功 kb_read。"
    "统计范围不包括 kb_search 摘要阅读、Obsidian 直接阅读、文件浏览和直接复用附件，也可能偶发漏记。"
    "未记录到读取无法证明笔记没有被使用。应急、年度等资料需要人工判断。"
)


def _note_row(note):
    markers = []
    if not note.doc_id:
        markers.append("path_identity")
    if note.effective_status == "unmarked_formal":
        markers.append("unmarked_formal")
    if note.doc_type == "kit":
        markers.append("kit_card")
    return {
        "rel_path": note.rel_path,
        "title": note.title,
        "doc_type": note.doc_type,
        "markers": markers,
    }


def _read_metrics(stats, formal_notes, as_of_utc, window):
    source_counts = dict.fromkeys(usage_stats.CLIENTS, 0)
    window_counts = Counter()
    active_days = defaultdict(set)
    governance_reads = set()
    day = as_of_utc.date()
    last_day = day.isoformat()
    first_day = (day - timedelta(days=WINDOW_DAYS[window] - 1)).isoformat()
    governance_start = (day - timedelta(days=usage_stats.OBSERVATION_DAYS - 1)).isoformat()
    for row in stats.daily_reads:
        key = row["note_key"]
        if key not in formal_notes:
            continue
        source_counts[row["client"]] += row["read_count"]
        if first_day <= row["day"] <= last_day:
            window_counts[key] += row["read_count"]
            active_days[key].add(row["day"])
        if governance_start <= row["day"] <= last_day:
            governance_reads.add(key)

    oldest = datetime.min.replace(tzinfo=timezone.utc)
    keys = sorted(window_counts)
    keys.sort(
        key=lambda key: (
            len(active_days[key]), window_counts[key], stats.observations[key]["last_read_at"] or oldest,
        ),
        reverse=True,
    )
    ranking = []
    for key in keys:
        last_read = stats.observations[key]["last_read_at"]
        ranking.append({
            **_note_row(formal_notes[key]),
            "read_count": window_counts[key],
            "active_days": len(active_days[key]),
            "last_read_at": usage_stats.utc_isoformat(last_read) if last_read is not None else None,
        })
    return source_counts, ranking, governance_reads


def _governance_group(note, observation, has_recent_read, as_of_utc):
    last_read = observation.get("last_read_at")
    if has_recent_read or (last_read is not None and as_of_utc - last_read < _OBSERVATION_PERIOD):
        return "active"
    if not note.doc_id:
        return "identity_pending"

    first_observed = observation.get("first_observed_formal_at")
    if first_observed is None:
        return "observation_unknown"
    if as_of_utc - first_observed < _OBSERVATION_PERIOD:
        return "observation_pending"
    return "candidates"


def build_report(
    paths: RuntimePaths, *, as_of_utc: datetime, window: str = "30d", doc_type: Optional[str] = None,
) -> dict:
    """Read the Vault without synchronizing the index and query statistics once."""
    if resolve_runtime_paths() != paths:
        raise MemKBError("CONFIG_CONFLICT", "Workspace changed before statistics inspection")
    as_of_utc = as_of_utc.astimezone(timezone.utc)
    stats = usage_stats.check_health(paths, as_of_utc=as_of_utc, include_reads=True)
    status = stats.status
    diagnostic = stats.message
    try:
        vault = kb_store.scan_vault(paths, stable=True)
        scan_problem = ", ".join(vault.missing_directories)
    except (MemKBError, OSError) as error:
        vault = None
        scan_problem = str(error)
    if resolve_runtime_paths() != paths:
        raise MemKBError("CONFIG_CONFLICT", "Workspace changed during statistics inspection")
    complete = vault is not None and not vault.missing_directories
    if not complete and (status == "not_started" or status in usage_stats.READABLE_STATUSES):
        status = "vault_incomplete"
        diagnostic = scan_problem

    formal_notes = {}
    duplicate_ids = defaultdict(list)
    if complete:
        for entry in vault.notes:
            note = entry.note
            if note.has_duplicate_id:
                duplicate_ids[note.doc_id].append(note.rel_path)
            if usage_stats.classify_eligibility(note) == "formal" and (
                doc_type is None or note.doc_type == doc_type
            ):
                formal_notes[usage_stats.note_key(note)] = note

    source_counts = dict.fromkeys(usage_stats.CLIENTS)
    ranking = []
    governance = {key: [] for key in _GOVERNANCE_LABELS}
    if status in usage_stats.READABLE_STATUSES:
        source_counts, ranking, governance_reads = _read_metrics(stats, formal_notes, as_of_utc, window)
        if status == "ready":
            for key, note in sorted(formal_notes.items(), key=lambda item: item[1].rel_path):
                group = _governance_group(
                    note, stats.observations.get(key, {}), key in governance_reads, as_of_utc,
                )
                governance[group].append(_note_row(note))

    tracking_since = stats.tracking_since
    return {
        "status": status,
        "status_message": _STATUS_LABELS[status],
        "diagnostic": diagnostic or None,
        "as_of_utc": usage_stats.utc_isoformat(as_of_utc),
        "tracking_since": usage_stats.utc_isoformat(tracking_since) if tracking_since is not None else None,
        "observed_days": (
            (as_of_utc - tracking_since).days
            if tracking_since is not None and stats.status in usage_stats.READABLE_STATUSES else None
        ),
        "observation_required_days": usage_stats.OBSERVATION_DAYS,
        "formal_note_count": len(formal_notes) if complete else None,
        "window": window,
        "doc_type": doc_type,
        "scope": _SCOPE,
        "source_counts_scope": "当前范围内正式笔记在统计启用后的累计正式读取，cli 含人工和维护读取",
        "source_counts": source_counts,
        "active_ranking": ranking,
        "governance": governance,
        "duplicate_ids": [
            {"id": note_id, "rel_paths": sorted(rel_paths)}
            for note_id, rel_paths in sorted(duplicate_ids.items())
        ],
    }


def _display(value):
    if value is None:
        return "不可用"
    text = str(value)
    return "".join(
        character if character.isprintable() else character.encode("unicode_escape").decode("ascii")
        for character in text
    )


def _format_note(row):
    labels = "".join(f" [{_MARKER_LABELS[marker]}]" for marker in row["markers"])
    return f'{_display(row["rel_path"])} · {_display(row["title"])}{labels}'


def format_text(report: dict) -> str:
    """Render the same selected rows and metrics that the CLI returns as JSON."""
    observed_days = report["observed_days"]
    progress = "不可用" if observed_days is None else f'{observed_days} / {report["observation_required_days"]} 天'
    lines = [
        f'统计状态 {report["status"]} · {report["status_message"]}',
        f'统计时间 {report["as_of_utc"]}',
        f'统计范围 {report["doc_type"] or "全部类型"} · 正式笔记 {_display(report["formal_note_count"])} 篇',
        f'观察起点 {_display(report["tracking_since"])} · 已观察 {progress}',
        report["scope"],
        "",
        f'分端总读数（{report["source_counts_scope"]}）',
        " · ".join(f"{client} {_display(count)}" for client, count in report["source_counts"].items()),
        "",
        f'读取活跃榜（近 {WINDOW_DAYS[report["window"]]} 个 UTC 自然日）',
    ]
    if report["diagnostic"]:
        lines.insert(1, f'诊断 {_display(report["diagnostic"])}')
    if report["status"] not in usage_stats.READABLE_STATUSES:
        lines.append("读取指标不可用。")
    elif not report["active_ranking"]:
        lines.append("所选窗口内没有正式读取记录。")
    for row in report["active_ranking"]:
        lines.append(f'  {_format_note(row)} · 活跃 {row["active_days"]} 天 · 读取 {row["read_count"]} 次')

    lines.extend(("", "治理分档（近 90 天，全部来源）"))
    if report["status"] == "ready":
        for key, rows in report["governance"].items():
            lines.append(f"{_GOVERNANCE_LABELS[key]}（{len(rows)} 篇）")
            lines.extend(f"  {_format_note(row)}" for row in rows)
    else:
        lines.append("当前未生成治理分档。")

    if report["duplicate_ids"]:
        lines.extend(("", "Vault 重复 ID（相关笔记已排除）"))
        for conflict in report["duplicate_ids"]:
            paths = " · ".join(_display(path) for path in conflict["rel_paths"])
            lines.append(f'  {_display(conflict["id"])} · {paths}')
    return "\n".join(lines)
