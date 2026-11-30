"""Target deleted by the time generation completes: the result is not written back to the original path and no version
record is written; it goes straight into the project trash as a deletion record.

While a generation task runs, the creator or Agent may delete its target resource (asset, shot entry, video unit,
grid, etc.). :class:`~lib.generation.media_generator.MediaGenerator` calls :func:`trash_result_if_target_deleted`
to recheck after cost settlement and before the final commit; if the target is no longer in the project, the staged
artifact is recorded into the project trash under its original path, and :class:`GenerationTargetDeletedError` is
raised to skip the commit. The task entry point catches it and ends normally with
:attr:`~GenerationTargetDeletedError.result` as the task result; the cost record is unaffected, and the deleted
content does not come back to life.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lib.artifacts.formal_write import project_metadata_lock
from lib.project import project_trash
from lib.project.reference_index import ReferenceIndex
from lib.project.resource_paths import resource_relative_path

__all__ = [
    "GENERATION_RESULT_KIND",
    "TARGET_DELETED_NOTE",
    "GenerationTargetDeletedError",
    "trash_result_if_target_deleted",
]

GENERATION_RESULT_KIND = "generation_result"
#: Label on the deletion record, "target deleted when generation completed"; the frontend uses it to rewrite the initiator wording.
TARGET_DELETED_NOTE = "target_deleted_during_generation"


class GenerationTargetDeletedError(Exception):
    """The generation result has gone into the project trash. This is not a failure: the task ends normally with :attr:`result`."""

    def __init__(self, record: project_trash.TrashRecord, *, resource_type: str, resource_id: str) -> None:
        super().__init__(f"generation target deleted: {resource_type}/{resource_id}")
        self.record = record
        self.result: dict[str, Any] = {
            "resource_type": resource_type,
            "resource_id": resource_id,
            "file_path": None,
            "target_deleted": True,
            "trash_record_id": record.id,
        }


def trash_result_if_target_deleted(
    project_dir: Path,
    *,
    resource_type: str,
    resource_id: str,
    staged_file: Path,
    target: tuple[str, str] | None = None,
) -> None:
    """When ``target`` (defaulting to the artifact's own resource) is no longer in the project, record ``staged_file`` into the trash and raise.

    The file path in the record is the original path where the artifact should have landed; on restore it is added back by the trash's rules.
    """
    target_type, target_id = target or (resource_type, resource_id)
    # shortcut: the recheck and the subsequent final commit take the lock separately (the project lock is not reentrant, and
    # the commit path takes the script lock before the project lock); a deletion in between is still handled by each commit
    # path's existing missing-target handling; when strict atomicity is needed, move the recheck inside each commit path's lock.
    with project_metadata_lock(project_dir):
        if ReferenceIndex.build(project_dir).contains_resource(target_type, target_id):
            return
        rel = resource_relative_path(resource_type, resource_id)
        record = project_trash.record_deletion(
            project_dir,
            {
                "kind": GENERATION_RESULT_KIND,
                "path": rel,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "note": TARGET_DELETED_NOTE,
            },
            [rel],
            sources={rel: staged_file},
        )
    raise GenerationTargetDeletedError(record, resource_type=resource_type, resource_id=resource_id)
