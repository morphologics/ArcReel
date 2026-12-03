"""YouReel (owner 2026-12-03): the export manifest carries a YouReel name; imports still accept the upstream name."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from lib.project.project_manager import ProjectManager
from server.services.project.project_archive import (
    ARCHIVE_MANIFEST_NAME,
    LEGACY_ARCHIVE_MANIFEST_NAMES,
    ProjectArchiveService,
)


def _root_of(tmp_path: Path, manifest_name: str) -> tuple[tuple[str, ...], dict | None]:
    zpath = tmp_path / "x.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr(f"demo/{manifest_name}", json.dumps({"project_name": "demo"}))
        z.writestr(f"demo/{ProjectManager.PROJECT_FILE}", "{}")
    service = ProjectArchiveService(ProjectManager(tmp_path / "projects"))
    with zipfile.ZipFile(zpath) as z:
        return service._locate_project_root(z, service._scan_archive_members(z))


def test_manifest_name_is_youreel() -> None:
    assert "arcreel" not in ARCHIVE_MANIFEST_NAME


@pytest.mark.parametrize("name", [ARCHIVE_MANIFEST_NAME, *LEGACY_ARCHIVE_MANIFEST_NAMES])
def test_import_finds_manifest_under_either_name(tmp_path: Path, name: str) -> None:
    root, manifest = _root_of(tmp_path, name)
    assert root == ("demo",)
    assert manifest == {"project_name": "demo"}
