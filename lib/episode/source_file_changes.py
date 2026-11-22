"""Inserting, replacing, editing, deleting and reordering whole-source files (ADR 0097).

A file change only affects cut episodes whose source range touches that file, and does not require replanning from
episode 1. After source ranges are remapped by :mod:`lib.episode.source_remap`, episodes fall into six categories:

- **Shift only**: the text is unchanged; the offsets of the source range or its position in episode order changed;
- **Source changed** (split into with and without artifacts): text within the range changed; take the mapped range
  and mark stale;
- **Retired**: the whole range was deleted and it has artifacts: becomes an episode without source, marked stale,
  moved to the end of the episode order in original relative order;
- **Removed outright**: the whole range was deleted and it has no artifacts;
- **Script plan stale due to kind change**: the source kind was changed on replace; cut episodes starting in this
  file that already have a script plan.

When a file was changed outside the service (the recorded source fingerprint or snapshot does not match the current
text), :func:`accept_external_source_change` runs the same remapping with the snapshot as the old text and the
current text as the new text; after confirmation it updates the ledger, fingerprints and snapshots, leaving the file
itself untouched.

When episodes are affected, the command writes nothing and returns the affected episode list and its ``revision``;
after the creator confirms, the call is repeated with the ``revision``, and it only executes when the list
recomputed under the lock matches the confirmed one. When no episodes are affected it executes directly.
``dry_run`` only computes the list without writing, so callers can check before executing whether episodes to be
retired or removed have tasks in flight.

On reorder, cut episodes are arranged by their new source position, and episodes from other sources follow the
nearest cut episode before them in episode order (the anchor rule of ADR 0032); those with no cut episode before
them stay at the front.

Replace, edit and reorder first check whether the file was changed outside the service and refuse if so; delete is
not restricted.
Writing the source, ledger, derived episode files and snapshots is done under the same project lock and undone as a
whole on failure.

整本源文文件的插入、替换、编辑、删除与调序（ADR 0097）。

文件改动只影响原文范围触及这个文件的切出集，不要求从第 1 集起重新规划。原文范围按
:mod:`lib.episode.source_remap` 重映射后，各集分六类：

- **只平移**：文字没变，原文范围的偏移或在播出顺序里的先后变了；
- **原文有变化**（分有产物、没产物两类）：范围内文字变了，取映射后的范围并标 stale；
- **退下**：整段被删、已有产物，转为无原文的集，标 stale，按原相对顺序移到播出顺序末尾；
- **直接移除**：整段被删、没有产物；
- **因改类型而 stale 的脚本规划**：替换时改了源文件类型，起点在这个文件、已有脚本规划的切出集。

文件在服务之外被改动过（已记录的源文指纹或快照与当前文本不符）时，:func:`accept_external_source_change` 以快照为旧文本、
当前文本为新文本走同一套重映射，确认后更新账本、指纹与快照，文件本身不动。

有受影响的集时，命令不写入，返回受影响集清单与它的 ``revision``；创作者确认后带上 ``revision`` 重新调用，
锁内重算的清单与确认过的一致才执行。没有受影响的集时直接执行。``dry_run`` 只算清单、不写入，供调用方在执行前
检查要退下或移除的集有没有在途任务。

调序时切出集按新的源文位置排列，其他来源的集跟着播出顺序中前面最近的那个切出集走（ADR 0032 的锚点规则），
前面没有切出集的留在最前。

替换、编辑与调序先核对文件有没有在服务之外被改动过，改动过时拒绝，删除不受限。
写源文、账本、派生集文件与快照在同一把项目锁内完成，失败时整体撤销。
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from lib.episode.episode_ids import episode_display_name
from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    SourceDoc,
    SourceSpan,
    compute_source_fingerprints,
    episodes_with_products,
    normalize_source_text,
    parse_positive_episode_num,
    parse_source_range,
    source_range_value,
    well_formed_ledger_entries,
)
from lib.episode.episode_paths import episode_source_path
from lib.episode.episode_source_commands import register_whole_source_file
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    SOURCE_SNAPSHOTS_DIR,
    WHOLE_SOURCE_FILES_KEY,
    SourceOrigin,
    changed_outside_service,
    cut_episode_placements,
    cut_episode_source_files,
    discover_sources,
    is_cut_episode,
    read_source_snapshot,
    remove_whole_source_file,
    span_text,
    sync_source_snapshots,
    whole_source_files,
)
from lib.episode.source_kinds import (
    SourceKind,
    record_whole_source_file_kind,
    source_kind_applies,
    whole_source_file_kind,
)
from lib.episode.source_remap import (
    RangeRemap,
    remap_for_delete,
    remap_for_edit,
    remap_for_insert,
    remap_for_move,
)
from lib.episode.source_trash import trash_source_file
from lib.script import script_review

if TYPE_CHECKING:
    from lib.project.project_manager import ProjectManager

logger = logging.getLogger(__name__)

MoveDirection = Literal["up", "down"]


class SourceFileChangeError(ValueError):
    """Change to a whole-source file rejected; ``code`` is a stable reason code that entry points map to status codes and copy. Nothing was written.

    整本源文文件的改动被拒；``code`` 是稳定的原因码，入口据此映射状态码与文案。没有写入。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SourceFileImpact:
    """Episodes affected by one file change (episode IDs, in episode order before the change). / 一次文件改动波及的集（集 ID，按改动前的播出顺序）。"""

    shifted: list[int] = field(default_factory=list)
    changed_with_products: list[int] = field(default_factory=list)
    changed_without_products: list[int] = field(default_factory=list)
    retired: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    kind_stale: list[int] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not any(self.to_dict().values())

    def to_dict(self) -> dict[str, list[int]]:
        return {
            "shifted": list(self.shifted),
            "changed_with_products": list(self.changed_with_products),
            "changed_without_products": list(self.changed_without_products),
            "retired": list(self.retired),
            "removed": list(self.removed),
            "kind_stale": list(self.kind_stale),
        }


@dataclass(frozen=True)
class SourceFileChangeOutcome:
    """Command result. When ``applied`` is False nothing has been written, awaiting confirmation with ``revision``.

    命令结果。``applied`` 为 False 时没有任何写入，等待带 ``revision`` 确认。"""

    applied: bool
    impact: SourceFileImpact
    #: Version of this affected-episode list; sent back as is on confirmation. / 这份受影响集清单的版本；确认时原样带回。
    revision: str


@dataclass
class _Change:
    """Derivation result of one file change. The derivation is read-only; ``commit`` rewrites the source file and the whole-source manifest after confirmation.

    一次文件改动的推演结果。推演只读；``commit`` 在确认之后改写源文件与整本源文清单。"""

    #: Whole-source file order after the change (readable files only), used to order cut episodes by source position.
    #: 改动后的整本源文文件顺序（只含可读的文件），用来给切出集排源文位置。
    docs: list[SourceDoc]
    remaps: list[RangeRemap]
    #: Rewrite the source file and the whole-source manifest; every change to a file on disk registers its undo in ``undo``.
    #: 改写源文件与整本源文清单；每改一处盘上文件都把撤销登记进 ``undo``。
    commit: Callable[[dict[str, Any], ExitStack], None]
    #: Files whose content changed: recorded source fingerprints are updated or removed accordingly. / 内容变了的文件：已记录的源文指纹随之更新或去掉。
    touched: list[str] = field(default_factory=list)
    #: True on reorder: cut episodes are rearranged in episode order by their new source position. / 调序时为 True：切出集按新的源文位置重新排列播出顺序。
    reorder: bool = False
    #: Kind changed on replace: the script plans of cut episodes starting in this file that already have a script plan become stale.
    #: 替换时改了类型：起点在这个文件、已有脚本规划的切出集的脚本规划判 stale。
    kind_change: tuple[str, SourceKind] | None = None


# Reading
# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def _filename_rel(project: Mapping[str, Any], filename: str) -> str:
    rel = f"source/{filename}"
    if "/" in filename or "\\" in filename or rel not in whole_source_files(project):
        raise SourceFileChangeError("source_file_not_found", f"The whole source has no such file: {filename}")
    return rel


def _entries(project: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = well_formed_ledger_entries(project)
    if entries is None:
        raise SourceFileChangeError(
            "ledger_invalid", "Episode ledger has an invalid shape; whole-source files cannot be changed"
        )
    return entries


def _spans(project: Mapping[str, Any], docs: list[SourceDoc]) -> dict[int, SourceSpan]:
    """Source ranges of cut episodes that can be placed in the whole source (an end beyond the file length is already clipped to the end of the file).

    能落进整本源文的切出集的原文范围（终点超出文件长度时已截到文件末尾）。"""
    return {
        episode: SourceSpan(
            source_file=docs[p.file_index].rel_path,
            start=p.start,
            end_file=docs[p.end_file_index].rel_path,
            end=p.end,
        )
        for episode, p in cut_episode_placements(project, docs).items()
    }


def _require_doc(docs: list[SourceDoc], rel: str) -> SourceDoc:
    doc = next((doc for doc in docs if doc.rel_path == rel), None)
    if doc is None:
        raise SourceFileChangeError("source_file_unreadable", f"Source file is not readable UTF-8 text: {rel}")
    return doc


def _check_fingerprint(project_dir: Path, project: Mapping[str, Any], doc: SourceDoc) -> None:
    """Reject when the file was changed outside the service and the episode ledger has not been updated yet. / 文件在服务之外被改动过、还没有更新分集账本时拒绝。"""
    if changed_outside_service(project_dir, project, doc):
        raise SourceFileChangeError("source_changed", f"Source file was changed outside the service: {doc.rel_path}")


def _require_text(text: str) -> str:
    normalized = normalize_source_text(text)
    if not normalized.strip():
        raise SourceFileChangeError("source_text_empty", "Source file cannot be empty; delete the file to remove it")
    return normalized


# Affected episodes
# ---------------------------------------------------------------------------
# 受影响集
# ---------------------------------------------------------------------------


def _order_after(
    entries: Sequence[Mapping[str, Any]], change: _Change, impact_groups: Mapping[str, set[int]]
) -> list[int]:
    """Episode order after the change (episode IDs), excluding retired and removed episodes; retired episodes are appended at the end separately.

    改动后的播出顺序（集 ID），不含退下与移除的集；退下的集另接在末尾。"""
    positions = {
        remap.episode: (
            [doc.rel_path for doc in change.docs].index(remap.after.source_file),
            remap.after.start,
        )
        for remap in change.remaps
        if remap.after is not None
    }
    head: list[int] = []
    groups: list[list[int]] = []
    for entry in entries:
        episode = parse_positive_episode_num(entry.get("episode"))
        if episode is None or episode in impact_groups["retired"] or episode in impact_groups["removed"]:
            continue
        if episode in positions:
            groups.append([episode])
        elif groups:
            groups[-1].append(episode)
        else:
            head.append(episode)
    if change.reorder:
        groups.sort(key=lambda group: positions[group[0]])
    return [*head, *(episode for group in groups for episode in group)]


def _impact(
    project_dir: Path, project: Mapping[str, Any], entries: list[dict[str, Any]], change: _Change
) -> tuple[SourceFileImpact, list[int]]:
    """The affected episode list, plus the episode order after the change (excluding retired and removed episodes).

    受影响集清单，以及改动后的播出顺序（不含退下与移除的集）。"""
    with_products = episodes_with_products(project_dir, entries)
    by_episode = {remap.episode: remap for remap in change.remaps}
    groups: dict[str, set[int]] = {key: set() for key in SourceFileImpact().to_dict()}
    for remap in change.remaps:
        has_products = remap.episode in with_products
        if remap.after is None:
            groups["retired" if has_products else "removed"].add(remap.episode)
        elif remap.text_changed:
            groups["changed_with_products" if has_products else "changed_without_products"].add(remap.episode)
    order = _order_after(entries, change, groups)
    before = [
        episode
        for entry in entries
        if (episode := parse_positive_episode_num(entry.get("episode"))) is not None and episode in order
    ]
    for index, episode in enumerate(order):
        if any(episode in groups[key] for key in ("changed_with_products", "changed_without_products")):
            continue
        remap = by_episode.get(episode)
        moved = remap is not None and remap.after != remap.before
        if moved or set(order[:index]) != set(before[: before.index(episode)]):
            groups["shifted"].add(episode)
    if change.kind_change is not None:
        rel, _kind = change.kind_change
        settled = set().union(*(groups[key] for key in ("changed_with_products", "changed_without_products")))
        for remap in change.remaps:
            if remap.after is None or remap.after.source_file != rel or remap.episode in settled:
                continue
            plan = script_review.script_plan_path(project_dir, dict(project), remap.episode)
            if plan is not None and plan.is_file():
                groups["kind_stale"].add(remap.episode)
    ledger_order = [
        episode for entry in entries if (episode := parse_positive_episode_num(entry.get("episode"))) is not None
    ]
    impact = SourceFileImpact(
        **{key: [episode for episode in ledger_order if episode in members] for key, members in groups.items()}
    )
    return impact, order


def _revision(operation: Mapping[str, Any], impact: SourceFileImpact) -> str:
    payload = json.dumps({"operation": operation, "impact": impact.to_dict()}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# Commit
# ---------------------------------------------------------------------------
# 提交
# ---------------------------------------------------------------------------


def _restore_file(path: Path, content: bytes | None) -> None:
    if content is None:
        # on undo, remove a file that did not exist before the transaction
        path.unlink(missing_ok=True)  # hard-delete: rollback -- 撤销时移除事务前不存在的文件
    else:
        path.write_bytes(content)


def _remember(path: Path, undo: ExitStack) -> None:
    """Record the current content of ``path`` to restore on undo. / 登记 ``path`` 现在的内容，撤销时恢复。"""
    undo.callback(_restore_file, path, path.read_bytes() if path.is_file() and not path.is_symlink() else None)


def _write_text(path: Path, text: str, undo: ExitStack) -> None:
    if path.is_symlink():
        raise SourceFileChangeError("episode_source_symlink", f"File is a symlink; refusing to write: {path.name}")
    _remember(path, undo)
    path.write_text(text, encoding="utf-8", newline="\n")


def _sync_snapshots(
    project_dir: Path, project: Mapping[str, Any], docs: list[SourceDoc], touched: Iterable[str], undo: ExitStack
) -> None:
    snapshot_dir = project_dir / SOURCE_SNAPSHOTS_DIR
    if snapshot_dir.is_dir() and not snapshot_dir.is_symlink():
        for path in snapshot_dir.iterdir():
            if path.is_file() and not path.is_symlink():
                _remember(path, undo)
    for doc in docs:
        _remember(snapshot_dir / Path(doc.rel_path).name, undo)
    sync_source_snapshots(project_dir, project, {doc.rel_path: doc.text for doc in docs}, refreshed=set(touched))


def _record_fingerprints(project: dict[str, Any], docs: list[SourceDoc], touched: Iterable[str]) -> None:
    """Changed files: recorded fingerprints are updated to the new text's fingerprint; files removed from the whole source have their records removed.

    改动过的文件：已记录指纹的更新为新文本的指纹；移出整本源文的去掉记录。"""
    raw = project.get(SOURCE_FINGERPRINTS_KEY)
    if not isinstance(raw, Mapping):
        return
    recorded = dict(raw)
    current = compute_source_fingerprints(docs)
    for rel in touched:
        if rel not in current:
            recorded.pop(rel, None)
        elif rel in recorded:
            recorded[rel] = current[rel]
    project[SOURCE_FINGERPRINTS_KEY] = recorded


def _apply(
    project_dir: Path,
    project: dict[str, Any],
    entries: list[dict[str, Any]],
    change: _Change,
    impact: SourceFileImpact,
    order: list[int],
    undo: ExitStack,
) -> None:
    by_id = {parse_positive_episode_num(entry.get("episode")): entry for entry in entries}
    changed = {*impact.changed_with_products, *impact.changed_without_products}
    for remap in change.remaps:
        if remap.after is not None and remap.after != remap.before:
            after = remap.after
            by_id[remap.episode]["source_range"] = source_range_value(
                after.source_file, after.start, after.end_file, after.end
            )
    for episode in changed:
        script_review.mark_ledger_stale(project_dir, project, by_id[episode], episode)
    retired: list[dict[str, Any]] = []
    for episode in impact.retired:
        entry = by_id[episode]
        entry[SOURCE_ORIGIN_FIELD] = SourceOrigin.NONE.value
        entry.pop("source_range", None)
        script_review.mark_ledger_stale(project_dir, project, entry, episode)
        retired.append(entry)
    project["episodes"] = [*(by_id[episode] for episode in order), *retired]

    docs = discover_sources(project_dir, project)
    texts = {doc.rel_path: doc.text for doc in docs}
    rels = [doc.rel_path for doc in docs]
    for remap in change.remaps:
        if remap.episode in changed and remap.after is not None:
            text = span_text(texts, rels, remap.after)
            if text is None:
                raise SourceFileChangeError(
                    "conflict", f"Episode (id={remap.episode}) source range does not fit the changed whole source"
                )
            _write_text(episode_source_path(project_dir, remap.episode), text, undo)
    for episode in [*impact.retired, *impact.removed]:
        path = episode_source_path(project_dir, episode)
        if path.is_file() and not path.is_symlink():
            _remember(path, undo)
            # derived episode source retired after the whole source changed; can be regenerated from the episode ledger
            path.unlink()  # hard-delete: derived -- 整本源文变化后退下的派生集原文，可由分集账本重新生成
    _sync_snapshots(project_dir, project, docs, change.touched, undo)
    _record_fingerprints(project, docs, change.touched)


def _run(
    pm: ProjectManager,
    project_name: str,
    operation: Mapping[str, Any],
    plan: Callable[[Path, dict[str, Any]], _Change],
    *,
    revision: str | None,
    dry_run: bool = False,
) -> SourceFileChangeOutcome:
    """Derive the change and compute affected episodes under the project lock; commit when confirmed (or when no episodes are affected). With ``dry_run``, only compute, no writes.

    在项目锁内推演改动、算受影响集；确认过（或没有受影响的集）时提交。``dry_run`` 时只算不写。"""
    project_dir = pm.get_project_path(project_name)
    with pm.locked_source_registration(project_name) as (_source_dir, project, undo):
        entries = _entries(project)
        change = plan(project_dir, project)
        impact, order = _impact(project_dir, project, entries, change)
        current = _revision(operation, impact)
        if dry_run or (not impact.is_empty and revision != current):
            return SourceFileChangeOutcome(applied=False, impact=impact, revision=current)
        change.commit(project, undo)
        _apply(project_dir, project, entries, change, impact, order, undo)
    logger.info(
        "Whole-book source file changed: project %s, %s, affected %s", project_name, dict(operation), impact.to_dict()
    )
    return SourceFileChangeOutcome(applied=True, impact=impact, revision=current)


# Commands
# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _plan_rewrite(
    filename: str, text: str, *, replace: bool, source_kind: SourceKind | None = None
) -> Callable[[Path, dict[str, Any]], _Change]:
    def plan(project_dir: Path, project: dict[str, Any]) -> _Change:
        rel = _filename_rel(project, filename)
        docs = discover_sources(project_dir, project)
        _check_fingerprint(project_dir, project, _require_doc(docs, rel))
        remaps = remap_for_edit(docs, _spans(project, docs), rel=rel, new_text=text)
        kind_change = None
        if (
            source_kind is not None
            and source_kind_applies(project)
            and whole_source_file_kind(project, rel) != source_kind
        ):
            kind_change = (rel, source_kind)

        def commit(p: dict[str, Any], undo: ExitStack) -> None:
            if replace:
                # Replace upload: the old file goes into the project trash together with the original upload, which no longer corresponds to the new content.
                # 替换上传：旧文件连同原始上传件进项目回收站，原始上传件不再对应新内容。
                trash_source_file(project_dir, rel, undo)
            _write_text(project_dir / rel, text, undo)
            if source_kind is not None:
                record_whole_source_file_kind(p, rel, source_kind)

        new_docs = [SourceDoc(rel_path=rel, text=text) if doc.rel_path == rel else doc for doc in docs]
        return _Change(docs=new_docs, remaps=remaps, commit=commit, touched=[rel], kind_change=kind_change)

    return plan


def edit_whole_source_file(
    pm: ProjectManager,
    project_name: str,
    filename: str,
    text: str,
    *,
    revision: str | None = None,
    dry_run: bool = False,
) -> SourceFileChangeOutcome:
    """Edit the full text of the whole-source file ``source/<filename>``: remap the cut episodes touching it by aligning the text before and after the change.

    编辑整本源文文件 ``source/<filename>`` 的全文：按改动前后的对齐重映射触及它的切出集。"""
    normalized = _require_text(text)
    operation = {"action": "edit", "file": filename, "text": _text_digest(normalized)}
    plan = _plan_rewrite(filename, normalized, replace=False)
    return _run(pm, project_name, operation, plan, revision=revision, dry_run=dry_run)


def replace_whole_source_file(
    pm: ProjectManager,
    project_name: str,
    filename: str,
    text: str,
    *,
    source_kind: SourceKind | None = None,
    revision: str | None = None,
    dry_run: bool = False,
) -> SourceFileChangeOutcome:
    """Replace the whole-source file ``source/<filename>`` with new content: its position and file name are kept, and its kind stays unchanged when omitted.

    Remapping is the same as for edit. When the kind changed, cut episodes starting in this file that already have a
    script plan go into "script plan stale due to kind change".
    The old file is moved into the project trash together with its original backup.

    用新内容替换整本源文文件 ``source/<filename>``：保留它的位置与文件名，类型缺省时不变。

    重映射与编辑相同。改了类型时，起点在这个文件、已有脚本规划的切出集归入「因改类型而 stale 的脚本规划」。
    旧文件连同原件备份移入项目回收站。
    """
    normalized = _require_text(text)
    operation = {"action": "replace", "file": filename, "text": _text_digest(normalized), "kind": source_kind}
    plan = _plan_rewrite(filename, normalized, replace=True, source_kind=source_kind)
    return _run(pm, project_name, operation, plan, revision=revision, dry_run=dry_run)


def delete_whole_source_file(
    pm: ProjectManager, project_name: str, filename: str, *, revision: str | None = None, dry_run: bool = False
) -> SourceFileChangeOutcome:
    """Delete the whole-source file ``source/<filename>``: equivalent to deleting all its text and then removing it from the whole-source manifest; the file and its original backup are moved into the project trash.

    It can be deleted even if the file was changed outside the service. When the file is already missing on disk or
    cannot be read, cut episodes whose source range start or end is recorded in it are handled as entirely deleted (its
    length cannot be read, and parts extending into other files are not kept either).

    删除整本源文文件 ``source/<filename>``：等同于删掉它的全部文字，再移出整本源文清单，文件与原件备份移入项目回收站。

    文件在服务之外被改动过时同样可以删除。文件在盘上已缺失或读不出时，原文范围起点或终点记在它里面的切出集
    整段按删除处理（读不到它的长度，跨进别的文件的部分也不保留）。
    """

    def plan(project_dir: Path, project: dict[str, Any]) -> _Change:
        rel = _filename_rel(project, filename)
        docs = discover_sources(project_dir, project)
        spans = _spans(project, docs)
        if any(doc.rel_path == rel for doc in docs):
            remaps = remap_for_delete(docs, spans, rel=rel)
        else:
            remaps = [RangeRemap(episode=e, before=s, after=s, text_changed=False) for e, s in spans.items()]
            remaps.extend(
                RangeRemap(episode=episode, before=span, after=None, text_changed=True)
                for entry in _entries(project)
                if (episode := parse_positive_episode_num(entry.get("episode"))) is not None
                and episode not in spans
                and is_cut_episode(entry)
                and (span := parse_source_range(entry)) is not None
                and rel in (span.source_file, span.end_file)
            )

        def commit(p: dict[str, Any], undo: ExitStack) -> None:
            remove_whole_source_file(p, rel)
            trash_source_file(project_dir, rel, undo)

        return _Change(docs=[doc for doc in docs if doc.rel_path != rel], remaps=remaps, commit=commit, touched=[rel])

    return _run(pm, project_name, {"action": "delete", "file": filename}, plan, revision=revision, dry_run=dry_run)


def move_whole_source_file(
    pm: ProjectManager,
    project_name: str,
    filename: str,
    *,
    direction: MoveDirection,
    revision: str | None = None,
    dry_run: bool = False,
) -> SourceFileChangeOutcome:
    """Move the whole-source file ``source/<filename>`` up or down one place in the manifest.

    The cut episodes in it move as a block in episode order and are not marked stale; episodes crossing the moved
    file's boundary keep only the part still contiguous in the file where they start.

    把整本源文文件 ``source/<filename>`` 在清单里上移或下移一位。

    其中的切出集在播出顺序里整块跟着走，不标 stale；跨过被移动文件边界的集只保留起点所在文件里仍相连的部分。
    """

    def plan(project_dir: Path, project: dict[str, Any]) -> _Change:
        rel = _filename_rel(project, filename)
        files = whole_source_files(project)
        index = files.index(rel)
        other = index - 1 if direction == "up" else index + 1
        if not 0 <= other < len(files):
            raise SourceFileChangeError(
                "move_out_of_range",
                f"{filename} is already {'first' if direction == 'up' else 'last'} in the whole source"
            )
        docs = discover_sources(project_dir, project)
        for doc in docs:
            if doc.rel_path in (rel, files[other]):
                _check_fingerprint(project_dir, project, doc)
        new_files = list(files)
        new_files[index], new_files[other] = new_files[other], new_files[index]
        by_rel = {doc.rel_path: doc for doc in docs}
        new_docs = [by_rel[f] for f in new_files if f in by_rel]
        spans = _spans(project, docs)
        if rel in by_rel:
            remaps = remap_for_move(docs, spans, rel=rel, new_index=[d.rel_path for d in new_docs].index(rel))
        else:
            remaps = [RangeRemap(episode=e, before=s, after=s, text_changed=False) for e, s in spans.items()]

        def commit(p: dict[str, Any], _undo: ExitStack) -> None:
            raw = p.get(WHOLE_SOURCE_FILES_KEY)
            items = list(raw) if isinstance(raw, list) else []
            positions = {item.get("source_file"): i for i, item in enumerate(items) if isinstance(item, Mapping)}
            a, b = positions[rel], positions[files[other]]
            items[a], items[b] = items[b], items[a]
            p[WHOLE_SOURCE_FILES_KEY] = items

        return _Change(docs=new_docs, remaps=remaps, commit=commit, reorder=True)

    operation = {"action": "move", "file": filename, "direction": direction}
    return _run(pm, project_name, operation, plan, revision=revision, dry_run=dry_run)


def accept_external_source_change(
    pm: ProjectManager,
    project_name: str,
    filename: str,
    *,
    revision: str | None = None,
    dry_run: bool = False,
) -> SourceFileChangeOutcome:
    """Update the episode ledger for the whole-source file ``source/<filename>`` that was changed outside the service.

    Align with the snapshot as the old text and the current text as the new text, remap the cut episodes touching it;
    the confirmation protocol is the same as for edit; after execution the fingerprint and snapshot are replaced with the
    current text.
    Rejected when the file has not been changed (``source_not_changed``). When the file has cut episodes but no snapshot,
    there is nothing to align against (``source_snapshot_missing``); the only options are deleting this file or
    resetting episode planning.

    更新在服务之外被改动过的整本源文文件 ``source/<filename>`` 的分集账本。

    以快照为旧文本、当前文本为新文本对齐，重映射触及它的切出集，确认协议与编辑相同；执行后指纹与快照换成当前文本。
    文件没有改动过时拒绝（``source_not_changed``）。文件里有切出集却没有快照时无从对齐（``source_snapshot_missing``），
    只能删除这个文件或重置分集规划。
    """

    def plan(project_dir: Path, project: dict[str, Any]) -> _Change:
        rel = _filename_rel(project, filename)
        docs = discover_sources(project_dir, project)
        doc = _require_doc(docs, rel)
        if not changed_outside_service(project_dir, project, doc):
            raise SourceFileChangeError("source_not_changed", f"Source file was not changed outside the service: {rel}")
        snapshot = read_source_snapshot(project_dir, rel)
        if snapshot is None:
            if rel in cut_episode_source_files(project):
                raise SourceFileChangeError(
                    "source_snapshot_missing", f"Source file has no snapshot; cannot realign: {rel}"
                )
            snapshot = doc.text
        old_docs = [SourceDoc(rel_path=rel, text=snapshot) if d.rel_path == rel else d for d in docs]
        remaps = remap_for_edit(old_docs, _spans(project, old_docs), rel=rel, new_text=doc.text)

        def commit(_p: dict[str, Any], _undo: ExitStack) -> None:
            pass

        return _Change(docs=docs, remaps=remaps, commit=commit, touched=[rel])

    def current_digest() -> str:
        path = pm.get_project_path(project_name) / "source" / filename
        try:
            return _text_digest(normalize_source_text(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            return ""

    operation = {"action": "accept_external", "file": filename, "text": current_digest()}
    return _run(pm, project_name, operation, plan, revision=revision, dry_run=dry_run)


def insert_whole_source_file(
    pm: ProjectManager,
    project_name: str,
    write: Callable[[Path, ExitStack], str],
    *,
    index: int | None,
    source_kind: SourceKind | None = None,
    revision: str | None = None,
) -> tuple[SourceFileChangeOutcome, str | None]:
    """Insert a new file at position ``index`` of the whole-source manifest (appended at the end by default); returns the result and the registered project-relative path.

    ``write(source_dir, undo)`` writes the new file after confirmation and returns its project-relative path, registering
    the write's undo in ``undo``. When the insertion point falls inside an episode spanning files, the new file belongs
    to that episode and that episode's source changed; otherwise no episode is touched and it executes directly.

    在整本源文清单第 ``index`` 位插入一个新文件（缺省接在末尾），返回结果与登记的项目相对路径。

    ``write(source_dir, undo)`` 在确认之后写出新文件并返回它的项目相对路径，写入的撤销登记进 ``undo``。插入处落在一个
    跨文件的集内部时，新文件归这一集，这一集的原文有变化；否则不动任何集，直接执行。
    """
    written: dict[str, str] = {}

    def plan(project_dir: Path, project: dict[str, Any]) -> _Change:
        files = whole_source_files(project)
        position = len(files) if index is None else min(max(index, 0), len(files))
        docs = discover_sources(project_dir, project)
        readable = {doc.rel_path for doc in docs}
        doc_index = sum(1 for rel in files[:position] if rel in readable)
        remaps = remap_for_insert(docs, _spans(project, docs), index=doc_index)

        def commit(p: dict[str, Any], undo: ExitStack) -> None:
            rel = write(project_dir / "source", undo)
            register_whole_source_file(p, rel, index=position, source_kind=source_kind)
            written["rel"] = rel

        return _Change(docs=docs, remaps=remaps, commit=commit)

    operation = {"action": "insert", "index": index}
    outcome = _run(pm, project_name, operation, plan, revision=revision)
    return outcome, written.get("rel")


# Confirmation list
# ---------------------------------------------------------------------------
# 确认清单
# ---------------------------------------------------------------------------

_IMPACT_LINES = (
    ("shifted", "source_file_impact_shifted"),
    ("changed_with_products", "source_file_impact_changed_with_products"),
    ("changed_without_products", "source_file_impact_changed_without_products"),
    ("retired", "source_file_impact_retired"),
    ("removed", "source_file_impact_removed"),
    ("kind_stale", "source_file_impact_kind_stale"),
)


def render_source_file_impact_text(
    impact: Mapping[str, Iterable[int]], project: Mapping[str, Any], translate: Callable[..., str]
) -> str:
    """Render the affected episode list by category as confirmation text: episodes are referred to by title or episode position. The Web confirmation dialog only shows this text.

    把受影响集清单按类渲染成确认文本：集以标题或播出位置指称。Web 确认框只呈现这份文本。"""

    def name(episode: int) -> str:
        return episode_display_name(project, episode, translate)

    separator = translate("manual_split_impact_separator")
    return "\n".join(
        translate(line_key, episodes=separator.join(name(episode) for episode in episodes))
        for key, line_key in _IMPACT_LINES
        if (episodes := list(impact.get(key) or ()))
    )


__all__ = [
    "MoveDirection",
    "SourceFileChangeError",
    "SourceFileChangeOutcome",
    "SourceFileImpact",
    "accept_external_source_change",
    "delete_whole_source_file",
    "edit_whole_source_file",
    "insert_whole_source_file",
    "move_whole_source_file",
    "render_source_file_impact_text",
    "replace_whole_source_file",
]
