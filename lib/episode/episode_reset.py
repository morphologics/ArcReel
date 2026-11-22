"""Episode planning reset: the escape hatch that returns episodes cut from the whole source in the ledger to the unplanned state.

Only cut episodes are touched: episodes with their own source and episodes without source do not occupy the whole
source; both kinds of reset keep their entries, episode files and downstream artifacts as they are, in the same
relative order (see ``docs/adr/0031``).

Ledger coordinates bind to specific source content; once the source is replaced or the ledger is corrupted, the
planning entry point fails permanently due to out-of-bounds coordinates / invalid ranges.
A full reset (no episode given) is the only way out of that situation: **zero pre-checks**: no old coordinates are
read and no ranges parsed; it must succeed whatever state of corruption the ledger is in; afterwards cut episodes
no longer occupy the whole source, source fingerprints and snapshots are cleared, and ``plan_episodes`` can plan
again from scratch.

A partial reset (naming a cut episode other than the first cut episode in episode order) keeps the episodes before
it in the ledger and clears it and the cut episodes after it. Unlike the full reset it runs **pre-checks**: all
recorded source fingerprints must match the current source, and the ``source_range`` of the retained part must fall
within the current source bounds and advance along source position; if any of these fails, "how far to keep, where
to go back to" cannot be worked out safely, so it refuses to run (ledger unchanged) and points to a full reset
instead. The start of continued planning is derived from the ledger and moves back accordingly to the end of the
last cut episode of the retained part.

Cleared cut episodes are handled as replaced old episodes: those with artifacts (ledger marks consumed, or a script /
script_plan already exists on disk) become episodes without source, are marked stale, keep their artifacts and their
registrations in the artifact manifest, and move to the end of the episode order in their original relative order;
those without artifacts are removed from the ledger. Neither kind of reset moves back the project's historical
highest number (``lib.episode.episode_ids``): cleared episode IDs are not allocated again, replanned episodes get
new IDs, and artifacts of old IDs are not claimed by new episodes.

This module deliberately does not depend on :class:`lib.backends.text_generator.TextGenerator`: reset does not call
a model, and the escape hatch must not stop working because no provider is configured. Writes share the same project
lock with ``EpisodePlanner`` (``ProjectManager.update_project``), with the same commit discipline.

Episode files of cleared cut episodes are split by "can it be rebuilt from the ledger": a
``source/episode_N.txt`` with ``source_range`` is derived and is deleted outright; an episode file without
``source_range`` may be an original from an old project (with manual content, no coordinates to rebuild from) and is
renamed as a backup rather than deleted. Downstream artifacts (script JSON, script_plan intermediate files, media)
are never deleted, and the artifact manifest is untouched.

分集规划重置：把账本中切自整本源文的集退回未规划状态的逃生口。

只动切出集：自带原文与无原文的集不占用整本源文，两种重置都原样保留它们的条目、集文件与下游产物，
相对顺序不变（见 ``docs/adr/0031``）。

账本坐标绑定具体源文内容，源文被替换或账本被写坏后，规划入口会因坐标越界 / 范围无效而永久失败。
全量重置（不指定集）是这种局面的唯一出路：**零前置校验**——不读旧坐标、不解析范围，账本处于任何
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

被清除的切出集的集文件按「是否可从账本重造」分流：带 ``source_range`` 的
``source/episode_N.txt`` 是派生物，直接删除；无 ``source_range`` 的集文件可能是
老项目原件（含手工内容，无坐标可重造），改名留底而非删除。下游产物（剧本 JSON、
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
    SOURCE_SNAPSHOTS_DIR,
    SourceOrigin,
    archive_episode_file_path,
    discover_sources,
    episode_entry,
    first_cut_episode_id,
    is_cut_episode,
    source_snapshot_path,
    sync_source_snapshots,
    whole_source_files,
)
from lib.project.project_manager import ProjectManager
from lib.script import script_review

logger = logging.getLogger(__name__)


class EpisodeResetError(RuntimeError):
    """Episode planning reset failed. / 分集规划重置失败。"""


class EpisodeResetConflictError(EpisodeResetError):
    """The ledger was modified concurrently during the reset (consumed episodes outside the confirmation list appeared); the commit was rejected.

    重置期间账本被并发修改（出现确认清单之外的已消费集），提交被拒绝。"""


@dataclass
class ResetConfirmationRequired:
    """The reset affects consumed episodes and runs only after explicit confirmation (``confirm_consumed=True``).

    When this object is returned, nothing has been written. The fields let the caller tell the user truthfully which
    episodes and files are affected (POSIX paths relative to the project root).

    重置波及已消费集，需显式确认（``confirm_consumed=True``）后才执行。

    返回本对象时未发生任何写入。各字段供调用方向用户如实交代受影响的集与文件（相对项目根的 POSIX 路径）。
    """

    consumed_episodes: list[int]
    archived_files: list[str] = field(default_factory=list)
    #: Episodes in the ledger with artifacts that will become episodes without source and be marked stale. / 账本里有产物、会转为无原文的集并标 stale 的集。
    retired_episodes: list[int] = field(default_factory=list)
    #: Episodes in the ledger without artifacts that will be removed from the ledger. / 账本里没有产物、会移出账本的集。
    removed_episodes: list[int] = field(default_factory=list)
    #: Derived episode files that will be deleted. / 会删除的派生集文件。
    deleted_files: list[str] = field(default_factory=list)


@dataclass
class EpisodeResetResult:
    """Reset result: the episode numbers handled and where the files went (POSIX paths relative to the project root).

    重置执行结果：处置的集号与文件处置去向（相对项目根的 POSIX 路径）。"""

    #: Episodes removed from the ledger (no artifacts). / 移出账本的集（没有产物）。
    removed_episodes: list[int]
    deleted_files: list[str]
    archived_files: list[tuple[str, str]]  # (original path, backup path) / (原路径, 留底路径)
    consumed_episodes: list[int]
    #: Episodes that became episodes without source, marked stale and moved to the end of the episode order (with artifacts).
    #: 转为无原文的集并标 stale、移到播出顺序末尾的集（有产物）。
    retired_episodes: list[int] = field(default_factory=list)


@dataclass
class _ResetPlan:
    """Handling plan from one scan: affected episode numbers, consumed episode numbers, file delete/backup lists.

    一次扫描得出的处置计划：受影响集号、已消费集号、文件删除/留底清单。"""

    episode_nums: list[int]
    consumed: list[int]
    deletes: list[Path]
    archives: list[Path]


_FULL_RESET_HINT = "use a full reset without episode_id instead"


def _has_recreatable_source_range(entry: Mapping[str, Any]) -> bool:
    """Whether the entry's source_range carries a coordinate structure sufficient to rebuild the derived file.

    Only checks whether the coordinate structure is complete, without reading the source to check whether values are
    out of bounds: reset has zero pre-checks, and range validity is plan's job. Corrupt entries with an incomplete
    coordinate structure are treated as "not rebuildable", and their episode files are backed up rather than deleted:
    deletion is irreversible, so be conservative when evidence is insufficient.

    entry 的 source_range 是否携带足以重造派生文件的坐标结构。

    只看坐标结构是否完整、不读源文校验数值是否越界——重置零前置校验，范围合法性判断
    是 plan 的职责。坐标结构不完整的损坏条目按「不可重造」处理，其集文件走留底
    而非删除：删除不可逆，证据不足时偏保守。
    """
    return parse_source_range(entry) is not None


def _scan(project_dir: Path, project: Mapping[str, Any], *, retained: frozenset[int] = frozenset()) -> _ResetPlan:
    """Scan the ledger and disk to produce the handling plan. Read-only: does not change arguments or touch files.

    The consumed decision takes the union of ledger status and disk artifacts: with a corrupt ledger ``ledger_status``
    is not necessarily trustworthy, and script / script_plan artifacts on disk are the hard evidence that "this episode
    has been consumed".

    ``retained`` are the episode IDs of the part kept by a partial reset (empty for a full reset): the retained part's
    ledger entries, derived files and downstream artifacts do not take part in this scan; they neither count toward the
    consumed decision nor become delete/backup candidates.

    扫描账本与磁盘得出处置计划。纯读：不改入参、不动文件。

    已消费判定取账本状态与磁盘产物的并集——账本损坏时 ``ledger_status`` 未必可信，
    磁盘上的剧本 / script_plan 产物才是「这一集已经被消费过」的硬证据。

    ``retained`` 是部分重置保留段的集 ID（全量重置为空）：保留段的账本条目、派生文件与
    下游产物不参与本次扫描——它们既不计入已消费判定，也不进入删除/留底候选。
    """
    raw_episodes = project.get("episodes")
    entries: dict[int, Mapping[str, Any]] = {}
    # A corrupt ledger may contain several entries for the same episode number (e.g. the first planned and a later one consumed, or the first with
    # source_range and a later one without): taking only the first would lose the evidence carried by later ones, so both the consumed decision and
    # the "can the file be rebuilt from the ledger" decision aggregate all entries per episode number rather than only looking at the one kept by
    # setdefault
    # 损坏账本可能对同一集号写出多条条目（如首条 planned、后条 consumed，或首条带
    # source_range、后条不带）：只取首条会丢失后条携带的证据，故已消费判定与
    # 「文件是否可从账本重造」判定都按集号聚合全部条目，而非只看被 setdefault 留下的
    # 那一条
    entries_by_num: dict[int, list[Mapping[str, Any]]] = {}
    consumed_by_ledger_status: set[int] = set()
    # The episodes container itself may be corrupted into a non-list value (e.g. a truthy scalar): reset promises zero pre-checks,
    # so this case is treated as an empty ledger rather than raising; the escape hatch itself must not crash
    # episodes 容器本身可能被写坏成非列表值（如 truthy 标量）：重置承诺零前置校验，
    # 这种情形按空账本处理而非抛错，不能让逃生口本身崩溃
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

    episode_file_aliases = discover_episode_file_aliases(project_dir)
    # Orphan downstream artifact candidate numbers (no ledger entry, no source/episode_N.txt, but scripts/ or drafts/
    # still has artifacts for the episode) are themselves direct evidence that "the episode has been consumed": has_downstream_products only accepts
    # the canonical path computed by episode_script_relpath and cannot recognize padding alias file names that discover_product_episode_nums
    # already matched loosely by regex (e.g. episode_01.json), so they must be included in the decision separately
    # 孤儿下游产物候选集号（账本无条目、无 source/episode_N.txt，但 scripts/ 或 drafts/
    # 仍有该集产物）本身就是「该集已消费」的直接证据：has_downstream_products 只认
    # episode_script_relpath 算出的规范路径，无法识别 discover_product_episode_nums 已
    # 靠正则宽松匹配到的 padding 别名文件名（如 episode_01.json），必须单独纳入判定
    product_nums = discover_product_episode_nums(project_dir)
    consumed: list[int] = []
    deletes: list[Path] = []
    archives: list[Path] = []

    def _in_scope(num: int) -> bool:
        """Whether the episode number falls within the scope of this handling.

        For a full reset the retained part is empty, so any parseable episode number (including 0 or negative numbers
        written by a corrupt ledger) is in scope and is not quietly left behind in the "cleared" ledger.

        该集号是否落在本次处置范围内。

        全量重置的保留段为空，任何可解析的集号（含损坏账本写出的 0 或负数）都在范围内，
        不会被悄悄留在「已清空」的账本里。
        """
        return num not in retained

    # Take the union of ledger entries, derived files on disk and downstream artifacts on disk:
    # - Orphan episode files (no matching ledger entry) are handled too: they cannot prove they are rebuildable from the ledger, so they are backed up,
    #   and after the reset no episode files that do not match the ledger are left in source/
    # - Orphan downstream artifacts are also included in the consumed decision, otherwise they would bypass confirmation and be cleared directly
    # 账本条目、磁盘派生文件、磁盘下游产物三者取并集：
    # - 孤儿集文件（账本无对应条目）同样要处置：它无法证明可从账本重造，按留底处理，
    #   重置后 source/ 里不留下与账本对不上的集文件
    # - 孤儿下游产物同样要纳入已消费判定，否则会绕过确认直接清空
    for num in sorted(set(entries) | set(episode_file_aliases) | product_nums):
        if not _in_scope(num):
            continue
        dupes = entries_by_num.get(num) or [{}]
        # The consumed decision also has to aggregate all duplicate entries: a corrupt ledger may have the first entry pointing to a missing canonical script path
        # and a later entry's script_file pointing to an existing non-canonical path (e.g. scripts/custom_name.json);
        # passing only the first entry kept by setdefault to has_downstream_products would miss it
        # 已消费判定同样要聚合全部重复条目：损坏账本可能首条指向缺失的规范剧本路径、
        # 后条的 script_file 指向实际存在的非规范路径（如 scripts/custom_name.json），
        # 只传被 setdefault 留下的首条给 has_downstream_products 会漏判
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
        # The same episode number may have several padding aliases (episode_1.txt / episode_01.txt);
        # all are handled the same way, otherwise unhandled aliases would remain as leftovers in source/.
        # Whether it can be deleted takes the intersection of rebuildability over all duplicate entries of that number: if any entry cannot prove the file
        # can be rebuilt from the ledger, it is treated as not rebuildable; deletion is irreversible, so be conservative when evidence conflicts
        # 同一集号可能存在多个 padding 别名（episode_1.txt / episode_01.txt），
        # 全部按同一处置口径处理，否则未处理的别名会作为残留留在 source/ 里。
        # 判定是否可删除取该集号全部重复条目的可重造性交集：任一条目无法证明文件可
        # 从账本重造，都按无法重造处理——删除是不可逆操作，证据冲突时偏保守
        can_recreate = all(_has_recreatable_source_range(dupe) for dupe in dupes)
        target = deletes if can_recreate else archives
        target.extend(paths)
    episode_nums = [num for num in sorted(entries) if _in_scope(num)]
    return _ResetPlan(episode_nums=episode_nums, consumed=consumed, deletes=deletes, archives=archives)


def _assert_source_directory_safe(project_dir: Path) -> None:
    """Reject a source directory whose children could resolve outside the project."""

    source_dir = project_dir / "source"
    if source_dir.is_symlink() or source_dir.is_junction():
        raise EpisodeResetError(
            "source/ must not be a symlink or directory junction; refusing to handle derived episode files"
        )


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

    落盘文件处置：删派生集文件、留底非派生集文件、清理余文文件。

    失败一律抛错中止提交（账本写回随之回滚）：残留的集文件与账本对不上，宁可整体失败让调用方
    重试。重置本身幂等，重跑即可自愈已完成的部分。
    """
    # Refuse to handle files when source/ is a symlink or (native Windows) directory junction: such a reparse point would make path resolution
    # under source_dir pass through to directories outside the project, so unlink/rename could act on external files;
    # is_junction() is available from 3.12 and always False on POSIX, consistent with the same check in EpisodePlanner._reconcile_derived_files.
    # A derived episode file that is itself a symlink is not affected: unlink/rename act on the link
    # entry itself, not following the final link component, and dangling links can be cleaned up safely too
    # source/ 是符号链接或（Windows 原生）目录联接时拒绝处置：这类 reparse point 会让
    # source_dir 之下的路径解析穿透到项目外目录，unlink/rename 因此可能作用到外部文件；
    # is_junction() 3.12+ 可用、POSIX 上恒为 False，与 EpisodePlanner._reconcile_derived_files
    # 的同类校验保持一致。派生集文件自身是符号链接则不受影响——unlink/rename 操作的是链接
    # 条目本身、不跟随最终一段的链接目标，悬空链接同样能被安全清理
    _assert_source_directory_safe(project_dir)
    deleted: list[str] = []
    archived: list[tuple[str, str]] = []
    for path in plan.deletes:
        try:
            # derived episode source deleted by an episode planning reset; can be regenerated from the episode ledger
            path.unlink(missing_ok=True)  # hard-delete: derived -- 分集重置删除的派生集原文，可由分集账本重新生成
        except OSError as exc:
            raise EpisodeResetError(
                f"failed to delete a derived episode file, reset aborted: {path.name}: {exc}"
            ) from exc
        deleted.append(_rel(project_dir, path))
    for path in plan.archives:
        target = archive_targets[path] if archive_targets is not None else archive_episode_file_path(path)
        try:
            path.rename(target)
        except OSError as exc:
            raise EpisodeResetError(
                f"failed to rename an episode file for archiving, reset aborted: {path.name}: {exc}"
            ) from exc
        archived.append((_rel(project_dir, path), _rel(project_dir, target)))
    # The remainder file is not source and does not record planning progress (the start is derived from the ledger); keeping it would only let the user see
    # a stale leftover text under source/ unrelated to the ledger, so it is cleaned up with the reset
    # 余文文件不是源文，也不记录规划进度（起点由账本推导）；留着只会让用户在 source/ 下
    # 看到一份与账本无关的陈旧剩余正文，随重置一并清理
    remaining = project_dir / "source" / "_remaining.txt"
    if remaining.is_file():
        try:
            # derived file of unsplit source; can be regenerated from the episode ledger
            remaining.unlink()  # hard-delete: derived -- 未切分原文的派生文件，可由分集账本重新生成
        except OSError as exc:
            raise EpisodeResetError(
                f"failed to clean up the remaining-text file, reset aborted: {remaining.name}: {exc}"
            ) from exc
    return deleted, archived


def _rel(project_dir: Path, path: Path) -> str:
    return path.relative_to(project_dir).as_posix()


@dataclass(frozen=True)
class _PartialReset:
    """Boundary of a partial reset: the retained episode IDs (in episode order) and the normalized full text of the source referenced by the retained part.

    部分重置的边界：保留段集 ID（按播出顺序）与保留段所引用源文的规范化全文。"""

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

    校验部分重置的前置条件，返回保留段。

    账本顺序即播出顺序：``episode_id`` 之前的条目是保留段，它及其后的切出集被清除。任一条件
    不满足都会让「保留到哪、退回到哪」无法安全推算，抛 :class:`EpisodeResetError` 并指引
    改用全量重置；调用方保证校验失败时账本不被改动：

    - 账本形状必须干净（``episodes`` 是列表、条目均为对象、集 ID 均可解析、为正整数且
      不重复）——部分重置与全量重置相反，不做「零前置校验」的损坏容忍
    - ``episode_id`` 必须在账本中，且不是播出顺序中的第一集（那是全量重置）
    - 全部已记录源文指纹须与当前源文一致（``mismatched_source_fingerprints``，与
      ``EpisodePlanner`` 的提交门禁同一套逃生口）
    - 保留段里带可信 ``source_range`` 的切出集须落在对应源文件当前长度界内且非空（``start < end``），
      并按播出顺序沿源文位置前进：同一源文件内后一条 ``start`` 不早于前一条 ``end``，跨源文件时
      切到整本源文清单中更靠后的文件。两集之间留下的未切分原文空段是合法的；重叠或倒退说明账本已损坏

    - 保留段里的切出集都须带结构完整的 ``source_range``：缺失的是旧流程留下的切出集，保留下来仍会拦住
      分集规划，部分重置解决不了

    自带原文与无原文的集不占源文位置，不参与坐标校验。
    """
    raw_episodes = project.get("episodes")
    if not isinstance(raw_episodes, list):
        raise EpisodeResetError(
            "the ledger's episodes field has an unexpected shape, the partial reset boundary cannot be worked out "
            f"safely; {_FULL_RESET_HINT}"
        )

    ordered: list[tuple[int, Mapping[str, Any]]] = []
    seen: set[int] = set()
    for entry in raw_episodes:
        if not isinstance(entry, Mapping):
            raise EpisodeResetError(
                "the ledger has an invalid entry (not an object), the partial reset boundary cannot be worked out "
                f"safely; {_FULL_RESET_HINT}"
            )
        num = parse_episode_num(entry.get("episode"))
        if num is None:
            raise EpisodeResetError(
                "the ledger has an entry whose episode ID cannot be parsed, the partial reset boundary cannot be "
                f"worked out safely; {_FULL_RESET_HINT}"
            )
        if num < 1:
            raise EpisodeResetError(
                f"the ledger has an invalid episode ID {num} (must be a positive integer), the partial reset boundary cannot be "
                f"worked out safely; {_FULL_RESET_HINT}"
            )
        if num in seen:
            raise EpisodeResetError(
                f"the ledger has a duplicate episode ID {num}, the partial reset boundary cannot be worked out safely; "
                f"{_FULL_RESET_HINT}"
            )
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
            f"source files were modified or removed: {', '.join(mismatched)}; the ledger positions refer to the original "
            f"text before the change, so a partial reset is not safe; {_FULL_RESET_HINT}"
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
    """Episode IDs of episodes with their own source and without source: neither kind of reset touches them. With a corrupt ledger, computed tolerantly from parseable entries.

    自带原文与无原文的集 ID：两种重置都不动它们。账本损坏时按可解析的条目容忍计算。"""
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

    重置分集规划账本。

    不给 ``episode_id``（或它是播出顺序中的第一个切出集）：全量重置，零前置校验，账本处于任何
    损坏状态都必须执行成功（见模块文档）。给出其他集：部分重置，保留播出顺序中它之前的集，
    见 :func:`_resolve_partial_reset` 的前置校验；校验不通过时指名具体原因并指引改用全量
    重置，账本不被改动。被清除的集 ID 不会被再次分配，重新规划出的集取历史最高号之后的新 ID。

    两种模式都对波及已消费集（账本标 consumed 或磁盘已有剧本 / script_plan 产物）且未
    ``confirm_consumed`` 时不执行，返回 :class:`ResetConfirmationRequired` 等待
    显式确认；确认后执行，已消费集转为无原文的集并标 stale，下游产物与产物清单里的登记一律保留。

    Raises:
        EpisodeResetError: ``episode_id`` 非正整数、部分重置前置校验未通过、或
            文件处置失败，均保证账本未被改动。
        EpisodeResetConflictError: 重置期间出现确认清单之外的已消费集。
    """
    if episode_id is not None and episode_id < 1:
        raise EpisodeResetError(f"episode_id must be a positive integer, got {episode_id}")

    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)
    project_name = project_dir.name

    # The pre-scan/pre-checks outside the lock only serve two-step confirmation and fast failure: when validation fails or confirmation is needed, return with zero writes,
    # without taking the lock or touching files
    # 锁外预扫描/前置校验只为二段确认与快速失败服务：校验不通过或需要确认时零写入返回，
    # 不进锁、不碰文件
    project = pm.load_project(project_name)
    if (
        episode_id is not None
        and (target := episode_entry(project, episode_id)) is not None
        and not is_cut_episode(target)
    ):
        raise EpisodeResetError(
            f"episode (id={episode_id}) was not cut from the full source text; an episode plan reset can only start "
            "from a cut episode"
        )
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
    # 结果只能在锁内（按锁内复扫的实际处置）拼出，用闭包变量带回锁外
    committed: list[EpisodeResetResult] = []
    commit_plan: _ResetPlan | None = None
    retired_nums: list[int] = []
    snapshot_texts: dict[str, str] = {}
    committed_project: dict[str, Any] = {}

    def _commit(p: dict[str, Any]) -> None:
        nonlocal commit_plan, retired_nums, snapshot_texts
        # Re-validate/re-scan inside the lock: the confirmation list and pre-checks are snapshots from the time of the read outside the lock; meanwhile source files
        # may be changed externally, and new consumed episodes outside the list may appear
        # 锁内重新校验/重新扫描：确认清单与前置校验都是锁外读取时刻的快照，期间源文件
        # 可能被外部改动、也可能出现清单之外的新消费集
        locked_boundary = _boundary(p)
        retained = _retained(p, locked_boundary)
        current = _scan(project_dir, p, retained=retained)
        if any(num not in plan.consumed for num in current.consumed):
            raise EpisodeResetConflictError(
                "new consumed episodes appeared during the reset; confirm again before running it"
            )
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
                # 有产物的切出集按被替换的旧集处理：转为无原文的集、标 stale，产物与登记仍归它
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
        snapshot_dir = project_dir / SOURCE_SNAPSHOTS_DIR
        if snapshot_dir.is_dir() and not snapshot_dir.is_symlink():
            transaction_paths.extend(path for path in snapshot_dir.iterdir() if path.is_file())
        transaction_paths.extend(
            source_snapshot_path(project_dir, rel) for rel in whole_source_files(committed_project)
        )

        with formal_write_transaction(*transaction_paths):
            deleted, archived = _apply_files(
                project_dir,
                commit_plan,
                archive_targets=archive_targets,
            )
            # Reset does not change the source: files changed outside the service keep their snapshot, to be aligned when the episode ledger is updated
            # 重置不改源文：在服务之外改动过的文件保留快照，留待更新分集账本时对齐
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
    if not committed:  # pragma: no cover - update_project always calls mutate_fn / update_project 必然调用 mutate_fn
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
