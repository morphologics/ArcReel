"""分集规划重置：把账本中切自整本源文的集退回未规划状态的逃生口。

只动切出集：自带原文与无原文的集不占用整本源文，两种重置都原样保留它们的条目、集文件与下游产物，
相对顺序不变（见 ``docs/adr/0031``）。

账本坐标绑定具体源文内容，源文被替换或账本被写坏后，规划入口会因坐标越界 / 范围无效而永久失败。
全量重置（不指定集）是这种局面的唯一出路：**零前置校验**——旧坐标无效时也能继续，账本处于任何
损坏状态都必须执行成功，执行后切出集不再占用整本源文、源文指纹与快照清除，``plan_episodes`` 可从头
重新规划。

部分重置（指定播出顺序中第一个切出集之外的某个切出集）保留账本里它之前的集、清除它及其后的切出集，
与全量重置相反，走**前置校验**：全部已记录源文指纹须与当前源文一致，且保留段的 ``source_range`` 须
落在当前源文界内、沿源文位置前进——任一不满足都无法安全推算「保留到哪、退回到哪」，直接拒绝执行
（账本不改动）并指引改用全量重置。接续规划的起点由账本推导，随之退到保留段最后一个切出集的结尾。

被清除的切出集按被替换的旧集处理：有产物的（账本标 consumed，或磁盘上已有剧本 / script_plan）转为无原文的集、
标 stale，产物与产物清单里的登记都仍归它，按原相对顺序移到播出顺序末尾；没有产物的移出账本。两种重置都不回退
项目历史最高号（``lib.episode.episode_ids``）：被清除的集 ID 不再分配，重新规划出的集取新 ID，旧 ID 的产物不会
被新集认领。

本模块刻意不依赖 :class:`lib.backends.text_generator.TextGenerator`：重置不调模型，
逃生口不能因供应商未配置而失效。写入与 ``EpisodePlanner`` 共用同一把项目锁
（``ProjectManager.update_project``），提交纪律一致。

被清除的切出集的集文件按「是否可从账本重造」分流：逐个比对集文件与账本切片的字节，
一致时删除；无法重造的文件改名留底。下游产物（剧本 JSON、
script_plan 中间文件、媒体）一律不删，产物清单不动。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.artifacts.formal_write import formal_write_transaction
from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    discover_episode_file_aliases,
    discover_product_episode_nums,
    has_downstream_products,
    mismatched_source_fingerprints,
    parse_episode_num,
    parse_source_range,
)
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    SourceOrigin,
    archive_episode_file_path,
    discover_sources,
    episode_entry,
    first_cut_episode_id,
    is_cut_episode,
    source_snapshot_transaction_paths,
    span_text,
    sync_source_snapshots,
    whole_source_files,
)
from lib.project.project_manager import ProjectManager
from lib.script import script_review

logger = logging.getLogger(__name__)


class EpisodeResetError(RuntimeError):
    """Episode planning reset failed."""


class EpisodeResetConflictError(EpisodeResetError):
    """The ledger was modified concurrently during the reset (consumed episodes outside the confirmation list appeared); the commit was rejected."""


@dataclass
class ResetConfirmationRequired:
    """The reset affects consumed episodes and runs only after explicit confirmation (``confirm_consumed=True``).

    When this object is returned, nothing has been written. The fields let the caller tell the user truthfully which
    episodes and files are affected (POSIX paths relative to the project root).
    """

    consumed_episodes: list[int]
    archived_files: list[str] = field(default_factory=list)
    retired_episodes: list[int] = field(default_factory=list)
    removed_episodes: list[int] = field(default_factory=list)
    deleted_files: list[str] = field(default_factory=list)


@dataclass
class EpisodeResetResult:
    """Reset result: the episode numbers handled and where the files went (POSIX paths relative to the project root)."""

    removed_episodes: list[int]
    deleted_files: list[str]
    archived_files: list[tuple[str, str]]
    consumed_episodes: list[int]
    #: Episodes that became episodes without source, marked stale and moved to the end of the episode order (with artifacts).
    retired_episodes: list[int] = field(default_factory=list)


@dataclass
class _ResetPlan:
    """Handling plan from one scan: affected episode numbers, consumed episode numbers, file delete/backup lists."""

    episode_nums: list[int]
    consumed: list[int]
    deletes: list[Path]
    archives: list[Path]


_FULL_RESET_HINT = "use a full reset without episode_id instead"


def _matches_derived_bytes(path: Path, expected: bytes | None) -> bool:
    if expected is None or path.is_symlink():
        return False
    try:
        return path.read_bytes() == expected
    except OSError:
        return False


def _scan(project_dir: Path, project: Mapping[str, Any], *, retained: frozenset[int] = frozenset()) -> _ResetPlan:
    """Scan the ledger and disk to produce the handling plan. Read-only: does not change arguments or touch files.

    The consumed decision takes the union of ledger status and disk artifacts: with a corrupt ledger ``ledger_status``
    is not necessarily trustworthy, and script / script_plan artifacts on disk are the hard evidence that "this episode
    has been consumed".

    ``retained`` are the episode IDs of the part kept by a partial reset (empty for a full reset): the retained part's
    ledger entries, derived files and downstream artifacts do not take part in this scan; they neither count toward the
    consumed decision nor become delete/backup candidates.
    """
    raw_episodes = project.get("episodes")
    entries: dict[int, Mapping[str, Any]] = {}
    # A corrupt ledger may contain several entries for the same episode number (e.g. the first planned and a later one consumed, or the first with
    # source_range and a later one without): taking only the first would lose the evidence carried by later ones, so both the consumed decision and
    # the "can the file be rebuilt from the ledger" decision aggregate all entries per episode number rather than only looking at the one kept by
    # setdefault
    entries_by_num: dict[int, list[Mapping[str, Any]]] = {}
    consumed_by_ledger_status: set[int] = set()
    # The episodes container itself may be corrupted into a non-list value (e.g. a truthy scalar): reset promises zero pre-checks,
    # so this case is treated as an empty ledger rather than raising; the escape hatch itself must not crash
    for entry in raw_episodes if isinstance(raw_episodes, list) else []:
        if not isinstance(entry, Mapping):
            continue
        num = parse_episode_num(entry.get("episode"))
        if num is None:
            continue
        if entry.get("ledger_status") == "consumed":
            consumed_by_ledger_status.add(num)
        entries.setdefault(num, entry)
        entries_by_num.setdefault(num, []).append(entry)

    _assert_source_directory_safe(project_dir)
    texts = {doc.rel_path: doc.text for doc in discover_sources(project_dir, project)}
    order = whole_source_files(project)
    episode_file_aliases = discover_episode_file_aliases(project_dir)
    # Orphan downstream artifact candidate numbers (no ledger entry, no source/episode_N.txt, but scripts/ or drafts/
    # still has artifacts for the episode) are themselves direct evidence that "the episode has been consumed": has_downstream_products only accepts
    # the canonical path computed by episode_script_relpath and cannot recognize padding alias file names that discover_product_episode_nums
    # already matched loosely by regex (e.g. episode_01.json), so they must be included in the decision separately
    product_nums = discover_product_episode_nums(project_dir)
    consumed: list[int] = []
    deletes: list[Path] = []
    archives: list[Path] = []

    def _in_scope(num: int) -> bool:
        """Whether the episode number falls within the scope of this handling.

        For a full reset the retained part is empty, so any parseable episode number (including 0 or negative numbers
        written by a corrupt ledger) is in scope and is not quietly left behind in the "cleared" ledger.
        """
        return num not in retained

    # Take the union of ledger entries, derived files on disk and downstream artifacts on disk:
    # - Orphan episode files (no matching ledger entry) are handled too: they cannot prove they are rebuildable from the ledger, so they are backed up,
    #   and after the reset no episode files that do not match the ledger are left in source/
    # - Orphan downstream artifacts are also included in the consumed decision, otherwise they would bypass confirmation and be cleared directly
    for num in sorted(set(entries) | set(episode_file_aliases) | product_nums):
        if not _in_scope(num):
            continue
        dupes = entries_by_num.get(num) or [{}]
        # The consumed decision also has to aggregate all duplicate entries: a corrupt ledger may have the first entry pointing to a missing canonical script path
        # and a later entry's script_file pointing to an existing non-canonical path (e.g. scripts/custom_name.json);
        # passing only the first entry kept by setdefault to has_downstream_products would miss it
        is_consumed = (
            num in consumed_by_ledger_status
            or num in product_nums
            or any(has_downstream_products(project_dir, num, dupe) for dupe in dupes)
        )
        if is_consumed:
            consumed.append(num)
        paths = episode_file_aliases.get(num) or []
        if not paths:
            continue
        spans = {parse_source_range(entry) for entry in dupes}
        span = spans.pop() if len(spans) == 1 else None
        content = span_text(texts, order, span) if span is not None else None
        expected = content.encode("utf-8") if content is not None else None
        for path in paths:
            target = deletes if _matches_derived_bytes(path, expected) else archives
            target.append(path)
    episode_nums = [num for num in sorted(entries) if _in_scope(num)]
    return _ResetPlan(episode_nums=episode_nums, consumed=consumed, deletes=deletes, archives=archives)


def _assert_source_directory_safe(project_dir: Path) -> None:
    """Reject a source directory whose children could resolve outside the project."""

    source_dir = project_dir / "source"
    if source_dir.is_symlink() or source_dir.is_junction():
        raise EpisodeResetError("source/ must not be a symlink or directory junction; refusing to handle derived episode files")


def _apply_files(
    project_dir: Path,
    plan: _ResetPlan,
    *,
    archive_targets: Mapping[Path, Path] | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Apply the file handling on disk: delete derived episode files, back up non-derived episode files, clean up the remainder file.

    Any failure raises and aborts the commit (the ledger write is rolled back with it): leftover episode files would not
    match the ledger, so it is better to fail as a whole and let the caller retry. Reset itself is idempotent; rerunning
    self-heals the parts already done.
    """
    # Refuse to handle files when source/ is a symlink or (native Windows) directory junction: such a reparse point would make path resolution
    # under source_dir pass through to directories outside the project, so unlink/rename could act on external files;
    # is_junction() is available from 3.12 and always False on POSIX, consistent with the same check in EpisodePlanner._reconcile_derived_files.
    # A derived episode file that is itself a symlink is not affected: unlink/rename act on the link
    # entry itself, not following the final link component, and dangling links can be cleaned up safely too
    _assert_source_directory_safe(project_dir)
    deleted: list[str] = []
    archived: list[tuple[str, str]] = []
    for path in plan.deletes:
        try:
            # derived episode source deleted by an episode planning reset; can be regenerated from the episode ledger
            path.unlink(missing_ok=True)  # hard-delete: derived -- 分集重置删除的派生集原文，可由分集账本重新生成
        except OSError as exc:
            raise EpisodeResetError(f"failed to delete a derived episode file, reset aborted: {path.name}: {exc}") from exc
        deleted.append(_rel(project_dir, path))
    for path in plan.archives:
        target = archive_targets[path] if archive_targets is not None else archive_episode_file_path(path)
        try:
            path.rename(target)
        except OSError as exc:
            raise EpisodeResetError(f"failed to rename an episode file for archiving, reset aborted: {path.name}: {exc}") from exc
        archived.append((_rel(project_dir, path), _rel(project_dir, target)))
    # The remainder file is not source and does not record planning progress (the start is derived from the ledger); keeping it would only let the user see
    # a stale leftover text under source/ unrelated to the ledger, so it is cleaned up with the reset
    remaining = project_dir / "source" / "_remaining.txt"
    if remaining.is_file():
        try:
            # derived file of unsplit source; can be regenerated from the episode ledger
            remaining.unlink()  # hard-delete: derived -- 未切分原文的派生文件，可由分集账本重新生成
        except OSError as exc:
            raise EpisodeResetError(f"failed to clean up the remaining-text file, reset aborted: {remaining.name}: {exc}") from exc
    return deleted, archived


def _rel(project_dir: Path, path: Path) -> str:
    return path.relative_to(project_dir).as_posix()


@dataclass(frozen=True)
class _PartialReset:
    """Boundary of a partial reset: the retained episode IDs (in episode order) and the normalized full text of the source referenced by the retained part."""

    retained: tuple[int, ...]
    texts: Mapping[str, str]


def _resolve_partial_reset(project_dir: Path, project: Mapping[str, Any], *, episode_id: int) -> _PartialReset:
    """Check the preconditions of a partial reset and return the retained part.

    Ledger order is episode order: entries before ``episode_id`` are the retained part; it and the cut episodes after it
    are cleared. If any condition fails, "how far to keep, where to go back to" cannot be worked out safely, so
    :class:`EpisodeResetError` is raised pointing to a full reset instead; the caller guarantees the ledger is not
    changed when validation fails:

    - The ledger shape must be clean (``episodes`` is a list, entries are all objects, episode IDs are all parseable,
      positive integers and unique); unlike the full reset, a partial reset does not tolerate corruption with "zero
      pre-checks"
    - ``episode_id`` must be in the ledger and not the first episode in episode order (that would be a full reset)
    - All recorded source fingerprints must match the current source (``mismatched_source_fingerprints``, the same
      escape hatch as ``EpisodePlanner``'s commit gate)
    - Cut episodes in the retained part with a trustworthy ``source_range`` must fall within the current length of their
      source file and be non-empty (``start < end``), and advance along source position in episode order: within the
      same source file a later ``start`` is not earlier than the previous ``end``; across source files it moves to a
      later file in the whole-source manifest. Unsplit gaps left between two episodes are valid; overlap or going
      backwards means the ledger is corrupt

    - Cut episodes in the retained part must all have a structurally complete ``source_range``: missing ones are cut
      episodes left by the old flow; if retained they would still block episode planning, which a partial reset cannot
      solve

    Episodes with their own source and episodes without source occupy no source position and are not part of the
    coordinate checks.
    """
    raw_episodes = project.get("episodes")
    if not isinstance(raw_episodes, list):
        raise EpisodeResetError(f"the ledger's episodes field has an unexpected shape, the partial reset boundary cannot be worked out safely; {_FULL_RESET_HINT}")

    ordered: list[tuple[int, Mapping[str, Any]]] = []
    seen: set[int] = set()
    for entry in raw_episodes:
        if not isinstance(entry, Mapping):
            raise EpisodeResetError(f"the ledger has an invalid entry (not an object), the partial reset boundary cannot be worked out safely; {_FULL_RESET_HINT}")
        num = parse_episode_num(entry.get("episode"))
        if num is None:
            raise EpisodeResetError(f"the ledger has an entry whose episode ID cannot be parsed, the partial reset boundary cannot be worked out safely; {_FULL_RESET_HINT}")
        if num < 1:
            raise EpisodeResetError(
                f"the ledger has an invalid episode ID {num} (must be a positive integer), the partial reset boundary cannot be worked out safely; {_FULL_RESET_HINT}"
            )
        if num in seen:
            raise EpisodeResetError(f"the ledger has a duplicate episode ID {num}, the partial reset boundary cannot be worked out safely; {_FULL_RESET_HINT}")
        seen.add(num)
        ordered.append((num, entry))

    boundary = next((index for index, (num, _entry) in enumerate(ordered) if num == episode_id), None)
    if boundary is None:
        raise EpisodeResetError(f"episode ID {episode_id} is not in the ledger, cannot partially reset from here")
    retained = ordered[:boundary]

    current_sources = discover_sources(project_dir, project)
    mismatched = mismatched_source_fingerprints(project.get(SOURCE_FINGERPRINTS_KEY), current_sources)
    if mismatched:
        raise EpisodeResetError(
            f"source files were modified or removed: {', '.join(mismatched)}; the ledger positions refer to the original text before the change, "
            f"so a partial reset is not safe; {_FULL_RESET_HINT}"
        )

    text_by_rel = {doc.rel_path: doc.text for doc in current_sources}
    source_order = {doc.rel_path: idx for idx, doc in enumerate(current_sources)}
    prev: tuple[int, int] | None = None
    for num, entry in retained:
        if not is_cut_episode(entry):
            continue
        span = parse_source_range(entry)
        if span is None:
            raise EpisodeResetError(
                f"episode ID {num} in the retained part is a cut episode without a trusted source range record (source_range), "
                f"so episode planning could not continue after a partial reset; {_FULL_RESET_HINT}"
            )
        first, last = source_order.get(span.source_file), source_order.get(span.end_file)
        start_text, end_text = text_by_rel.get(span.source_file), text_by_rel.get(span.end_file)
        if (
            first is None
            or last is None
            or start_text is None
            or end_text is None
            or last < first
            or not 0 <= span.start <= len(start_text)
            or not 0 <= span.end <= len(end_text)
            or (first == last and span.start >= span.end)
        ):
            length = len(start_text) if start_text is not None else 0
            raise EpisodeResetError(
                f"the source range of episode ID {num} is invalid (source file {span.source_file} current length {length}, "
                f"recorded range [{span.start}, {span.end})), a partial reset is not safe; {_FULL_RESET_HINT}"
            )
        if prev is not None and (first, span.start) < prev:
            raise EpisodeResetError(
                f"the source range of episode ID {num} overlaps or goes back from the previous cut episode in broadcast order, "
                f"the ledger may be corrupt, a partial reset is not safe; {_FULL_RESET_HINT}"
            )
        prev = (last, span.end)

    return _PartialReset(retained=tuple(num for num, _entry in retained), texts=text_by_rel)


def _other_origin_episode_ids(project: Mapping[str, Any]) -> frozenset[int]:
    """Episode IDs of episodes with their own source and without source: neither kind of reset touches them. With a corrupt ledger, computed tolerantly from parseable entries."""
    raw_episodes = project.get("episodes")
    return frozenset(
        num
        for entry in (raw_episodes if isinstance(raw_episodes, list) else [])
        if isinstance(entry, Mapping)
        and not is_cut_episode(entry)
        and (num := parse_episode_num(entry.get("episode"))) is not None
    )


def reset_episode_planning(
    project_path: str | Path,
    *,
    episode_id: int | None = None,
    confirm_consumed: bool = False,
) -> EpisodeResetResult | ResetConfirmationRequired:
    """Reset the episode planning ledger.

    Without ``episode_id`` (or when it is the first cut episode in episode order): full reset, zero pre-checks, must
    succeed whatever state of corruption the ledger is in (see the module docs). With another episode: partial reset,
    keeping the episodes before it in episode order; see the pre-checks of :func:`_resolve_partial_reset`; when they
    fail, the specific reason is named, a full reset is suggested instead, and the ledger is not changed. Cleared
    episode IDs are not allocated again; replanned episodes get new IDs after the historical highest number.

    In both modes, when consumed episodes are affected (ledger marks consumed, or script / script_plan artifacts already
    exist on disk) and ``confirm_consumed`` is not set, it does not run and returns
    :class:`ResetConfirmationRequired` awaiting explicit confirmation; after confirmation it runs, consumed episodes
    become episodes without source and are marked stale, and downstream artifacts and their registrations in the
    artifact manifest are always kept.

    Raises:
        EpisodeResetError: ``episode_id`` is not a positive integer, partial reset pre-checks failed, or
            file handling failed; in all cases the ledger is guaranteed unchanged.
        EpisodeResetConflictError: consumed episodes outside the confirmation list appeared during the reset.




    Raises:
    """
    if episode_id is not None and episode_id < 1:
        raise EpisodeResetError(f"episode_id must be a positive integer, got {episode_id}")

    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)
    project_name = project_dir.name

    # The pre-scan/pre-checks outside the lock only serve two-step confirmation and fast failure: when validation fails or confirmation is needed, return with zero writes,
    # without taking the lock or touching files
    project = pm.load_project(project_name)
    if (
        episode_id is not None
        and (target := episode_entry(project, episode_id)) is not None
        and not is_cut_episode(target)
    ):
        raise EpisodeResetError(f"episode (id={episode_id}) was not cut from the full source text; an episode plan reset can only start from a cut episode")
    partial_from = None if episode_id is None or episode_id == first_cut_episode_id(project) else episode_id

    def _boundary(p: Mapping[str, Any]) -> _PartialReset | None:
        return None if partial_from is None else _resolve_partial_reset(project_dir, p, episode_id=partial_from)

    def _retained(p: Mapping[str, Any], boundary: _PartialReset | None) -> frozenset[int]:
        kept = _other_origin_episode_ids(p)
        return kept | frozenset(boundary.retained) if boundary is not None else kept

    boundary = _boundary(project)
    plan = _scan(project_dir, project, retained=_retained(project, boundary))
    if plan.consumed and not confirm_consumed:
        retired = [num for num in plan.episode_nums if num in plan.consumed and num > 0]
        return ResetConfirmationRequired(
            consumed_episodes=plan.consumed,
            archived_files=[_rel(project_dir, path) for path in plan.archives],
            retired_episodes=retired,
            removed_episodes=[num for num in plan.episode_nums if num not in retired],
            deleted_files=[_rel(project_dir, path) for path in plan.deletes],
        )

    # The result can only be assembled inside the lock (from the actual handling of the rescan inside the lock); it is carried out of the lock via a closure variable
    committed: list[EpisodeResetResult] = []
    commit_plan: _ResetPlan | None = None
    retired_nums: list[int] = []
    snapshot_texts: dict[str, str] = {}
    committed_project: dict[str, Any] = {}

    def _commit(p: dict[str, Any]) -> None:
        nonlocal commit_plan, retired_nums, snapshot_texts
        # Re-validate/re-scan inside the lock: the confirmation list and pre-checks are snapshots from the time of the read outside the lock; meanwhile source files
        # may be changed externally, and new consumed episodes outside the list may appear
        locked_boundary = _boundary(p)
        retained = _retained(p, locked_boundary)
        current = _scan(project_dir, p, retained=retained)
        if any(num not in plan.consumed for num in current.consumed):
            raise EpisodeResetConflictError("new consumed episodes appeared during the reset; confirm again before running it")
        raw_episodes = p.get("episodes")
        consumed = set(current.consumed)
        kept: list[Any] = []
        retired: list[dict[str, Any]] = []
        for entry in raw_episodes if isinstance(raw_episodes, list) else []:
            if not isinstance(entry, Mapping):
                continue
            num = parse_episode_num(entry.get("episode"))
            if num in retained:
                kept.append(entry)
            elif (
                isinstance(entry, dict) and num is not None and num > 0 and num in consumed and num not in retired_nums
            ):
                # Cut episodes with artifacts are handled as replaced old episodes: they become episodes without source, are marked stale, and keep their artifacts and registrations
                entry[SOURCE_ORIGIN_FIELD] = SourceOrigin.NONE.value
                entry.pop("source_range", None)
                script_review.mark_ledger_stale(project_dir, p, entry, num)
                retired.append(entry)
                retired_nums.append(num)
        p["episodes"] = [*kept, *retired]
        if locked_boundary is not None:
            snapshot_texts = dict(locked_boundary.texts)
        else:
            p.pop(SOURCE_FINGERPRINTS_KEY, None)
        commit_plan = current
        committed_project.update(p)

    def _commit_side_effects(_project_file: Path) -> None:
        if commit_plan is None:  # pragma: no cover - update_project calls mutate before on_commit
            raise EpisodeResetError("reset not performed: the file handling plan was not generated")
        _assert_source_directory_safe(project_dir)
        archive_targets = {path: archive_episode_file_path(path) for path in commit_plan.archives}
        remaining = project_dir / "source" / "_remaining.txt"
        transaction_paths = [*commit_plan.deletes, remaining]
        for source, target in archive_targets.items():
            transaction_paths.extend((source, target))
        transaction_paths.extend(source_snapshot_transaction_paths(project_dir, whole_source_files(committed_project)))

        with formal_write_transaction(*transaction_paths):
            deleted, archived = _apply_files(
                project_dir,
                commit_plan,
                archive_targets=archive_targets,
            )
            # Reset does not change the source: files changed outside the service keep their snapshot, to be aligned when the episode ledger is updated
            sync_source_snapshots(project_dir, committed_project, snapshot_texts, refreshed=())
        committed.append(
            EpisodeResetResult(
                removed_episodes=[num for num in commit_plan.episode_nums if num not in retired_nums],
                deleted_files=deleted,
                archived_files=archived,
                consumed_episodes=commit_plan.consumed,
                retired_episodes=list(retired_nums),
            )
        )

    pm.update_project(project_name, _commit, on_commit=_commit_side_effects)
    if not committed:  # pragma: no cover - update_project 必然调用 mutate_fn
        raise EpisodeResetError("reset not performed: the ledger update callback was not called")
    result = committed[0]
    logger.info(
        "episode plan %s reset: project %s, removed %d episodes, %d episodes left without source text, deleted %d derived files, archived %d",
        "fully" if partial_from is None else f"partially (from episode ID {partial_from})",
        project_name,
        len(result.removed_episodes),
        len(result.retired_episodes),
        len(result.deleted_files),
        len(result.archived_files),
    )
    return result


__all__ = [
    "EpisodeResetConflictError",
    "EpisodeResetError",
    "EpisodeResetResult",
    "ResetConfirmationRequired",
    "reset_episode_planning",
]
