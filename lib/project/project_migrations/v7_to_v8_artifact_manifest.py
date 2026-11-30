"""v7 → v8: eagerly activate the complete Artifact Manifest target state."""

from __future__ import annotations

from pathlib import Path

from lib.artifacts.artifact_activation import activate_artifact_target_state, plan_artifact_target_state
from lib.project.project_migration_report import ArtifactBackfillOutcome
from lib.project.project_migrations.legacy_audio import V1_AUDIO_RULES, legacy_narrated_duration
from lib.project.project_migrations.v9_to_v10_script_plan_naming import (
    apply_script_plan_draft_renames,
    pending_draft_rename_map,
    plan_script_plan_draft_renames,
)


def migrate_v7_to_v8(project_dir: Path) -> ArtifactBackfillOutcome:
    project_dir = Path(project_dir)

    # Read-only pre-check section: activation resolves script plan draft paths with the current code (new names), so the
    # v9->v10 draft rename is moved up to here; the refusal decisions for rename and activation are all made in this
    # section, and if either refuses, not a single byte of the project directory has been touched. The rename isn't on
    # disk yet, so the plan reads drafts by old names and records dependencies and artifact paths by the post-commit new
    # names.
    renames = plan_script_plan_draft_renames(project_dir)
    plan = plan_artifact_target_state(
        project_dir,
        duration_override=legacy_narrated_duration,
        audio_rules=V1_AUDIO_RULES,
        pending_renames=pending_draft_rename_map(renames, project_dir),
    )

    # Write section: the rename is written first, so the paths recorded in the plan become on-disk fact; activation's
    # stability gate then re-checks them one by one. The rename is idempotent; running it again after v8 does nothing.
    apply_script_plan_draft_renames(renames, from_version=7)
    activate_artifact_target_state(project_dir, bump_schema=True, plan=plan)
    return ArtifactBackfillOutcome.from_entries(plan.entries, plan.skipped)


__all__ = ["migrate_v7_to_v8"]
