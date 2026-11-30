"""At startup, align the Agent context records of assistant sessions to the storage keys derived from the current data root.

The storage key is derived from the project directory's absolute path (:func:`make_project_key`), and CLI resume only
looks up the current directory's key. After the data root's absolute path changes (desktop moved to another machine,
white-label rename, changed ``ARCREEL_DATA_DIR``), existing sessions still hang under the key derived from the old path,
and resume can't find them. Here the key is recomputed from each assistant session's project name and the current project
directory, and sessions hanging elsewhere are moved over with :class:`SessionRekey`.

Sessions with a tombstone name (project deleted) are aligned to the key of the original-name directory: when a deleted
project is restored they are found by "the original directory under the current data root".

When keys already match it only reads and doesn't write; the cost is a few queries:

- With the database mirror on, the check happens entirely in the database (one query joining session metadata with the
  summary table); only sessions with mismatched keys have their records rewritten from the old key found and their SDK
  local jsonl moved, without walking the SDK local directory.
- With ``ARCREEL_SDK_SESSION_STORE=off`` there is no mirror in the database; each session is checked for a local jsonl
  under the current key directory, and only sessions not found trigger a walk of the SDK local directory.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.agent.agent_session_store import make_project_key
from lib.agent.agent_session_store.models import AgentSessionSummary
from lib.agent.agent_session_store.rekey import SessionRekey
from lib.db.models.session import AgentSession
from lib.db.repositories.project_records import parse_deleted_project_name
from lib.infra.data_root_layout import PROJECT_NAME_PATTERN

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class KeyAlignment:
    """Result of one alignment: sessions whose database records moved to the current key, and sessions whose local jsonl moved to the current key directory."""

    rewritten: frozenset[str] = frozenset()
    moved: frozenset[str] = frozenset()


async def align_session_keys(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    projects_dir: Path,
    sdk_config_dir: Path,
    store_enabled: bool,
) -> KeyAlignment:
    """Move the Agent context records of assistant sessions to the key derived from the project directory under ``projects_dir``, returning the changed sessions. Re-running is a no-op."""
    async with session_factory() as session:
        sessions = (await session.execute(select(AgentSession.sdk_session_id, AgentSession.project_name))).all()
    if not sessions:
        return KeyAlignment()
    home_keys = await asyncio.to_thread(_home_keys, projects_dir, {project_name for _, project_name in sessions})
    target_by_session = {sid: home_keys[name] for sid, name in sessions if name in home_keys}

    if store_enabled:
        alignment = await _align_store_records(session_factory, target_by_session, sdk_config_dir)
    else:
        alignment = KeyAlignment(
            moved=frozenset(await asyncio.to_thread(_align_local_only, target_by_session, sdk_config_dir))
        )
    if alignment.rewritten or alignment.moved:
        logger.info(
            "session storage key alignment: moved database records of %d sessions and local records of %d sessions to the project directory keys under %s",
            len(alignment.rewritten),
            len(alignment.moved),
            projects_dir,
        )
    return alignment


def _home_keys(projects_dir: Path, project_names: Iterable[str]) -> dict[str, str]:
    """Session project name → the storage key its Agent context should be under; tombstone names use the original name, invalid names are skipped."""
    keys: dict[str, str] = {}
    for name in project_names:
        parsed = parse_deleted_project_name(name)
        home = parsed[0] if parsed is not None else name
        if PROJECT_NAME_PATTERN.fullmatch(home):
            keys[name] = make_project_key(projects_dir / home)
    return keys


async def _align_store_records(
    session_factory: async_sessionmaker[AsyncSession],
    target_by_session: dict[str, str],
    sdk_config_dir: Path,
) -> KeyAlignment:
    async with session_factory() as session:
        rows = await session.execute(
            select(AgentSessionSummary.session_id, AgentSessionSummary.project_key)
            .join(AgentSession, AgentSession.sdk_session_id == AgentSessionSummary.session_id)
            .distinct()
        )
        keys_by_session: dict[str, set[str]] = defaultdict(set)
        for session_id, project_key in rows:
            keys_by_session[session_id].add(project_key)

        sessions_by_move: dict[tuple[str, str], list[str]] = defaultdict(list)
        for session_id, keys in keys_by_session.items():
            target = target_by_session.get(session_id)
            # Records already under the current key are enough to resume; SessionRekey would not merge copies elsewhere either, so leave them alone
            if target is None or target in keys:
                continue
            if len(keys) > 1:
                logger.warning(
                    "session %s has records under several storage keys (%s), leaving it as is, not moved to %s", session_id, sorted(keys), target
                )
                continue
            [source] = keys
            sessions_by_move[source, target].append(session_id)
        if not sessions_by_move:
            return KeyAlignment()

        rekeys = [
            SessionRekey.of(session_ids, target, source_key=source)
            for (source, target), session_ids in sessions_by_move.items()
        ]
        rewritten: set[str] = set()
        for rekey in rekeys:
            rewritten |= await rekey.rewrite_records(session)
        await session.commit()

    def _move_local() -> set[str]:
        moved: set[str] = set()
        for rekey in rekeys:
            moved |= rekey.move_local_transcripts(sdk_config_dir)
        return moved

    return KeyAlignment(rewritten=frozenset(rewritten), moved=frozenset(await asyncio.to_thread(_move_local)))


def _align_local_only(target_by_session: dict[str, str], sdk_config_dir: Path) -> set[str]:
    """Without a database mirror, only sessions with no local record under the current key directory are searched for in other key directories and moved over."""
    sdk_projects_dir = sdk_config_dir / "projects"
    if not sdk_projects_dir.is_dir():
        return set()
    missing: dict[str, list[str]] = defaultdict(list)
    for session_id, target in target_by_session.items():
        target_dir = sdk_projects_dir / target
        if not (target_dir / f"{session_id}.jsonl").exists() and not (target_dir / session_id).exists():
            missing[target].append(session_id)
    moved: set[str] = set()
    for target, session_ids in missing.items():
        moved |= SessionRekey.of(session_ids, target).move_local_transcripts(sdk_config_dir)
    return moved


__all__ = ["KeyAlignment", "align_session_keys"]
