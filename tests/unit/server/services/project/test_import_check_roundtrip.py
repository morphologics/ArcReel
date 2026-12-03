"""YouReel diagnostic (owner 2026-11-29: dig into the import compatibility issue): import an archive without its
artifact manifest (the self-proving route), then build the export's manifest snapshot on the imported project exactly as
an export does, and record for every subtitle / presentation claim the path it is bound to, the digest the export reads
there, and the file's own unit_id. Shows where the off-by-one between claims and files comes from.

Runs only where tests/.import-check/DEV__the-girl-i-knew-cb9c31f8.zip exists (Staging); output roundtrip.tsv there.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

CHECK_DIR = Path(__file__).resolve().parents[4] / ".import-check"
SOURCE = CHECK_DIR / "DEV__the-girl-i-knew-cb9c31f8.zip"

pytestmark = pytest.mark.skipif(not SOURCE.is_file(), reason="no DEV archive in tests/.import-check/")


@pytest.mark.timeout(1800)
def test_import_then_export_snapshot(tmp_path):
    from lib.artifacts.artifact_activation import snapshot_preserved_artifact_manifest
    from lib.artifacts.artifact_currency import read_artifact_content_digest
    from lib.artifacts.artifact_manifest import ProjectArtifactManifestAdapter
    from lib.project.project_manager import get_project_manager, reset_project_manager_for_tests
    from server.services.project.project_archive import ProjectArchiveService

    stripped = tmp_path / "no-manifest.zip"
    with zipfile.ZipFile(SOURCE) as zin, zipfile.ZipFile(stripped, "w", zipfile.ZIP_STORED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename.rsplit("/", 1)[-1] in ("reel-export.json", "arcreel-export.json"):
                payload = json.loads(data)
                payload.pop("artifact_manifest", None)
                data = json.dumps(payload).encode()
            zout.writestr(info, data)

    reset_project_manager_for_tests()
    projects = get_project_manager()
    service = ProjectArchiveService(projects, retire_project=lambda *_a, **_k: None)
    result = service.import_project_archive(stripped, uploaded_filename=SOURCE.name, conflict_policy="rename", confirm_report=True)
    name = getattr(result, "project_name", None) or getattr(result, "name", None)
    project_dir = Path(projects.get_project_path(name))

    adapter = ProjectArtifactManifestAdapter(project_dir)
    live = adapter.snapshot_entries()
    snapshot = snapshot_preserved_artifact_manifest(project_dir, live, ships_unselected_versions=True)

    rows = ["key\tlive_path\tsnapshot_path\tdigest_read_by_export\tdigest_of_live_path\tunit_id_in_live_path_file"]
    for key, entry in sorted(snapshot.entries.items(), key=lambda kv: kv[0].encode()):
        kind = str(getattr(key.kind, "value", key.kind))
        if kind not in ("episode-subtitle", "episode-presentation"):
            continue
        live_entry = live.get(key)
        live_path = live_entry.artifact_path if live_entry else "-"
        own = read_artifact_content_digest(adapter, live_path) if live_entry else "-"
        unit = "-"
        try:
            unit = json.loads((project_dir / live_path).read_text(encoding="utf-8")).get("unit_id", "-")
        except Exception:  # not JSON / missing
            pass
        rows.append("\t".join([kind + " " + json.dumps(list(key.components)), live_path, entry.artifact_path,
                               snapshot.content_digests.get(key, "-")[:16], str(own)[:16], str(unit)]))
    # the real export of the same imported project: do its claimed digests match its own packed files?
    import hashlib

    archive_path, _ = service.export_project(name, scope="full")
    with zipfile.ZipFile(archive_path) as z:
        root = name + "/"
        packed = json.loads(z.read(root + "reel-export.json"))["artifact_manifest"]["entries"]
        mismatched = []
        for wire, entry in packed.items():
            data = z.read(root + entry["artifact_path"]) if (root + entry["artifact_path"]) in z.namelist() else None
            actual = hashlib.sha256(data).hexdigest() if data is not None else "MISSING"
            if actual != entry.get("content_digest"):
                mismatched.append(f"{entry['artifact_path']}\tclaimed {entry.get('content_digest', '')[:16]}\tpacked {actual[:16]}")
    rows.append("")
    rows.append(f"real export of the re-imported project: {len(packed)} claims, {len(mismatched)} mismatched")
    rows.extend(mismatched)
    (CHECK_DIR / "roundtrip.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
