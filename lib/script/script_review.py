"""脚本规划的路径、内容指纹、确认状态与持锁写盘。"""

from __future__ import annotations

import enum
import hashlib
import json
import logging
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from arcreel_market_core.validation_messages import ValidationMessage
from lib.artifacts.formal_write import formal_write_transaction, project_metadata_lock
from lib.episode.episode_paths import (
    REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME,
    SCRIPT_PLAN_FILENAMES,
    episode_drafts_dir,
    episode_script_filename,
)
from lib.infra.content_digest import canonical_json_digest, prefixed, unprefixed
from lib.infra.json_io import atomic_write_json, load_json_or_none
from lib.infra.path_safety import try_safe_join
from lib.infra.validation_messages import default_translate
from lib.project import project_trash
from lib.project.project_activity import record_project_activity
from lib.project.project_change_hints import emit_project_change_hint
from lib.project.project_manager import ProjectManager, find_episode, is_reference_video_project
from lib.script.reference_video.duration_migration import migrate_unit_durations
from lib.script.script_editor import ScriptEditError, resolve_items
from lib.script.script_models import get_generated_assets
from lib.script.script_plan_entries import (
    ScriptPlanKind as ScriptPlanKind,
)

if TYPE_CHECKING:
    from lib.artifacts.artifact_manifest import ArtifactBasis

logger = logging.getLogger(__name__)

#: Content review status: not_applicable = the episode doesn't use the gate; no_script_plan = applicable but no script_plan produced;
#: pending_review = script_plan produced but not confirmed (or content changed after confirmation); confirmed = confirmed (converted to the final script).
ReviewStatus = Literal["not_applicable", "no_script_plan", "pending_review", "confirmed"]

#: Field name of the confirmation record on the episode entry: ``{"fingerprint": str, "confirmed_at": ISO8601}``.
REVIEW_FIELD = "script_plan_review"


#: A stale ledger entry records the content fingerprint of the old script_plan at replan submission; a changed live fingerprint proves script_plan was rebuilt per the new ledger.
STALE_SCRIPT_PLAN_REVISION_FIELD = "stale_script_plan_revision"

#: Fact that the script_plan of a stale episode finished rebuilding. The fingerprint may equal the old content, so whether a rebuild ran can't be inferred from content change alone.
STALE_SCRIPT_PLAN_REBUILT_REVISION_FIELD = "stale_script_plan_rebuilt_revision"


def script_plan_spec_for_modes(
    content_mode: str | None,
    generation_mode: str | None,
) -> tuple[ScriptPlanKind | None, str | None]:
    """Resolve the script_plan variant and the final file name along two axes, content type and generation mode; returns (None, None) when there is no structured script_plan (e.g. ad).

    The workflow rules (``workflow_rules``) and the content-confirmation gate (``script_review``) share this function, so the planner's
    ``script_plan_kind`` / ``required_artifact`` and the gate's check path always come from the same source.
    """
    if content_mode not in SCRIPT_PLAN_FILENAMES:
        return None, None
    if generation_mode == "reference_video":
        return "reference_video", REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME
    return cast(ScriptPlanKind, content_mode), SCRIPT_PLAN_FILENAMES[content_mode]


def script_plan_kind(project: dict[str, Any]) -> ScriptPlanKind | None:
    """The project's script_plan variant; None when there is no structured script_plan intermediate state (e.g. ad).

    reference_video is a generation_mode dimension across content_mode (narration / drama both possible), decided first
    by project generation mode; otherwise content_mode falls to drama / narration. A content_mode not in
    SCRIPT_PLAN_FILENAMES (ad) has no script_plan, and reference_video doesn't apply either. The variant is uniquely
    determined by the project's two axes and doesn't vary by episode number.
    """
    content_mode = project.get("content_mode")
    generation_mode = "reference_video" if is_reference_video_project(project) else "storyboard"
    kind, _filename = script_plan_spec_for_modes(
        content_mode if isinstance(content_mode, str) else None,
        generation_mode,
    )
    return kind


def is_applicable(project: dict[str, Any]) -> bool:
    """Whether the gate applies to the project: it has a structured script_plan variant (drama / narration / reference_video)."""
    return script_plan_kind(project) is not None


def script_plan_path(project_path: Path, project: dict[str, Any], episode: int) -> Path | None:
    """Path of the episode's structured script_plan intermediate file; None when the gate doesn't apply."""
    content_mode = project.get("content_mode")
    generation_mode = "reference_video" if is_reference_video_project(project) else "storyboard"
    _kind, filename = script_plan_spec_for_modes(
        content_mode if isinstance(content_mode, str) else None,
        generation_mode,
    )
    if filename is None:
        return None
    return episode_drafts_dir(project_path, episode) / filename


def content_fingerprint_of_data(data: object) -> str:
    """Fingerprint of a parsed JSON object: sha256 of a canonical dump (key order / whitespace changes don't change it).

    Lets callers fingerprint an object already in memory (e.g. a pre-migration snapshot) without a second disk read -- the
    fingerprint must correspond to the very content the caller holds. Same canonicalization as the JSON branch of
    ``content_fingerprint``, only the input changes from a path to a parsed object, so both give the same value for the
    same content.
    """
    return canonical_json_digest(data)


def content_fingerprint(path: Path) -> str | None:
    """script_plan content fingerprint: valid JSON takes the sha256 of a canonical dump (key order / whitespace changes don't change it, only semantic changes do),
    non-JSON degrades to the sha256 of raw bytes; None when the file doesn't exist (FileNotFoundError).

    Only "file does not exist" degrades to None (-> no_script_plan, gate lets through); other OSErrors such as missing
    permission, a directory in its place or transient I/O are all raised, so real file system faults aren't silently
    treated as "script_plan not produced" and wrongly let prompt_authoring through.

    To fingerprint an object already in memory (e.g. a pre-migration snapshot) use ``content_fingerprint_of_data``; don't
    call this function again on the same file -- a concurrent write between two independent reads would be swallowed by
    this function's second read, see its docstring.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return hashlib.sha256(raw).hexdigest()
    return content_fingerprint_of_data(parsed)


def published_revision(fingerprint: str | None) -> str | None:
    """内容指纹对外的 revision 写法：带 ``sha256-v1:`` 前缀，与读取面其余 revision 同一种表示。

    指纹本身（落盘的基线、项目记录）仍是裸 hexdigest；只在交给客户端时加前缀，
    入参经 ``fingerprint_of_revision`` 去前缀后再与指纹比对。
    """
    return prefixed(fingerprint) if fingerprint is not None else None


def fingerprint_of_revision(revision: str | None) -> str | None:
    """Revision sent back by the client -> content fingerprint: both the prefixed and bare hexdigest forms are accepted."""
    return unprefixed(revision) if revision is not None else None


class _UncheckedFingerprint(enum.Enum):
    """``write_script_plan_locked`` 的 ``expected_fingerprint`` 哨兵类型：区分「不做基线比对」与
    「基线是 None（写入方取基线时正式文件不存在）」——两者都要能表达，``None`` 只够表达后者。"""

    TOKEN = 0


#: "No baseline comparison" sentinel: passed when the writer has no baseline (re-split overwriting wholesale, read-modify-write in the same critical section).
UNCHECKED_FINGERPRINT = _UncheckedFingerprint.TOKEN


class ScriptPlanWriteConflict(Exception):
    """Optimistic concurrency conflict on the formal script_plan: the writer's baseline fingerprint differs from the value on disk.

    Carries the value on disk (``current_content``, None for invalid JSON) and both fingerprints, so the editor can render
    a conflict report and merge against the latest content -- the single write exit compares under the lock and raises, so
    the later writer gets this exception instead of silently overwriting the earlier one.
    """

    def __init__(self, *, expected: str | None, actual: str | None, current_content: dict[str, Any] | None):
        super().__init__(f"script_plan concurrency conflict: base fingerprint {expected}, on-disk fingerprint {actual}")
        self.expected = expected
        self.actual = actual
        self.current_content = current_content


def mark_ledger_stale(project_path: Path, project: dict[str, Any], entry: dict[str, Any], episode: int) -> None:
    """Mark an episode's episode planning status as stale, with the current script_plan content fingerprint as the rebuild baseline.

    When an already stale episode is changed again, the baseline is reset and the previous round's rebuild-done record is
    cleared.
    """
    entry["ledger_status"] = "stale"
    path = script_plan_path(project_path, project, episode)
    entry[STALE_SCRIPT_PLAN_REVISION_FIELD] = content_fingerprint(path) if path is not None else None
    entry.pop(STALE_SCRIPT_PLAN_REBUILT_REVISION_FIELD, None)


class ScriptPlanRebuildCompletionError(ValueError):
    """A stale script_plan rebuild cannot be recorded against the current ledger state."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def complete_stale_script_plan_rebuild(
    pm: ProjectManager,
    project_name: str,
    episode: int,
    expected_stale_revision: str | None,
) -> str:
    """Record preprocessing completion for a stale entry, including byte-identical rebuilds."""
    if isinstance(episode, bool) or episode < 1:
        raise ScriptPlanRebuildCompletionError("invalid_episode", "episode must be a positive integer")

    project_path = pm.get_project_path(project_name)
    committed: dict[str, str] = {}

    def _commit(project: dict[str, Any]) -> None:
        entry = find_episode(project, episode)
        if entry is None or entry.get("ledger_status") != "stale":
            raise ScriptPlanRebuildCompletionError("not_stale", "episode is not awaiting a stale script_plan rebuild")
        if STALE_SCRIPT_PLAN_REVISION_FIELD not in entry:
            raise ScriptPlanRebuildCompletionError("missing_baseline", "stale episode has no rebuild baseline")
        if entry.get(STALE_SCRIPT_PLAN_REVISION_FIELD) != fingerprint_of_revision(expected_stale_revision):
            raise ScriptPlanRebuildCompletionError(
                "baseline_conflict", "stale script_plan baseline changed; refresh workflow status"
            )
        path = script_plan_path(project_path, project, episode)
        revision = content_fingerprint(path) if path is not None else None
        if revision is None:
            raise ScriptPlanRebuildCompletionError("script_plan_missing", "rebuilt script_plan file is missing")
        entry[STALE_SCRIPT_PLAN_REBUILT_REVISION_FIELD] = revision
        committed["revision"] = revision

    pm.update_project(project_name, _commit)
    return committed["revision"]


def assert_base_fingerprint(path: Path, expected: str | _UncheckedFingerprint | None) -> None:
    """Optimistic concurrency comparison: when ``expected`` differs from the value of ``path`` on disk, raise ``ScriptPlanWriteConflict`` and don't write.

    ``expected`` is the file fingerprint when the writer took its baseline (``None`` means the file didn't exist then);
    ``UNCHECKED_FINGERPRINT`` skips the comparison. All three script_plan variants share this function, so the comparison
    semantics exist in one place only.

    The caller must already hold the exclusive lock on the path: if comparison and the subsequent write aren't in the same
    critical section, the comparison is just a stale read.
    """
    if isinstance(expected, _UncheckedFingerprint):
        return
    actual = content_fingerprint(path)
    if expected == actual:
        return
    current = load_json_or_none(path)
    raise ScriptPlanWriteConflict(
        expected=expected,
        actual=actual,
        current_content=current if isinstance(current, dict) else None,
    )


def official_reference_script_plan_path(project_path: Path, episode: int) -> Path:
    """Path of the episode's reference-to-video formal script_plan (``drafts/episode_N/script_plan_reference_units.json``).

    Difference from ``script_plan_path``: that one decides the file name by project variant and returns None when not
    applicable; this function is the path source of truth for the rv write exit and doesn't depend on the project dict.
    """
    return episode_drafts_dir(project_path, episode) / REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME


@contextmanager
def formal_script_plan_lock(project_path: Path, episode: int, path: Path) -> Generator[Path]:
    """任一变体正式 script_plan 的写临界区：建目录 + per-path 排他锁，yield 该正式文件路径。

    与迁移读改写、Web 端保存、重拆分 / 增量修改共用同一把 ``ProjectManager.file_lock``（per-path，
    进程间排他、不可重入）。凡要「读正式文件后据此写盘」的操作都应整段包在本
    临界区内——读与写拆开在锁外各做一次，就是并发覆盖窗口。

    路径由调用方按变体传入（``script_plan_path`` / ``official_reference_script_plan_path``）：三个 script_plan
    变体的正式文件名不同，锁的粒度是文件本身，不能按变体各自造一把。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    pm = ProjectManager.for_project_dir(project_path)
    with pm.file_lock(path):
        yield path


@contextmanager
def script_plan_write_lock(project_path: Path, episode: int) -> Generator[Path]:
    """Write critical section of the reference-to-video formal script_plan (named entry of ``formal_script_plan_lock`` bound to that variant's path)."""
    with formal_script_plan_lock(
        project_path, episode, official_reference_script_plan_path(project_path, episode)
    ) as path:
        yield path


@contextmanager
def formal_script_plan_write_transaction(
    project_path: Path,
    episode: int,
    *paths: Path,
    basis: ArtifactBasis | None = None,
    record_activity: bool = True,
    before_register: Callable[[], None] | None = None,
) -> Generator[None]:
    """Commit formal script_plan files and their active Manifest claim as one unit.

    Callers own the canonical per-path lock.  Every Python write path for a
    drama, narration, or reference-video script_plan enters this context so a
    successful write refreshes the same typed claim, while registration
    failure restores every supplied formal file byte-for-byte.

    A committed write moves the project's last activity forward: script_plan
    files are JSON, whose modification time does not count as activity.  Pass
    ``record_activity=False`` for a write that leaves the content unchanged.
    Exits called inside the context pass their own activity recording up to
    this commit: the ledger is project-global and stays out of the rollback
    set, so other writers' records survive a failed commit.
    """

    with project_metadata_lock(project_path), formal_write_transaction(*paths):
        yield
        if before_register is not None:
            before_register()
        from lib.artifacts.artifact_activation import (
            register_current_artifact,
            register_current_artifact_if_provable,
        )
        from lib.artifacts.artifact_manifest import ArtifactKey

        # A successful no-op write can still repair a missing claim after a
        # temporarily unavailable source made activation skip this target.
        key = ArtifactKey.episode_script_plan(episode)
        if basis is None:
            register_current_artifact_if_provable(project_path, key)
        else:
            if not paths:
                raise ValueError("a frozen script_plan basis requires its formal artifact path")
            register_current_artifact(
                project_path,
                key,
                artifact_path=paths[0].relative_to(project_path).as_posix(),
                basis=basis,
            )
    if record_activity:
        record_project_activity(project_path)


def delete_script_plan_file(project_path: Path, episode: int, path: Path) -> bool:
    """Move the formal script_plan into the project trash and remove its artifact registration in the same transaction."""

    pm = ProjectManager.for_project_dir(project_path)
    with pm.file_lock(path):
        if not path.exists():
            return False
        trash_script_plan_locked(project_path, episode, path)
    return True


def trash_script_plan_locked(project_path: Path, episode: int, path: Path) -> None:
    """Locked body of :func:`delete_script_plan_file`: the caller already holds the file's per-path lock."""
    from lib.script.planning_draft_trash import trash_planning_draft

    record = None
    try:
        with formal_script_plan_write_transaction(project_path, episode, path):
            record = trash_planning_draft(project_path, episode, path)
    except BaseException:
        # If unregistration fails, the transaction has written the file back byte for byte and the record is removed; if the write-back also fails, the record stays and no content is lost.
        if record is not None and path.is_file():
            project_trash.purge(project_path, record.id)
        raise


def write_formal_script_plan_locked(
    project_path: Path,
    episode: int,
    path: Path,
    content: dict[str, Any],
    *,
    expected_fingerprint: str | _UncheckedFingerprint | None = UNCHECKED_FINGERPRINT,
    basis: ArtifactBasis | None = None,
    generated_from: dict[str, Any] | None = None,
    project_check: Callable[[dict[str, Any]], None] | None = None,
    project_update: Callable[[dict[str, Any]], None] | None = None,
    before_register: Callable[[], None] | None = None,
) -> bool:
    """任一变体正式 script_plan 的**单一写盘出口**：基线比对（OCC）→ 原子写 → 刷新产物清单。返回内容是否发生变化。

    调用方须已持有该文件的排他锁（``formal_script_plan_lock``，或同一路径的
    ``ProjectManager.file_lock``——锁不可重入，已在临界区内的调用方不能再套一层）。三个变体的
    全部写路径（Web 端保存、Agent 增量编辑、重生成、迁移回写）汇入本函数。
    """
    assert_base_fingerprint(path, expected_fingerprint)
    previous = load_json_or_none(path)
    changed = previous != content
    paths: tuple[Path, ...] = (path,)
    source_entry = find_episode(generated_from, episode) if generated_from is not None else None
    settle_stale = (
        source_entry is not None
        and source_entry.get("ledger_status") == "stale"
        and STALE_SCRIPT_PLAN_REVISION_FIELD in source_entry
    )
    if settle_stale or project_update is not None:
        paths += (project_path / "project.json",)

    def update_project(current: dict[str, Any]) -> None:
        if settle_stale:
            entry = find_episode(current, episode)
            if (
                not entry
                or entry.get("ledger_status") != "stale"
                or source_entry is None
                or entry.get(STALE_SCRIPT_PLAN_REVISION_FIELD) != source_entry[STALE_SCRIPT_PLAN_REVISION_FIELD]
            ):
                raise ScriptPlanRebuildCompletionError("baseline_conflict", "The episode rebuild baseline has changed")
            entry[STALE_SCRIPT_PLAN_REBUILT_REVISION_FIELD] = content_fingerprint_of_data(content)
        if project_update is not None:
            project_update(current)

    with formal_script_plan_write_transaction(
        project_path,
        episode,
        *paths,
        basis=basis,
        record_activity=changed,
        before_register=before_register,
    ):
        if project_check is not None:
            pm = ProjectManager.for_project_dir(project_path)
            project_check(pm.load_project(project_path.name))
        atomic_write_json(path, content)
        if settle_stale or project_update is not None:
            pm = ProjectManager.for_project_dir(project_path)
            pm.update_project_locked(project_path.name, update_project)
    if changed or basis is not None:
        emit_project_change_hint(project_path.name, changed_paths=[path.relative_to(project_path).as_posix()])
    return changed


def write_script_plan_locked(
    project_path: Path,
    episode: int,
    content: dict[str, Any],
    *,
    expected_fingerprint: str | _UncheckedFingerprint | None = UNCHECKED_FINGERPRINT,
    basis: ArtifactBasis | None = None,
) -> bool:
    """参考生视频正式 script_plan 的写盘出口（``write_formal_script_plan_locked`` 绑定该变体路径的具名入口）。"""
    return write_formal_script_plan_locked(
        project_path,
        episode,
        official_reference_script_plan_path(project_path, episode),
        content,
        expected_fingerprint=expected_fingerprint,
        basis=basis,
    )


def write_script_plan(
    project_path: Path,
    episode: int,
    content: dict[str, Any],
    *,
    expected_fingerprint: str | _UncheckedFingerprint | None = UNCHECKED_FINGERPRINT,
    basis: ArtifactBasis | None = None,
    before_lock: Callable[[], None] | None = None,
) -> bool:
    """Run the reference script_plan transaction under its per-path lock."""
    if before_lock is not None:
        before_lock()
    with script_plan_write_lock(project_path, episode):
        return write_script_plan_locked(
            project_path,
            episode,
            content,
            expected_fingerprint=expected_fingerprint,
            basis=basis,
        )


def stored_review(project: dict[str, Any], episode: int) -> dict[str, Any]:
    """The episode's stored confirmation record (``episodes[i].script_plan_review``); empty dict when missing or malformed."""
    ep = find_episode(project, episode)
    review = ep.get(REVIEW_FIELD) if ep else None
    return review if isinstance(review, dict) else {}


@dataclass(frozen=True, slots=True)
class OverwrittenScriptEntry:
    """One final script entry an overwriting confirmation will remove, plus the artifacts and attributions under it that can't be restored within the project."""

    entry_id: str
    has_storyboard: bool
    has_video: bool
    has_narration_audio: bool
    has_end_frame: bool
    grid_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.entry_id,
            "has_storyboard": self.has_storyboard,
            "has_video": self.has_video,
            "has_narration_audio": self.has_narration_audio,
            "has_end_frame": self.has_end_frame,
            "grid_id": self.grid_id,
        }


@dataclass(frozen=True, slots=True)
class FormalScriptOverwrite:
    """The final script content review will overwrite: after confirmation all old entries are removed, artifacts are unregistered the same way as shot removal and moved, with version history, into the project trash.

    ``fingerprint`` is the final script content fingerprint at read time, exposed as ``revision``: callers send it back
    when acknowledging the overwrite; if it doesn't match the final script read at confirmation, it counts as not
    acknowledged and is rejected again with the new list; the overwrite write also uses it as baseline, so the
    acknowledgment only covers this one listed content.
    """

    fingerprint: str
    entries: tuple[OverwrittenScriptEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": published_revision(self.fingerprint),
            "entries": [entry.to_dict() for entry in self.entries],
            "storyboard_count": sum(entry.has_storyboard for entry in self.entries),
            "video_count": sum(entry.has_video for entry in self.entries),
            "narration_audio_count": sum(entry.has_narration_audio for entry in self.entries),
            "end_frame_count": sum(entry.has_end_frame for entry in self.entries),
            "grid_member_count": sum(entry.grid_id is not None for entry in self.entries),
            "grid_count": len({entry.grid_id for entry in self.entries if entry.grid_id is not None}),
        }


#: Artifact kinds listed per entry in the overwrite list: entry key of ``to_dict`` -> message key. Order is the text order.
_OVERWRITE_ENTRY_KINDS: tuple[tuple[str, str], ...] = (
    ("has_storyboard", "script_overwrite_kind_storyboard"),
    ("has_video", "script_overwrite_kind_video"),
    ("has_narration_audio", "script_overwrite_kind_narration_audio"),
    ("has_end_frame", "script_overwrite_kind_end_frame"),
    ("grid_id", "script_overwrite_kind_grid"),
)

_OVERWRITE_LOSS_TOTALS: tuple[tuple[str, str], ...] = (
    ("storyboard_count", "script_overwrite_loss_storyboard"),
    ("video_count", "script_overwrite_loss_video"),
    ("narration_audio_count", "script_overwrite_loss_narration_audio"),
    ("end_frame_count", "script_overwrite_loss_end_frame"),
    ("grid_member_count", "script_overwrite_loss_grid"),
)


def render_overwrite_loss_text(overwrite: Mapping[str, Any], translate: Callable[..., str]) -> str:
    """Render ``FormalScriptOverwrite.to_dict()`` into the loss list text.

    The Web confirm dialog and the Agent's ``script_overwrite_required`` receipt both take this one text; messages are
    only registered in the i18n key table, and callers no longer assemble the list themselves.
    """
    entries: list[Mapping[str, Any]] = list(overwrite.get("entries") or ())
    separator = translate("script_overwrite_separator")
    lines = [translate("script_overwrite_summary", count=len(entries))]
    totals = [
        translate(key, count=count, grids=overwrite.get("grid_count", 0))
        for count_key, key in _OVERWRITE_LOSS_TOTALS
        if (count := int(overwrite.get(count_key) or 0)) > 0
    ]
    if totals:
        lines.append(translate("script_overwrite_loss", items=separator.join(totals)))
    lines.append(translate("script_overwrite_history"))
    if entries:
        rendered: list[str] = []
        for entry in entries:
            kinds = [translate(key) for field, key in _OVERWRITE_ENTRY_KINDS if entry.get(field)]
            rendered.append(
                translate("script_overwrite_entry", id=entry.get("id", ""), kinds=separator.join(kinds))
                if kinds
                else str(entry.get("id", ""))
            )
        lines.append(translate("script_overwrite_entries", entries=separator.join(rendered)))
    return "\n".join(lines)


def overwrite_with_text(overwrite: Mapping[str, Any] | None, translate: Callable[..., str]) -> dict[str, Any] | None:
    """Overwrite list with the rendered loss list text (``text``) attached; None when nothing is overwritten."""
    if overwrite is None:
        return None
    return {**overwrite, "text": render_overwrite_loss_text(overwrite, translate)}


def _bound_script_filename(project: Mapping[str, Any], episode: int) -> str | None:
    """Script file name bound in project.json for the episode (normalized to the name under ``scripts/``); None when unbound."""

    entry = find_episode(project, episode)
    binding = entry.get("script_file") if isinstance(entry, dict) else None
    if not isinstance(binding, str) or not binding:
        return None
    return ProjectManager.normalize_script_filename(binding) or None


class ForeignFormalScriptError(ValueError):
    """The episode has no readable/writable final script location: the binding isn't on disk, and the file at the canonical path isn't this episode's script.

    Carries the episode ID and the occupying file name so callers can give a locatable hint. Subclasses ``ValueError`` so
    call sites not yet handling this shape separately end as "reject" rather than "success".
    """

    def __init__(self, episode: int, filename: str) -> None:
        super().__init__(
            f"Episode (id={episode}): the canonical script path scripts/{filename} holds another episode's script,"
            f" so it cannot be read or written as this episode's final script"
        )
        self.episode = episode
        self.filename = filename


def formal_script_filename(project_path: Path, project: Mapping[str, Any], episode: int) -> str:
    """File name of the episode's final script under ``scripts/``.

    Takes the binding when the ``script_file`` bound in project.json points to a file on disk; falls back to the
    canonical file name ``episode_N.json`` when the binding is missing, out of bounds or the file doesn't exist. Content
    review reads the overwrite list and writes the final script through here, so both are always the same file.

    The fallback only holds when the canonical path is empty or holds this episode's script: episodes skipped by
    migration are bound to a vanished old path while the canonical path holds another episode's script, and an
    unconditional fallback would make reads get another episode's content and writes rebuild another episode's live
    script wholesale and bind this episode to it. This shape raises ``ForeignFormalScriptError``; the ownership criterion
    (not readable as an object, or internal episode number mismatch) matches the check before the v14->v15 rename.
    """
    filename = _bound_script_filename(project, episode)
    if filename is not None:
        path = try_safe_join(project_path / "scripts", filename)
        if path is not None and path.is_file():
            return filename
    canonical = episode_script_filename(episode)
    canonical_path = project_path / "scripts" / canonical
    if canonical_path.is_file():
        script = load_json_or_none(canonical_path)
        # Episode number is checked strictly as a positive integer: the script is read raw, JSON ``true`` becomes Python ``True``, which is both ``int``
        # and equal to ``1``, so comparing with ``!=`` would let a dirty file pass the ownership check posing as episode 1.
        recorded = script.get("episode") if isinstance(script, dict) else None
        if type(recorded) is not int or recorded != episode:
            raise ForeignFormalScriptError(episode, canonical)
    return canonical


def formal_script_overwrite(
    project_path: Path, project: Mapping[str, Any], episode: int
) -> FormalScriptOverwrite | None:
    """Read the final script content review will overwrite; None when the episode has no final script yet.

    Reads the script resolved by ``formal_script_filename``, i.e. the file the confirmation conversion will write. If the
    file exists but can't be read as a script (invalid JSON, broken entry array), it still counts as an existing final
    script with an empty entry list: overwriting it still needs acknowledgment.

    When the canonical path holds another episode's script, return None as if no script -- that content isn't this
    episode's and can't pad this episode's overwrite list; the confirmation conversion rejects with
    ``ForeignFormalScriptError`` before writing.
    """
    try:
        filename = formal_script_filename(project_path, project, episode)
    except ForeignFormalScriptError:
        return None
    path = project_path / "scripts" / filename
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return FormalScriptOverwrite(fingerprint=hashlib.sha256(raw).hexdigest(), entries=())
    fingerprint = content_fingerprint_of_data(parsed)
    if not isinstance(parsed, dict):
        return FormalScriptOverwrite(fingerprint=fingerprint, entries=())
    try:
        items, id_field, _kind = resolve_items(parsed)
    except ScriptEditError:
        items, id_field = [], ""
    entries: list[OverwrittenScriptEntry] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get(id_field), str) or not item[id_field]:
            continue
        assets = get_generated_assets(item)
        grid_id = assets.get("grid_id")
        entries.append(
            OverwrittenScriptEntry(
                entry_id=item[id_field],
                has_storyboard=bool(assets.get("storyboard_image")),
                has_video=bool(assets.get("video_clip")),
                has_narration_audio=bool(assets.get("narration_audio")),
                has_end_frame=bool(item.get("end_frame_image")),
                grid_id=grid_id if isinstance(grid_id, str) and grid_id else None,
            )
        )
    return FormalScriptOverwrite(fingerprint=fingerprint, entries=tuple(entries))


def prompt_authoring_generated(project_path: Path, project: dict[str, Any], episode: int) -> bool:
    """Whether the episode's prompt_authoring artifact (the generated script JSON) already exists.

    When a binding is present only the bound file counts, without the canonical path fallback of
    ``formal_script_filename``: a missing bound file with another episode's file at the canonical path is exactly the
    skipped shape migration records in its report, and that other episode's file must not count as "already produced".
    When unbound, judge by the canonical path.
    """
    filename = _bound_script_filename(project, episode) or episode_script_filename(episode)
    path = try_safe_join(project_path / "scripts", filename)
    return path is not None and path.is_file()


def review_status(project_path: Path, project: dict[str, Any], episode: int) -> ReviewStatus:
    """Derive the episode's content review status.

    - no script_plan (or gate not applicable): not_applicable / no_script_plan;
    - has a confirmation fingerprint: matches the live script_plan content fingerprint -> confirmed, differs (script_plan
      changed) -> pending_review;
    - no confirmation fingerprint: pending_review. Same even with a final script present -- without a fingerprint there's
      no way to tell it came from the current plan.
    """
    path = script_plan_path(project_path, project, episode)
    if path is None:
        return "not_applicable"
    live = content_fingerprint(path)
    if live is None:
        return "no_script_plan"
    return "confirmed" if _formal_script_plan_confirmed(project_path, project, episode, live) else "pending_review"


def _formal_script_plan_confirmed(project_path: Path, project: dict[str, Any], episode: int, live: str) -> bool:
    stored_fingerprint = stored_review(project, episode).get("fingerprint")
    if stored_fingerprint is not None:
        return stored_fingerprint == live
    # No confirmation fingerprint: we don't know which plan the final script came from, so the current one was never confirmed. The confirmation baseline of
    # legacy episodes is backfilled by the v14->v15 migration; when starting from scratch the confirmation record is deleted, which also lands here.
    return False


def formal_script_plan_confirmed(project_path: Path, project: dict[str, Any], episode: int) -> bool:
    """Whether the formal script plan is the confirmed one; if so it is read-only, and content edits happen on the final script.

    Same criterion as ``review_status`` but ignoring invalid drafts: while a draft left by rerunning the script plan is
    present, the formal script plan is still the confirmed one and still read-only; once the rerun writes new content the
    fingerprint no longer matches and it becomes editable again.
    """
    path = script_plan_path(project_path, project, episode)
    if path is None:
        return False
    live = content_fingerprint(path)
    return live is not None and _formal_script_plan_confirmed(project_path, project, episode, live)


def apply_confirmation(project: dict[str, Any], episode: int, fingerprint: str, confirmed_at: str) -> bool:
    """Write the confirmation record in place into project ``episodes[i].script_plan_review``; return False when the episode entry doesn't exist.

    For the service layer to call inside the RMW callback of ProjectManager.update_project; the single source of truth for
    the persisted shape of the confirmation fingerprint lives here.
    """
    ep = find_episode(project, episode)
    if ep is None:
        return False
    ep[REVIEW_FIELD] = {"fingerprint": fingerprint, "confirmed_at": confirmed_at}
    return True


def carry_confirmation_through_migration(project: dict[str, Any], episode: int, before: str, after: str) -> bool:
    """Duration absorption migration of legacy script_plan drafts is mechanical format absorption, not a content edit, but the write-back drifts the content fingerprint.

    If the episode's confirmation fingerprint records exactly the pre-migration content (``before``), shift it to the
    post-migration value (``after``), so a long-confirmed episode doesn't wait for review again just because it was
    migrated; when the fingerprint doesn't match anyway (script_plan really was changed outside migration), leave it,
    return False, and treat it as pending review as usual.

    Only applies when migration has no warnings (pure format absorption, durations not rewritten by clamp): callers must
    skip this function when migration produced warnings and let the confirmation lapse as usual -- in that case the
    durations in ``after`` are no longer what the user saw when confirming, and shifting the confirmation would tacitly
    approve an unreviewed content change on the user's behalf.

    For callers to call inside the locked callback of ``ProjectManager.update_project`` (so the comparison is against the
    latest project re-read after locking) -- the two migration write-back entries in
    ``server/services/project/script_review.py`` and ``lib/script/script_generator.py`` share this function instead of
    each repeating this check. Cascading rewrites for asset renames, derivative renames and merges likewise only change
    names, not content, and also shift via this function (``ProjectManager._carry_script_plan_confirmations``).
    """
    stored = stored_review(project, episode)
    if stored.get("fingerprint") != before:
        return False
    apply_confirmation(project, episode, after, str(stored.get("confirmed_at") or ""))
    return True


def migrate_script_plan_draft_in_place(
    project_path: Path,
    content: object,
    *,
    episode: int,
    update_project: Callable[[Callable[[dict[str, Any]], None]], dict[str, Any]],
    supported_durations: Sequence[int] | None = None,
) -> tuple[dict[str, Any] | None, list[ValidationMessage]]:
    """对已读入内存的 script_plan 草稿就地做一次性时长收编迁移并回写；返回 ``(最新 project, warnings)``。

    调用方须持有正式脚本规划的文件锁；回写经单一写盘出口
    ``write_script_plan_locked``，与 Web 端保存 / 重拆分写盘同一把 per-path 锁。迁移是机械格式
    收编、不是内容编辑；同临界区读改写也无并发窗口，不做基线比对。
    未发生迁移时不回写，返回 ``(None, [])``。

    迁移多数情况下是机械格式收编，回写会让内容指纹漂移：经 ``update_project`` 在锁内把该集
    确认指纹平移到迁移后的值（``carry_confirmation_through_migration``），避免已确认分集仅因
    被加载就重新等待确认。``warnings`` 非空说明迁移按档位 / 结构区间 clamp 改写了实际时长取值——
    那是内容变更，不平移确认，已确认分集经指纹比对照常重新等待确认；从未存过指纹的集则显式记下
    迁移前内容的指纹，使其同样失配、等待确认。
    该标记的持久化不区分 dry-run 与真实生成：迁移幂等落盘后重试不再产生 warnings，只有落盘
    的标记能保证后续生成仍被内容确认阻塞。

    project 侧的确认标记先落盘、草稿后落盘：两次写之间中断时草稿仍是迁移前内容，下次加载
    重跑迁移即自愈。反序则草稿已丢失旧字段、重跑判 ``changed=False``，标记永久缺失。

    ``supported_durations`` 给定时（prompt_authoring 加载侧持有模型档位）收编结果直接取档；缺省
    （web gate 侧，能力解析是 async + DB、同步拿不到档位）只做结构区间 clamp。

    ``lib.script.script_generator.ScriptGenerator`` 与 ``server.services.project.script_review`` 的两处
    script_plan 读取入口共用本函数，迁移与确认平移的判断不各自重复。
    """
    if not isinstance(content, dict):
        return None, []
    before = content_fingerprint_of_data(content)
    changed, warnings = migrate_unit_durations(content.get("units"), supported_durations=supported_durations)
    for message in warnings:
        logger.warning(
            "script_plan draft %s duration consolidation migration: %s",
            REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME,
            message.render(default_translate),
        )
    if not changed:
        return None, []

    if warnings:

        def _invalidate_unconfirmed(p: dict[str, Any]) -> None:
            # Episodes that already stored a fingerprint are left alone: if the confirmed content was pre-migration, the fingerprint already mismatches naturally; if it was
            # other content, review_status already judges pending_review.
            stored = stored_review(p, episode)
            if not stored.get("fingerprint"):
                apply_confirmation(p, episode, before, str(stored.get("confirmed_at") or ""))

        updated = update_project(_invalidate_unconfirmed)
    else:
        after = content_fingerprint_of_data(content)

        def _carry(p: dict[str, Any]) -> None:
            carry_confirmation_through_migration(p, episode, before, after)

        updated = update_project(_carry)

    write_script_plan_locked(project_path, episode, content)
    return updated, warnings
