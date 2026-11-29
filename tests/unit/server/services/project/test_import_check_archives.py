"""YouReel (owner 2026-11-29: "Export/Import was probably broken a long time back"): run the studio's own import on
real export archives, without touching any studio's projects.

Not a check of behaviour: a diagnostic that only runs where archives were put in tests/.import-check/*.zip (kept out of
git). Each archive is imported with the real import code (ProjectArchiveService.import_project_archive) into the test's
temporary data folder, then removed again; the result per archive goes to tests/.import-check/results.tsv. Anywhere the
folder is empty or missing (CI) the test is skipped.

Run on Staging:  sudo studio-sudo-ops pytest tests/unit/server/services/project/test_import_check_archives.py
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

CHECK_DIR = Path(__file__).resolve().parents[4] / ".import-check"
ARCHIVES = sorted(CHECK_DIR.glob("*.zip")) if CHECK_DIR.is_dir() else []

pytestmark = pytest.mark.skipif(not ARCHIVES, reason="no archives in tests/.import-check/")


@pytest.mark.timeout(3600)   # 13 archives up to 2.7 GB: far past the suite's per-test limit
def test_import_check_archives():
    from lib.project.project_manager import get_project_manager, reset_project_manager_for_tests
    from server.services.project.project_archive import ProjectArchiveService

    reset_project_manager_for_tests()
    projects = get_project_manager()
    service = ProjectArchiveService(projects, retire_project=lambda *_args, **_kwargs: None)
    rows = ["archive\tstatus\tseconds\tproject\tdetail"]
    for archive in ARCHIVES:
        started = time.monotonic()
        try:
            result = service.import_project_archive(archive, uploaded_filename=archive.name, conflict_policy="rename",
                                                    confirm_report=True)
            name = getattr(result, "project_name", None) or getattr(result, "name", None) or ""
            status, detail = "imported", ""
        except Exception as exc:  # the point is to record why an archive is refused
            name, status = "", "refused"
            errors = getattr(exc, "errors", None) or getattr(getattr(exc, "detail", None), "get", lambda *_: None)("errors")
            detail = f"{type(exc).__name__}: {exc}" + (f" | {errors}" if errors else "")
        seconds = round(time.monotonic() - started, 1)
        rows.append("\t".join([archive.name, status, str(seconds), name, detail.replace("\t", " ").replace("\n", " ")[:1500]]))
        (CHECK_DIR / "results.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")   # each result as soon as known
        if name:
            shutil.rmtree(projects.projects_root / name if hasattr(projects, "projects_root") else Path(projects.get_project_path(name)),
                          ignore_errors=True)
    (CHECK_DIR / "results.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
