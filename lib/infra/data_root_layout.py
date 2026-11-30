"""Data root layout: the single source of every entry location under the data root.

The data root (``app_data_dir()``) is the directory where a deployment stores runtime data; projects are just one
kind of data in it. No other code joins entries under the data root itself or infers the data root from a project
dir; locations always come from :class:`DataRootLayout` (ADR 0088).

Projects live under ``projects/`` in the data root; other runtime data sits beside it with unprefixed names.

"What is a project" is answered only by :func:`is_project_dir`: a directory whose name matches the project name rule
and that has a ``project.json``. Any other entry in the data root is not a project.

Zero I/O except :func:`is_project_dir` and :func:`list_project_dirs`: only derives paths, never checks existence or
creates dirs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from lib.agent.agent_memory_paths import MEMORY_DIRNAME, is_valid_memory_user_id
from lib.infra.app_data_dir import app_data_dir

PROJECT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")
PROJECT_FILENAME = "project.json"
GLOBAL_ASSETS_DIRNAME = "global_assets"


def is_project_dir(path: Path) -> bool:
    """Whether ``path`` is a project: a directory whose name matches :data:`PROJECT_NAME_PATTERN` and that has a ``project.json``."""
    return bool(PROJECT_NAME_PATTERN.fullmatch(path.name)) and path.is_dir() and (path / PROJECT_FILENAME).is_file()


def list_project_dirs(projects_dir: Path) -> list[Path]:
    """All projects in the projects dir, sorted by name; empty when the projects dir does not exist."""
    try:
        children = sorted(projects_dir.iterdir())
    except FileNotFoundError:
        return []
    return [child for child in children if is_project_dir(child)]


@dataclass(frozen=True)
class DataRootLayout:
    """Layout of one data root: gives the location of each kind of entry under it."""

    root: Path

    @classmethod
    def current(cls) -> DataRootLayout:
        """Layout of the data root resolved from the current config."""
        return cls(app_data_dir())

    @classmethod
    def for_project_dir(cls, project_dir: Path) -> DataRootLayout:
        """Get the layout of the data root containing a project dir (Agent skill scripts run with the project dir as cwd)."""
        return cls(Path(project_dir).parent.parent)

    @property
    def projects_dir(self) -> Path:
        """项目目录：各项目以 ``<项目目录>/<项目名>/`` 存放。"""
        return self.root / "projects"

    @property
    def deleted_projects_dir(self) -> Path:
        """已删除项目：被整体删除的项目以 ``<本目录>/<墓碑名>/`` 存放，保留期内可整体恢复。"""
        return self.root / "deleted_projects"

    @property
    def global_assets_dir(self) -> Path:
        """Global asset library; paths in asset records are relative to the data root, prefixed with this dir's name."""
        return self.root / GLOBAL_ASSETS_DIRNAME

    @property
    def users_dir(self) -> Path:
        """Root of per-user data: ``<users_dir>/<user_id>/`` holds that user's memory etc."""
        return self.root / "users"

    def user_memory_dir(self, user_id: str) -> Path:
        """User memory dir.

        ``user_id`` directly forms the dir name and must be a single path segment (see ``is_valid_memory_user_id``),
        otherwise the derived dir would escape the data root; raises ``ValueError``.
        """
        if not is_valid_memory_user_id(user_id):
            raise ValueError(f"user_id must be a single path segment: not empty and without path separators, drive colons or NUL: {user_id!r}")
        return self.users_dir / user_id / MEMORY_DIRNAME

    @property
    def sqlite_db_path(self) -> Path:
        """Default SQLite main file when ``DATABASE_URL`` is unset; ``-wal`` / ``-shm`` share its dir and prefix."""
        return self.root / "arcreel.db"

    @property
    def system_config_json_path(self) -> Path:
        """Legacy system config file, only a one-time import source."""
        return self.root / ".system_config.json"

    @property
    def log_dir(self) -> Path:
        """File log dir."""
        return self.root / "logs"

    @property
    def vertex_keys_dir(self) -> Path:
        """Vertex credential dir."""
        return self.root / "vertex_keys"

    def vertex_credential_path(self, credential_id: int) -> Path:
        """Vertex credential file uploaded per credential id."""
        return self.vertex_keys_dir / f"vertex_cred_{credential_id}.json"

    @property
    def trial_runs_dir(self) -> Path:
        """Artifact dir of the endpoint "test connection"."""
        return self.root / "trial_runs"

    @property
    def runtime_dir(self) -> Path:
        """Process-internal state: generation admission locks, migration-done markers, migration error logs, etc."""
        return self.root / "runtime"

    @property
    def system_dirs(self) -> tuple[Path, ...]:
        """Top-level dirs under the data root registered by the layout, other than the projects dir.

        New system dirs must be registered here: the Agent's Bash sandbox pre-creates these dirs at session start and denies
        reading them; unregistered dirs that appear only after session start are not in ``denyRead`` (built-in read tools
        still deny by data root default).
        """
        return (
            self.deleted_projects_dir,
            self.global_assets_dir,
            self.users_dir,
            self.log_dir,
            self.vertex_keys_dir,
            self.trial_runs_dir,
            self.runtime_dir,
        )

    @property
    def top_level_entries(self) -> tuple[Path, ...]:
        """All top-level entries under the data root registered by the layout: the projects dir and each kind of runtime data."""
        return (self.projects_dir, *self.system_dirs, self.sqlite_db_path)

    @property
    def generation_admission_locks_dir(self) -> Path:
        """Generation admission lock dir."""
        return self.runtime_dir / "generation-admission-locks"

    @property
    def project_names_lock_path(self) -> Path:
        """新建和恢复项目时共同持有的项目名分配锁。"""
        return self.runtime_dir / "project-names.lock"

    @property
    def session_import_marker_path(self) -> Path:
        """Done marker for local SDK session import."""
        return self.runtime_dir / "session-store-import.done"

    @property
    def layout_migration_marker_path(self) -> Path:
        """Done marker for the data root layout migration; when present, startup skips the migration steps."""
        return self.runtime_dir / "data-root-layout-migrated.done"

    @property
    def project_migration_error_log_path(self) -> Path:
        """Error log of project schema migration."""
        return self.runtime_dir / "project-migration-errors.log"

    @property
    def auth_token_secret_path(self) -> Path:
        """JWT signing key auto-generated when ``AUTH_TOKEN_SECRET`` is unset; read/write for owner only."""
        return self.runtime_dir / "auth-token-secret"

    @property
    def image_thumbnail_cache_dir(self) -> Path:
        """Image thumbnail cache generated by the public media endpoint per ``?w=``; the whole dir can be deleted at any time.

        Kept outside the projects dir: not part of asset fingerprints, version snapshots or project export, and not on the
        public media allowlist.
        """
        return self.runtime_dir / "image-thumbnails"
