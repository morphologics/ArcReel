"""Archive import repair tests for reference-to-video (video_units).

Covers how _repair_script_payload handles video_units in scripts of generation_mode=reference_video
projects: ensures that on an export-import round trip, path normalization and version backtracking of
video_units[*].generated_assets are triggered properly (the function's segments/scenes branches by
content_mode do not cover video_units, so it must be checked separately).
"""

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from lib.catalog import query as catalog
from lib.project.project_manager import ProjectManager
from lib.project.project_migration_report import load_migration_report
from lib.project.resource_paths import resource_relative_path
from server.services.project.project_archive import ProjectArchiveService
from tests.legacy_project_shapes import use_legacy_history

REMOTE_VIDEO_URI = "https://cdn.example.com/v/E1U1.mp4"

# Distinguish "generated_assets not passed (use default)" from "explicitly passed None (do not write the field)"
_DEFAULT_ASSETS = object()


def _durations(provider_id: str, model_id: str) -> list[int]:
    model = catalog.get_model(provider_id, model_id)
    assert model is not None
    return model.supported_durations


def _write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_manual_zip(project_dir: Path, zip_path: Path) -> None:
    use_legacy_history(project_dir)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(project_dir.rglob("*")):
            relative = item.relative_to(project_dir)
            if item.is_dir():
                info = zipfile.ZipInfo(relative.as_posix().rstrip("/") + "/")
                archive.writestr(info, b"")
            else:
                archive.write(item, arcname=relative.as_posix())


def _build_unit(
    *,
    video_clip: str | None,
    generated_assets: dict | object | None = _DEFAULT_ASSETS,
    text: str = "镜头一",
) -> dict:
    if generated_assets is _DEFAULT_ASSETS:
        generated_assets = {
            "storyboard_image": None,
            "storyboard_last_image": None,
            "video_clip": video_clip,
            "video_thumbnail": "reference_videos/thumbnails/E1U1.jpg",
            "video_uri": REMOTE_VIDEO_URI,
            "grid_id": None,
            "grid_cell_index": None,
            "status": "completed",
        }
    unit: dict = {
        "unit_id": "E1U1",
        "text": text,
        "duration_seconds": 4,
    }
    if generated_assets is not None:
        unit["generated_assets"] = generated_assets
    return unit


def _build_reference_episode(unit: dict) -> dict:
    return {
        "episode": 1,
        "title": "第一集",
        "content_mode": "narration",
        "generation_mode": "reference_video",
        "duration_seconds": 4,
        "summary": "demo",
        "novel": {"title": "RefDemo", "chapter": "第一章"},
        "video_units": [unit],
    }


def _create_reference_video_project(
    pm: ProjectManager,
    *,
    name: str = "refdemo",
    unit: dict | None = None,
    write_clip: bool = True,
    write_thumbnail: bool = True,
) -> Path:
    pm.create_project(name)
    pm.create_project_metadata(name, "RefDemo", "水墨风格，淡彩", "narration")

    project_dir = pm.get_project_path(name)
    project = pm.load_project(name)
    project["generation_mode"] = "reference_video"
    project["style_image"] = "style_reference.png"
    project["episodes"] = [
        {
            "episode": 1,
            "title": "第一集",
            "script_file": "scripts/episode_1.json",
        }
    ]
    pm.save_project(name, project)

    _write_bytes(project_dir / "style_reference.png", b"png")
    if write_clip:
        _write_bytes(project_dir / "reference_videos" / "E1U1.mp4", b"mp4")
    if write_thumbnail:
        _write_bytes(project_dir / "reference_videos" / "thumbnails" / "E1U1.jpg", b"jpg")

    if unit is None:
        unit = _build_unit(video_clip="reference_videos/E1U1.mp4")
    _write_json(project_dir / "scripts" / "episode_1.json", _build_reference_episode(unit))
    return project_dir


class TestProjectArchiveReferenceVideo:
    def test_canonical_resource_path_reference_videos(self):
        # Acceptance item: reference_videos takes the unit_id no-prefix branch (path shape is owned exclusively by
        # lib.project.resource_paths)
        assert resource_relative_path("reference_videos", "E1U1") == "reference_videos/E1U1.mp4"

    def test_round_trip_preserves_video_units(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        _create_reference_video_project(pm)
        service = ProjectArchiveService(pm)

        archive_path, _ = service.export_project("refdemo")
        shutil.rmtree(pm.get_project_path("refdemo"))

        result = service.import_project_archive(archive_path, uploaded_filename="refdemo.zip")

        assert result.project_name == "refdemo"
        project_dir = pm.get_project_path("refdemo")
        imported = json.loads((project_dir / "scripts" / "episode_1.json").read_text(encoding="utf-8"))
        assets = imported["video_units"][0]["generated_assets"]
        assert assets["video_clip"] == "reference_videos/E1U1.mp4"
        assert assets["video_thumbnail"] == "reference_videos/thumbnails/E1U1.jpg"
        # video_uri is a remote URL and must never be overwritten as a local path
        assert assets["video_uri"] == REMOTE_VIDEO_URI
        assert (project_dir / "reference_videos" / "E1U1.mp4").exists()
        assert (project_dir / "reference_videos" / "thumbnails" / "E1U1.jpg").exists()

    @pytest.mark.parametrize("canonical_exists", [True, False])
    def test_import_preserves_borrowed_video_and_thumbnail_bytes(self, tmp_path, canonical_exists):
        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(video_clip="reference_videos/borrowed.mp4")
        unit["generated_assets"]["video_thumbnail"] = "reference_videos/thumbnails/borrowed.jpg"
        project_dir = _create_reference_video_project(
            pm, unit=unit, write_clip=canonical_exists, write_thumbnail=canonical_exists
        )
        project = pm.load_project("refdemo")
        project["schema_version"] = 18
        _write_json(project_dir / "project.json", project)
        _write_bytes(project_dir / "reference_videos/borrowed.mp4", b"borrowed-video")
        _write_bytes(project_dir / "reference_videos/thumbnails/borrowed.jpg", b"borrowed-thumbnail")
        archive_path = tmp_path / "borrowed.zip"
        _make_manual_zip(project_dir, archive_path)
        target = ProjectManager(tmp_path / "imported")

        result = ProjectArchiveService(target).import_project_archive(
            archive_path, uploaded_filename="borrowed.zip", confirm_report=True
        )

        imported_dir = target.get_project_path(result.project_name)
        script = json.loads((imported_dir / "scripts/episode_1.json").read_text(encoding="utf-8"))
        assets = script["video_units"][0]["generated_assets"]
        assert (imported_dir / assets["video_clip"]).read_bytes() == b"borrowed-video"
        assert (imported_dir / assets["video_thumbnail"]).read_bytes() == b"borrowed-thumbnail"

    def test_import_migrates_legacy_per_shot_duration_before_validation(self, tmp_path):
        """Units in existing archives still have the pre-consolidation shape (duration on shots, no unit-level
        duration_seconds): structural validation requires duration_seconds within a sane range, so if it ran before
        the migration such archives would be rejected outright and never reach the migrator that can fix them.
        The repair must run the migration once before validation; shot text is then joined back into the unit
        text by the schema migration chain.
        """
        pm = ProjectManager(tmp_path / "projects")
        legacy_unit = {
            "unit_id": "E1U1",
            "shots": [{"duration": 4, "text": "镜头一"}],
            "references": [],
            "generated_assets": {
                "storyboard_image": None,
                "storyboard_last_image": None,
                "video_clip": "reference_videos/E1U1.mp4",
                "video_thumbnail": "reference_videos/thumbnails/E1U1.jpg",
                "video_uri": REMOTE_VIDEO_URI,
                "grid_id": None,
                "grid_cell_index": None,
                "status": "completed",
            },
        }
        project_dir = _create_reference_video_project(pm, unit=legacy_unit)
        # An archive without schema_version is treated as the earliest version: import runs the full migration chain,
        # and duration consolidation completes along the chain.
        project_file = project_dir / "project.json"
        payload = json.loads(project_file.read_text(encoding="utf-8"))
        payload.pop("schema_version", None)
        project_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        service = ProjectArchiveService(pm)

        archive_path = tmp_path / "legacy-duration.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="legacy-duration.zip")

        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        unit = imported["video_units"][0]
        assert unit["duration_seconds"] == 4
        assert "shots" not in unit
        assert unit["text"] == "镜头一"

    @pytest.mark.parametrize(("legacy_seconds", "expected"), [(4, 4), (9, 10)])
    def test_import_migration_takes_the_union_of_both_bucket_tiers(self, tmp_path, legacy_seconds, expected):
        """Units of a reference project land in r2v or i2v depending on available reference images: import
        consolidation takes the union of both buckets' declared sets, the same rule as online content review.

        r2v is [6, 10], i2v is [4, 6, 8], union [4, 6, 8, 10]: 4 s is only valid in i2v, so taking tiers from r2v
        alone would change it to 6; 9 s is invalid in both buckets, taking tiers from i2v alone would drop it to 8,
        and keeping it as is would not be a member of either bucket.
        """
        pm = ProjectManager(tmp_path / "projects")
        legacy_unit = {
            "unit_id": "E1U1",
            "shots": [{"duration": legacy_seconds, "text": "镜头一"}],
            "references": [],
            "generated_assets": {
                "storyboard_image": None,
                "storyboard_last_image": None,
                "video_clip": "reference_videos/E1U1.mp4",
                "video_thumbnail": "reference_videos/thumbnails/E1U1.jpg",
                "video_uri": REMOTE_VIDEO_URI,
                "grid_id": None,
                "grid_cell_index": None,
                "status": "completed",
            },
        }
        project_dir = _create_reference_video_project(pm, unit=legacy_unit)
        project_file = project_dir / "project.json"
        payload = json.loads(project_file.read_text(encoding="utf-8"))
        payload["video_provider_r2v"] = "minimax/MiniMax-Hailuo-2.3"
        payload["video_provider_i2v"] = "gemini-aistudio/veo-3.1-generate-preview"
        payload.pop("schema_version", None)
        project_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        assert _durations("minimax", "MiniMax-Hailuo-2.3") == [6, 10]
        assert _durations("gemini-aistudio", "veo-3.1-generate-preview") == [4, 6, 8]

        service = ProjectArchiveService(pm)
        archive_path = tmp_path / "legacy-two-buckets.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="legacy-two-buckets.zip")

        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        assert imported["video_units"][0]["duration_seconds"] == expected

    def test_import_resolves_tiers_for_legacy_provider_alias(self, tmp_path):
        """Archive repair runs before provider normalization: tiers must also be resolved while video_backend is still
        a legacy alias.

        If resolution fails it falls back to the structural clamp, freezing a non-tier seconds value, and the
        migration is idempotent - once migrate_project_dir has normalized the provider there is no second chance
        to pick a tier.
        """
        pm = ProjectManager(tmp_path / "projects")
        legacy_unit = {
            "unit_id": "E1U1",
            "shots": [{"duration": 6, "text": "镜头一"}, {"duration": 4, "text": "镜头二"}],
            "references": [],
            "generated_assets": {
                "storyboard_image": None,
                "storyboard_last_image": None,
                "video_clip": "reference_videos/E1U1.mp4",
                "video_thumbnail": "reference_videos/thumbnails/E1U1.jpg",
                "video_uri": REMOTE_VIDEO_URI,
                "grid_id": None,
                "grid_cell_index": None,
                "status": "completed",
            },
        }
        project_dir = _create_reference_video_project(pm, unit=legacy_unit)
        # Legacy alias: tiers can only be obtained by looking up the registry after normalization.
        project_file = project_dir / "project.json"
        payload = json.loads(project_file.read_text(encoding="utf-8"))
        payload["video_backend"] = "gemini/veo-3.1-generate-preview"
        payload.pop("schema_version", None)
        project_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        service = ProjectArchiveService(pm)
        archive_path = tmp_path / "legacy-alias.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="legacy-alias.zip")

        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        # The 10 s sum is not a tier member for this model; after tier selection the written seconds must be a member.
        veo_tiers = _durations("gemini-aistudio", "veo-3.1-generate-preview")
        assert imported["video_units"][0]["duration_seconds"] in veo_tiers

    def test_import_restores_video_clip_from_version(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        # video_clip points to a stale version path; the current file is materialized by backtracking via versions.json
        unit = _build_unit(
            video_clip="versions/reference_videos/E1U1_v9.mp4",
            generated_assets={
                "storyboard_image": None,
                "video_clip": "versions/reference_videos/E1U1_v9.mp4",
                "video_thumbnail": None,
                "video_uri": None,
                "status": "completed",
            },
        )
        project_dir = _create_reference_video_project(pm, unit=unit, write_clip=False, write_thumbnail=False)
        service = ProjectArchiveService(pm)

        _write_json(
            project_dir / "versions" / "versions.json",
            {
                "reference_videos": {
                    "E1U1": {
                        "current_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "file": "versions/reference_videos/E1U1_v1.mp4",
                                "prompt": "vp1",
                                "created_at": "2024-01-01",
                            }
                        ],
                    }
                }
            },
        )
        _write_bytes(project_dir / "versions" / "reference_videos" / "E1U1_v1.mp4", b"mp4-v1")

        archive_path = tmp_path / "legacy.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="legacy.zip")

        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        assert imported["video_units"][0]["generated_assets"]["video_clip"] == "reference_videos/E1U1.mp4"
        assert (pm.get_project_path(result.project_name) / "reference_videos" / "E1U1.mp4").exists()
        assert result.diagnostics["auto_fixed"]

    def test_import_backfills_missing_generated_assets(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(video_clip=None, generated_assets=None)
        project_dir = _create_reference_video_project(pm, unit=unit, write_clip=False, write_thumbnail=False)
        service = ProjectArchiveService(pm)

        archive_path = tmp_path / "legacy.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="legacy.zip")

        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        assets = imported["video_units"][0]["generated_assets"]
        assert isinstance(assets, dict)
        assert "video_thumbnail" in assets
        assert assets["status"] == "pending"

    def test_import_resets_invalid_generated_assets(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(video_clip=None, generated_assets="corrupted-value")
        project_dir = _create_reference_video_project(pm, unit=unit, write_clip=False, write_thumbnail=False)
        service = ProjectArchiveService(pm)

        archive_path = tmp_path / "invalid-assets.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="invalid-assets.zip")

        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        assets = imported["video_units"][0]["generated_assets"]
        assert isinstance(assets, dict)
        assert assets["status"] == "pending"
        assert any(item["code"] == "invalid_generated_assets" for item in result.diagnostics["auto_fixed"])

    def test_export_resets_invalid_generated_assets(self, tmp_path):
        # Export and import share _repair_project_tree, but export repairs a snapshot copy: the package has a clean
        # structure, while dirty values on the source project's disk stay as they are (export does not change user data).
        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(video_clip=None, generated_assets="corrupted-value")
        project_dir = _create_reference_video_project(pm, unit=unit, write_clip=False, write_thumbnail=False)
        service = ProjectArchiveService(pm)

        diagnostics = service.get_export_diagnostics("refdemo")
        assert any(item["code"] == "invalid_generated_assets" for item in diagnostics["auto_fixed"])

        archive_path, _ = service.export_project("refdemo")
        try:
            with zipfile.ZipFile(archive_path) as archive:
                exported = json.loads(archive.read("refdemo/scripts/episode_1.json").decode("utf-8"))
        finally:
            archive_path.unlink(missing_ok=True)

        assets = exported["video_units"][0]["generated_assets"]
        assert isinstance(assets, dict)
        assert assets["status"] == "pending"

        on_disk = json.loads((project_dir / "scripts" / "episode_1.json").read_text(encoding="utf-8"))
        assert on_disk["video_units"][0]["generated_assets"] == "corrupted-value"

    def test_import_adds_placeholder_for_missing_character_speaker(self, tmp_path):
        # A speaker slot syntactically implies a character: when the definition is missing, as with narration/drama,
        # a placeholder definition is added automatically.
        # The placeholder's description is left empty so repair text is not used as the prompt for generating the sheet.
        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(
            video_clip="reference_videos/E1U1.mp4",
            text="@[幽灵] 立在门口。\n@[幽灵]{谁在那儿？}",
        )
        project_dir = _create_reference_video_project(pm, unit=unit)
        service = ProjectArchiveService(pm)

        archive_path = tmp_path / "missing-char.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, confirm_report=True, uploaded_filename="missing-char.zip")

        imported_project = pm.load_project(result.project_name)
        assert imported_project["characters"]["幽灵"]["description"] == ""
        # The placeholder went into the report confirmed before import; diagnostics after a successful import do not
        # list it again.
        report = load_migration_report(pm.get_project_path(result.project_name))
        assert report is not None
        assert [(item.code, item.params) for item in report.adjusted] == [
            ("placeholder_asset_added", {"asset_type": "character", "name": "幽灵"})
        ]
        assert not any(item["code"] == "placeholder_character_added" for item in result.diagnostics["auto_fixed"])

    def test_import_warns_without_blocking_on_unresolved_mention(self, tmp_path):
        # @[name] in body text is a derived source resolved only at execution time: being unregistered only means no
        # reference image here; import completes as usual, leaving only a non-blocking warning.
        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(
            video_clip="reference_videos/E1U1.mp4",
            text="雨夜的 @[缺失场景] 里，@[缺失道具] 摆在桌上。",
        )
        project_dir = _create_reference_video_project(pm, unit=unit)
        service = ProjectArchiveService(pm)

        archive_path = tmp_path / "unresolved-mention.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="unresolved-mention.zip")

        warnings = [item for item in result.diagnostics["warnings"] if item["code"] == "unresolved_mention"]
        assert len(warnings) == 1
        assert "缺失场景" in warnings[0]["message"]
        assert "缺失道具" in warnings[0]["message"]
        imported = json.loads(
            (pm.get_project_path(result.project_name) / "scripts" / "episode_1.json").read_text(encoding="utf-8")
        )
        assert imported["video_units"][0]["text"] == unit["text"]
        # Unresolved mentions get no placeholder definition - only speaker slots imply the asset type.
        imported_project = pm.load_project(result.project_name)
        assert "缺失场景" not in imported_project["characters"]

    def test_import_resolves_nfc_speaker_against_nfd_registered_character(self, tmp_path):
        # Speaker names are normalized to NFC (see lib.project.asset_types.normalize_asset_name), while the registered
        # character key may still be the stored NFD form; the self-heal logic must treat them as equal instead of
        # misjudging a registered character as missing and adding a duplicate placeholder definition.
        import unicodedata

        name_nfd = unicodedata.normalize("NFD", "Hiếu")
        name_nfc = unicodedata.normalize("NFC", "Hiếu")
        assert name_nfd != name_nfc

        pm = ProjectManager(tmp_path / "projects")
        unit = _build_unit(
            video_clip="reference_videos/E1U1.mp4",
            text=f"@[{name_nfc}] 走进门。\n@[{name_nfc}]{{我回来了。}}",
        )
        project_dir = _create_reference_video_project(pm, unit=unit)
        project = pm.load_project("refdemo")
        project["characters"][name_nfd] = {"description": "x"}
        pm.save_project("refdemo", project)

        service = ProjectArchiveService(pm)
        archive_path = tmp_path / "nfc-nfd.zip"
        _make_manual_zip(project_dir, archive_path)
        shutil.rmtree(project_dir)

        result = service.import_project_archive(archive_path, uploaded_filename="nfc-nfd.zip")

        imported_project = pm.load_project(result.project_name)
        assert imported_project["characters"].keys() == {name_nfd}
        assert not any(item["code"] == "placeholder_character_added" for item in result.diagnostics["auto_fixed"])
        assert not any(item["code"] == "unresolved_mention" for item in result.diagnostics["warnings"])
