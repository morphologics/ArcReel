"""脚本规划的正式文件名、历史别名和分集路径。"""

from __future__ import annotations

import re
from pathlib import Path

EPISODE_DRAFT_DIR_PATTERN = re.compile(r"episode_(0*[1-9][0-9]*)")

#: Structured script_plan intermediate file names (by content_mode). Content review only accepts these two.
#: A new content_mode using the structured two-stage flow is registered here once to keep gate / status computation / web reading / writing consistent.
SCRIPT_PLAN_FILENAMES: dict[str, str] = {
    "drama": "script_plan_normalized_script.json",
    "narration": "script_plan_segments.json",
}

#: Old unstructured script_plan aliases (by content_mode). Only for status computation / the web read layer to accept existing work in progress;
#: content review and the writing side do not accept them. New content_modes have no legacy and need no entry here.
SCRIPT_PLAN_LEGACY_FILENAMES: dict[str, tuple[str, ...]] = {
    "drama": ("script_plan_normalized_script.md",),
    "narration": ("script_plan_segments.md",),
}

#: Structured script_plan intermediate file name for reference_video. reference_video is a generation_mode dimension,
#: across content_mode (both narration / drama), so it is not in ``SCRIPT_PLAN_FILENAMES`` keyed by content_mode;
#: content review includes this file name separately per script_plan variant (see ``lib.script.script_review.script_plan_kind``).
REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME = "script_plan_reference_units.json"

#: Old free-text script_plan alias for reference_video. Only for the read / browse layer to accept existing work in progress;
#: the writing and generation sides do not accept it; when only the old ``.md`` exists, the generation side gives an explicit hint to rerun the split.
REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME = "script_plan_reference_units.md"

#: Draft file names. Same directory as the final files, different names: so the final file only ever holds validated content,
#: while artifacts awaiting handling are not discarded; the Agent edits the draft in place and calls the promotion tool to
#: re-judge. Both content review and the generation side must recognize these names (a present draft blocks review and
#: prompt_authoring), so they are kept in one place with the final file names, to avoid either side missing them and silently bypassing the blocking state of a pending draft.
REFERENCE_VIDEO_SCRIPT_PLAN_QUARANTINE_FILENAME = "script_plan_reference_units.invalid.json"
REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME = "prompt_authoring_reference_script.invalid.json"
DRAMA_SCRIPT_PLAN_QUARANTINE_FILENAME = "script_plan_normalized_script.invalid.json"
NARRATION_SCRIPT_PLAN_QUARANTINE_FILENAME = "script_plan_segments.invalid.json"

#: Final script_plan file names that the Agent may not write (see ``AgentAccessPolicy._is_protected_formal_script_plan``).
#: It holds file names rather than paths resolved by project variant: the write ban must hold before the session is assembled, while a project's content_mode /
#: generation_mode can change at runtime, and deciding by branching on project state would let projects whose mode changed fall into an unguarded gap.
#: The criterion is "changes to this variant already have a draft channel": the write ban and the alternative channel come in pairs; rejecting without a way out would
#: leave the Agent stuck. The final script_plan of all three routes already has a draft channel, so all three file names are in the table.
AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES: frozenset[str] = frozenset(
    {SCRIPT_PLAN_FILENAMES["drama"], SCRIPT_PLAN_FILENAMES["narration"], REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME}
)


def script_plan_filename(content_mode: str) -> str | None:
    """The structured script_plan file name for this content_mode; returns None when it does not use a structured script_plan (e.g. ad)."""
    return SCRIPT_PLAN_FILENAMES.get(content_mode)


def script_plan_read_candidates(content_mode: str) -> tuple[str, ...]:
    """Structured script_plan file name + old ``.md`` alias (read / browse candidates, probed as fallback when the main file is missing).

    Modes that do not use a structured script_plan return an empty tuple. Content review does not use this function
    (it only accepts structured ``.json``).
    """
    primary = SCRIPT_PLAN_FILENAMES.get(content_mode)
    if primary is None:
        return ()
    return (primary, *SCRIPT_PLAN_LEGACY_FILENAMES.get(content_mode, ()))


SCRIPT_PLAN_PRODUCT_FILENAMES = tuple(
    dict.fromkeys(
        (
            *(name for mode in SCRIPT_PLAN_FILENAMES for name in script_plan_read_candidates(mode)),
            REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME,
            REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME,
        )
    )
)


def episode_drafts_relpath(episode: int) -> str:
    """Path of the episode's script_plan draft directory relative to the project root: ``drafts/episode_N``."""
    return f"drafts/episode_{episode}"


def episode_drafts_dir(project_path: Path, episode: int) -> Path:
    """The episode's script_plan draft directory ``{project}/drafts/episode_N``."""
    return project_path / episode_drafts_relpath(episode)


def episode_source_relpath(episode: int) -> str:
    """Path of the episode's derived source relative to the project root: ``source/episode_N.txt``.

    The episode planning tool derives this file from the ledger's ``source_range``; the script_plan generation side
    reads it by default, and workflow status and artifact fingerprints take the source from the same path; all sides
    share this function to keep the same rule.
    """
    return f"source/episode_{episode}.txt"


def episode_source_path(project_path: Path, episode: int) -> Path:
    """Absolute path of the episode's derived source: ``{project}/source/episode_N.txt``.

    The producing side (writing and reconciling derived files in episode planning) takes the path from this function,
    sharing the same path shape of ``episode_source_relpath`` with the consuming side.
    """
    return project_path / episode_source_relpath(episode)


def episode_script_filename(episode: int) -> str:
    """The episode's script file name ``episode_N.json`` (without the ``scripts/`` directory prefix)."""
    return f"episode_{episode}.json"


def episode_script_relpath(episode: int) -> str:
    """Default path of the episode's script relative to the project root: ``scripts/episode_N.json``."""
    return f"scripts/{episode_script_filename(episode)}"
