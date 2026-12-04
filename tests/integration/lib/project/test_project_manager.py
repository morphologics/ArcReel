import json
import shutil
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.artifacts.artifact_manifest import ArtifactKey, ArtifactManifestEntry, ProjectArtifactManifestAdapter
from lib.backends.providers import CallPurpose
from lib.project import project_trash
from lib.project.project_manager import EmptySourceError, ProjectManager
from tests.fakes import use_text_generator


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _narration_script(resource_id: str) -> dict:
    return {
        "episode": 1,
        "title": "Episode 1",
        "content_mode": "narration",
        "duration_seconds": 4,
        "summary": "",
        "novel": {"title": "Demo", "chapter": "Chapter 1"},
        "segments": [
            {
                "segment_id": resource_id,
                "duration_seconds": 4,
                "segment_break": False,
                "novel_text": "text",
                "characters_in_segment": [],
                "scenes": [],
                "props": [],
                "image_prompt": "image",
                "video_prompt": "video",
                "generated_assets": {},
            }
        ],
    }


def _seed_episode_resource_claims(project_dir: Path, resource_id: str):
    adapter = ProjectArtifactManifestAdapter(project_dir)
    keys = ArtifactKey.episode_resource_artifacts(1, resource_id)
    for index, key in enumerate(keys):
        adapter.put_entry(
            key,
            ArtifactManifestEntry(
                artifact_path=f"formal/{resource_id}-{index}.bin",
                basis_digest=f"sha256-v1:{index:064x}",
            ),
        )
    return adapter, keys


class _FakeTextBackend:
    def __init__(self, language: str = "zh"):
        self._language = language
        self.last_request = None

    @property
    def name(self):
        return "fake"

    @property
    def model(self):
        return "fake-model"

    @property
    def capabilities(self):
        return set()

    async def generate(self, request):
        from lib.backends.text_backends.base import TextGenerationResult

        self.last_request = request
        return TextGenerationResult(
            text=json.dumps(
                {
                    "synopsis": "故事梗概",
                    "genre": "悬疑",
                    "theme": "真相",
                    "world_setting": "古代",
                    "language": self._language,
                },
                ensure_ascii=False,
            ),
            provider="fake",
            model="fake-model",
        )


class TestProjectManager:
    @pytest.mark.asyncio
    async def test_generate_overview_declares_project_overview_purpose(self, tmp_path, monkeypatch):
        from lib.backends.text_generator import TextGenerator

        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        _write(pm.get_project_path("demo") / "source" / "1.txt", "source body")
        captured: dict[str, object] = {}
        original_create = TextGenerator.create

        async def capture_create(task_type, project_name=None, *, purpose):
            captured["purpose"] = purpose
            return await original_create(task_type, project_name, purpose=purpose)

        async def fake_backend(*args, **kwargs):
            return _FakeTextBackend(), SimpleNamespace(
                provider_id="gemini-aistudio", max_output_tokens=None, is_custom=False, reasoning_effort=None
            )

        use_text_generator(monkeypatch, capture_create)
        monkeypatch.setattr("lib.backends.text_generator.resolve_and_assemble_text", fake_backend)

        overview = await pm.generate_overview("demo")

        assert overview["genre"] == "悬疑"
        assert captured["purpose"] is CallPurpose.PROJECT_OVERVIEW

    def test_delete_continues_after_a_concurrent_cleanup_removed_an_empty_subdirectory(self, tmp_path, monkeypatch):
        """A concurrent leftover-directory cleanup removed an empty directory mid-delete: rmtree reports the directory
        missing, but the project directory is still there and must be fully deleted.
        """
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        real_rmtree = shutil.rmtree
        raced: list[Path] = []

        def _rmtree_raced_by_cleanup(path):
            if not raced:
                raced.append(path)
                raise FileNotFoundError(path / "videos")
            real_rmtree(path)

        monkeypatch.setattr(shutil, "rmtree", _rmtree_raced_by_cleanup)
        pm.delete_project_directory("demo")
        assert raced == [project_dir]
        assert not project_dir.exists()

    def test_filesystem_script_binding_forgets_unbound_resource_claims(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        (project_dir / "scripts" / "episode_1.json").write_text(
            json.dumps(_narration_script("E1S02")),
            encoding="utf-8",
        )
        adapter, old_keys = _seed_episode_resource_claims(project_dir, "E1S01")

        pm.sync_episode_from_script("demo", "episode_1.json")

        assert pm.load_project("demo")["episodes"][0]["script_file"] == "scripts/episode_1.json"
        assert all(adapter.get_entry(key) is None for key in old_keys)

    def test_save_script_binding_forgets_unbound_resource_claims(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        adapter, old_keys = _seed_episode_resource_claims(project_dir, "E1S01")

        pm.save_script("demo", _narration_script("E1S02"), "episode_1.json", validate=False)

        assert pm.load_project("demo")["episodes"][0]["script_file"] == "scripts/episode_1.json"
        assert all(adapter.get_entry(key) is None for key in old_keys)

    def test_project_and_status_lifecycle(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")

        # products is part of the project scaffold like the other three asset kinds
        assert (project_dir / "products").is_dir()

        _write(project_dir / "source" / "a.txt", "source")
        _write(project_dir / "scripts" / "episode_1.json", "{}")
        _write(project_dir / "characters" / "alice.png", "x")
        _write(project_dir / "scenes" / "s.png", "x")
        _write(project_dir / "props" / "p.png", "x")
        _write(project_dir / "products" / "杯.png", "x")
        _write(project_dir / "storyboards" / "scene_1.png", "x")
        _write(project_dir / "videos" / "scene_1.mp4", "x")
        _write(project_dir / "output" / "final.mp4", "x")

        assert "demo" in pm.list_projects()
        status = pm.get_project_status("demo")
        assert status["current_stage"] == "completed"
        assert status["source_files"] == ["a.txt"]
        assert status["products"] == ["杯.png"]

        assert pm.project_exists("demo")
        loaded = pm.load_project("demo")
        assert loaded["title"] == "Demo"

        loaded["style"] = "Noir"
        pm.save_project("demo", loaded)
        assert pm.load_project("demo")["style"] == "Noir"

    def test_create_project_metadata_rejects_legacy_image_backend(self, tmp_path):
        """Data-layer guard: extras containing the retired image_backend -> ValueError right away, never write back the
        legacy shape.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        with pytest.raises(ValueError, match="image_backend"):
            pm.create_project_metadata(
                "demo", "Demo", "Anime", "narration", extras={"image_backend": "openai/gpt-image-1"}
            )

    def test_create_project_metadata_accepts_new_image_provider_fields(self, tmp_path):
        """New fields image_provider_t2i/i2i are written normally (unaffected by the guard)."""
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        project = pm.create_project_metadata(
            "demo", "Demo", "Anime", "narration", extras={"image_provider_t2i": "openai/gpt-image-1"}
        )
        assert project["image_provider_t2i"] == "openai/gpt-image-1"

    def test_create_project_metadata_is_latest_schema_with_empty_whole_source_files(self, tmp_path):
        """A new project is in the latest schema shape: the version matches the migration target, and the whole-source file
        list starts as an empty list.
        """
        from lib.project.project_migrations import CURRENT_SCHEMA_VERSION

        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        project = pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        assert project["schema_version"] == CURRENT_SCHEMA_VERSION
        assert project["whole_source_files"] == []
        assert "planning_cursor" not in project

    def test_project_identifier_validation_and_empty_title(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")

        with pytest.raises(ValueError, match=r"Project identifier may only contain English letters, digits and hyphens"):
            pm.create_project("bad name")
        with pytest.raises(ValueError, match=r"Project identifier may only contain English letters, digits and hyphens"):
            pm.create_project("bad_name")

        pm.create_project("demo")
        project = pm.create_project_metadata("demo", "")

        # An empty title is kept as an empty string, with the frontend i18n as fallback; no longer falls back to
        # project_name (slug)
        assert project["title"] == ""

    def test_create_project_metadata_preserves_cjk_title(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_name = pm.generate_project_name("第1集")
        pm.create_project(project_name)
        project = pm.create_project_metadata(project_name, "第1集")
        assert project["title"] == "第1集"

    def test_generate_project_name_is_unique_and_safe(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")

        first = pm.generate_project_name("My Demo Project")
        second = pm.generate_project_name("我的项目")
        third = pm.generate_project_name("第1集")

        assert first.startswith("my-demo-project-")
        # CJK titles / titles reduced to isolated digits all collapse to the neutral prefix proj-, avoiding a misleading slug
        assert second.startswith("proj-")
        assert third.startswith("proj-")
        assert first != second != third
        assert pm.normalize_project_name(first) == first
        assert pm.normalize_project_name(second) == second
        assert pm.normalize_project_name(third) == third

    def test_generate_project_name_truncates_before_letter_check(self, tmp_path):
        # When the first 24 characters of a long ASCII title are all digits/hyphens and the letters get cut off, it should
        # collapse to proj- rather than return a digits-only slug like "1234567890-1234567890-12".
        pm = ProjectManager(tmp_path / "projects")
        candidate = pm.generate_project_name("1234567890-1234567890-1234-letters")
        assert candidate.startswith("proj-")

    def test_script_operations_and_scene_updates(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")

        script = {
            "episode": 1,
            "title": "第一集",
            "content_mode": "narration",
            "segments": [{"segment_id": "E1S01", "duration_seconds": 4}],
        }
        path = pm.save_script("demo", script, "episode_1.json", validate=False)
        assert path.name == "episode_1.json"

        loaded = pm.load_script("demo", "episode_1.json")
        assert loaded["segments"][0]["segment_id"] == "E1S01"
        assert pm.list_scripts("demo") == ["episode_1.json"]

        synced = pm.sync_episode_from_script("demo", "episode_1.json")
        assert synced["episodes"][0]["episode"] == 1

        drama_script = {
            "episode": 2,
            "title": "第二集",
            "content_mode": "drama",
            "scenes": [{"scene_id": "E2S01", "duration_seconds": 8, "generated_assets": {}}],
        }
        pm.save_script("demo", drama_script, "episode_2.json", validate=False)

        # update_scene_asset + pending helpers
        narration_script = pm.load_script("demo", "episode_1.json")
        narration_script["segments"][0]["generated_assets"] = {}
        pm.save_script("demo", narration_script, "episode_1.json", validate=False)

        pm.update_scene_asset(
            "demo",
            "episode_1.json",
            "E1S01",
            "storyboard_image",
            "storyboards/scene_E1S01.png",
        )
        updated = pm.load_script("demo", "episode_1.json")
        assert updated["segments"][0]["generated_assets"]["status"] == "storyboard_ready"

        pending_video = pm.get_pending_scenes("demo", "episode_1.json", "video_clip")
        assert len(pending_video) == 1

        # get_scenes_needing_storyboard
        drama = pm.load_script("demo", "episode_2.json")
        drama["scenes"][0]["generated_assets"] = {"storyboard_image": None}
        pm.save_script("demo", drama, "episode_2.json", validate=False)
        assert len(pm.get_scenes_needing_storyboard("demo", "episode_2.json")) == 1

        with pytest.raises(KeyError):
            pm.update_scene_asset("demo", "episode_1.json", "NOT_FOUND", "video_clip", "x.mp4")

    def test_locked_script_helpers_drama_paths(self, tmp_path):
        """Covers the helpers migrated to locked_script on the drama/scenes branch."""
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "drama")

        drama_script = {
            "episode": 1,
            "title": "第一集",
            "content_mode": "drama",
            "scenes": [
                {"scene_id": "001", "duration_seconds": 6, "generated_assets": {}},
                {"scene_id": "002", "duration_seconds": 4, "generated_assets": {}},
            ],
        }
        pm.save_script("demo", drama_script, "episode_1.json", validate=False)

        # update_scene_asset takes the drama/scenes branch (else: scene_id)
        pm.update_scene_asset("demo", "episode_1.json", "001", "storyboard_image", "sb/001.png")
        loaded = pm.load_script("demo", "episode_1.json")
        assert loaded["scenes"][0]["generated_assets"]["storyboard_image"] == "sb/001.png"

    def test_scene_asset_restore_across_scripts_only_rewrites_canonical_names(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        pm.save_script("demo", _narration_script("E1S01"), "episode_1.json", validate=False)
        scripts_dir = project_dir / "scripts"
        for name in ("episode_1_backup.json", "custom.json"):
            (scripts_dir / name).write_text(json.dumps(_narration_script("E1S01")), encoding="utf-8")
        untouched = {name: (scripts_dir / name).read_bytes() for name in ("episode_1_backup.json", "custom.json")}

        changed = pm.update_scene_asset_across_scripts(
            "demo",
            ["custom.json", "episode_1.json", "episode_1_backup.json"],
            "E1S01",
            "storyboard_image",
            "storyboards/scene_E1S01.png",
        )

        assert changed == ("episode_1.json",)
        assert {name: (scripts_dir / name).read_bytes() for name in untouched} == untouched
        assert pm.load_project("demo")["episodes"][0]["script_file"] == "scripts/episode_1.json"

    def test_batch_update_scene_assets_persists_all(self, tmp_path):
        """batch_update_scene_assets writes several shots within a single lock and persists all updates when every id hits."""
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "drama")
        pm.save_script(
            "demo",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "drama",
                "scenes": [
                    {"scene_id": "001", "duration_seconds": 4, "generated_assets": {}},
                    {"scene_id": "002", "duration_seconds": 4},
                ],
            },
            "episode_1.json",
            validate=False,
        )

        # Empty updates return early
        assert pm.batch_update_scene_assets("demo", "episode_1.json", []) == {}

        pm.batch_update_scene_assets(
            "demo",
            "episode_1.json",
            [
                ("001", "storyboard_image", "sb/001.png"),
                ("002", "video_clip", "v/002.mp4"),
            ],
        )
        loaded = pm.load_script("demo", "episode_1.json")
        by_id = {s["scene_id"]: s for s in loaded["scenes"]}
        assert by_id["001"]["generated_assets"]["storyboard_image"] == "sb/001.png"
        assert by_id["002"]["generated_assets"]["video_clip"] == "v/002.mp4"

        # narration/segments branch: the same helper indexes by segment_id
        pm.save_script(
            "demo",
            {
                "episode": 2,
                "title": "第二集",
                "content_mode": "narration",
                "segments": [{"segment_id": "E2S01", "duration_seconds": 4}],
            },
            "episode_2.json",
            validate=False,
        )
        pm.batch_update_scene_assets("demo", "episode_2.json", [("E2S01", "storyboard_image", "sb/E2S01.png")])
        seg = pm.load_script("demo", "episode_2.json")["segments"][0]
        assert seg["generated_assets"]["storyboard_image"] == "sb/E2S01.png"

    def test_batch_update_scene_assets_fails_loud_on_missing_ids(self, tmp_path):
        """batch_update raises KeyError listing all missing ids when a scene_id does not exist, and the whole with body rolls
        back without writing.

        Aligned with the single update_scene_asset fail-loud: a silent no-op would make the worker think all N clips were
        updated, SSE broadcast all updated, and the UI stay pending forever; failures must be explicitly visible.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "drama")
        pm.save_script(
            "demo",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "drama",
                "scenes": [
                    {"scene_id": "001", "duration_seconds": 4, "generated_assets": {}},
                ],
            },
            "episode_1.json",
            validate=False,
        )

        with pytest.raises(KeyError, match="999"):
            pm.batch_update_scene_assets(
                "demo",
                "episode_1.json",
                [
                    ("001", "storyboard_image", "sb/001.png"),
                    ("999", "video_clip", "ignored.mp4"),
                ],
            )

        # Whole rollback: the matched "001" is not persisted either (same as single update_scene_asset: raising inside the
        # with body skips write-back)
        loaded = pm.load_script("demo", "episode_1.json")
        assert loaded["scenes"][0]["generated_assets"] == {}

    def test_update_character_sheet_success_and_missing(self, tmp_path):
        """update_character_sheet writes the sheet path; when the character is missing it raises inside the lock and skips
        the write-back.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "drama")
        pm.save_script(
            "demo",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "drama",
                "characters": {"张三": {"description": "x"}},
                "scenes": [],
            },
            "episode_1.json",
            validate=False,
        )

        pm.update_character_sheet("demo", "episode_1.json", "张三", "sheets/zhangsan.png")
        loaded = pm.load_script("demo", "episode_1.json")
        assert loaded["characters"]["张三"]["character_sheet"] == "sheets/zhangsan.png"

        with pytest.raises(KeyError):
            pm.update_character_sheet("demo", "episode_1.json", "李四", "sheets/lisi.png")

    def test_save_script_rejects_mismatch_before_write(self, tmp_path):
        """save_script must fail fast before writing when filename and the internal episode disagree.

        Regression (codex review): the old version put the check in sync_episode_from_script, causing a partial commit
        where the script file was atomically written but project.json not synced.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")

        bad = {
            "episode": 1,
            "title": "第十集错误标题",
            "content_mode": "narration",
            "summary": "摘要",
            "novel": {"title": "小说", "chapter": "第一章"},
            "segments": [],
        }
        # bad is structurally valid (only the episode mismatches): after the guard lets it through, the consistency check
        # fails fast, verifying the guard does not misfire
        with pytest.raises(ValueError, match="does not match its owning"):
            pm.save_script("demo", bad, "episode_10.json")

        # Key assertion: the file must not be written to disk (atomicity preserved)
        scripts_dir = pm.get_project_path("demo") / "scripts"
        assert not (scripts_dir / "episode_10.json").exists()

    @pytest.mark.parametrize("bogus_episode", [True, 0, -1])
    def test_malformed_script_episode_does_not_reach_the_ledger(self, tmp_path, bogus_episode):
        """Script JSON is also read raw: an internal episode that is not a positive integer is treated as "no episode number
        recorded", and ownership still follows the file name.

        Accepting it as an episode number would make episode metadata sync write an `episode: True` / `0` entry into the
        ledger, while the ledger only accepts positive integers as episode numbers; that entry would then be claimed by no
        episode and make target state planning reject the whole project.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        script = {**_narration_script("E1S01"), "episode": bogus_episode}

        pm.save_script("demo", script, "episode_1.json", validate=False)

        [entry] = pm.load_project("demo")["episodes"]
        # True == 1, so comparing by value cannot tell them apart: the type of the episode number is itself part of the
        # assertion.
        assert (type(entry["episode"]), entry["episode"], entry["script_file"]) == (int, 1, "scripts/episode_1.json")

    def test_filename_whose_episode_number_is_not_positive_is_rejected(self, tmp_path):
        """`episode_0.json`: 0 corresponds to no episode; accepting it as ownership would add an `episode: 0` entry to the
        ledger.
        """
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        script = _narration_script("E1S01")

        assert ProjectManager.filename_episode("episode_0.json") is None
        with pytest.raises(ValueError, match="does not have a canonical file name"):
            pm.save_script("demo", script, "episode_0.json", validate=False)
        assert not (project_dir / "scripts" / "episode_0.json").exists()
        assert pm.load_project("demo")["episodes"] == []

    @pytest.mark.parametrize("filename", ["episode_1.json", "scripts/episode_1.json"])
    def test_canonical_filename_matching_the_script_episode_goes_through(self, tmp_path, filename):
        """Both spellings of the canonical name point to the same script: the write accepts it and registers it as
        episode 1's binding.
        """
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")

        pm.save_script("demo", _narration_script("E1S01"), filename, validate=False)

        stored = json.loads((project_dir / "scripts" / "episode_1.json").read_text(encoding="utf-8"))
        assert stored["segments"][0]["segment_id"] == "E1S01"
        assert pm.load_project("demo")["episodes"] == [
            {
                "episode": 1,
                "source_origin": "none",
                "title": "Episode 1",
                "script_file": "scripts/episode_1.json",
                # When the script is written, record the highest entry number used in this episode
                "item_id_high_water": 1,
            }
        ]

    @pytest.mark.parametrize(
        "filename", ["custom.json", "scripts/ep1.json", "episode_1_old.json", "scripts/drafts/episode_1.json"]
    )
    def test_filename_that_is_not_the_canonical_name_is_rejected(self, tmp_path, filename):
        """Reject a file name that is not the canonical name: nothing is written, and externally written files are not
        registered as episode bindings either.
        """
        pm = ProjectManager(tmp_path / "projects")
        project_dir = pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")
        script = _narration_script("E1S01")
        stored = project_dir / "scripts" / ProjectManager.normalize_script_filename(filename)

        with pytest.raises(ValueError, match="does not have a canonical file name"):
            ProjectManager.require_filename_episode_consistency({}, filename)
        with pytest.raises(ValueError, match="does not have a canonical file name"):
            pm.save_script("demo", script, filename, validate=False)
        assert not stored.exists()

        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_text(json.dumps(script), encoding="utf-8")
        with pytest.raises(ValueError, match="does not have a canonical file name"):
            pm.sync_episode_from_script("demo", filename)
        assert pm.load_project("demo").get("episodes", []) == []

    def test_sync_episode_rejects_filename_episode_mismatch(self, tmp_path):
        """Sync must be refused when the episode number implied by the file name differs from the episode field in the
        script.

        Regression: AI generated episode_10.json with internal episode=1, which overwrote episode 1's entry, lost
        episode 10, and triggered an SSE loop that kept touching metadata.updated_at.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")

        ep1 = {
            "episode": 1,
            "title": "第一集原标题",
            "content_mode": "narration",
            "segments": [{"segment_id": "E1S01", "duration_seconds": 4}],
        }
        pm.save_script("demo", ep1, "episode_1.json", validate=False)

        # Forge a bad script: file name episode_10.json but internal episode=1 (AI hallucination scenario)
        corrupted = {
            "episode": 1,
            "title": "第十集错误标题",
            "content_mode": "narration",
            "segments": [{"segment_id": "E10S01", "duration_seconds": 4}],
        }
        # Bypass potential future validation in save_script and write directly to disk to simulate a historical artifact
        scripts_dir = pm.get_project_path("demo") / "scripts"
        (scripts_dir / "episode_10.json").write_text(json.dumps(corrupted, ensure_ascii=False), encoding="utf-8")

        with pytest.raises(ValueError, match="does not match its owning"):
            pm.sync_episode_from_script("demo", "episode_10.json")

        # Episode 1's entry in project.json must stay unpolluted
        proj = pm.load_project("demo")
        ep1_entry = next(ep for ep in proj["episodes"] if ep["episode"] == 1)
        assert ep1_entry["title"] == "第一集原标题"
        assert ep1_entry["script_file"] == "scripts/episode_1.json"

    def test_load_script_strips_scripts_prefix(self, tmp_path):
        """load_script / save_script / update_scene_asset should accept file names with a scripts/ prefix"""
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "narration")

        script = {
            "episode": 1,
            "title": "第一集",
            "content_mode": "narration",
            "segments": [{"segment_id": "E1S01", "duration_seconds": 4, "generated_assets": {}}],
        }
        pm.save_script("demo", script, "episode_1.json", validate=False)

        # Plain file name
        loaded1 = pm.load_script("demo", "episode_1.json")
        assert loaded1["episode"] == 1

        # With scripts/ prefix (the format the frontend sends)
        loaded2 = pm.load_script("demo", "scripts/episode_1.json")
        assert loaded2["episode"] == 1

        # save_script should also accept a prefixed file name
        script["title"] = "修改后"
        pm.save_script("demo", script, "scripts/episode_1.json", validate=False)
        loaded3 = pm.load_script("demo", "episode_1.json")
        assert loaded3["title"] == "修改后"

        # update_scene_asset should also accept it
        pm.update_scene_asset(
            "demo", "scripts/episode_1.json", "E1S01", "storyboard_image", "storyboards/scene_E1S01.png"
        )
        updated = pm.load_script("demo", "episode_1.json")
        assert updated["segments"][0]["generated_assets"]["storyboard_image"] == "storyboards/scene_E1S01.png"

    def test_normalize_and_templates(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", "Anime", "drama")

        scene = {"scene_id": "S1", "generated_assets": {}}
        normalized = pm.normalize_scene(scene)
        assert normalized["scene_id"] == "S1"
        assert normalized["generated_assets"]["status"] == "pending"

        assert pm.update_scene_status({"generated_assets": {"video_clip": "v.mp4"}}) == "completed"
        assert pm.update_scene_status({"generated_assets": {"storyboard_image": "s.png"}}) == "storyboard_ready"
        assert pm.update_scene_status({"generated_assets": {}}) == "pending"

    @pytest.mark.parametrize("dirty", [None, "bad", ["bad"], 123, False])
    def test_update_scene_status_recovers_from_corrupted_generated_assets(self, tmp_path, dirty):
        """When an external edit corrupts generated_assets into a non-dict shape, treat it as no assets instead of raising
        AttributeError.
        """
        pm = ProjectManager(tmp_path / "projects")
        scene = {"scene_id": "S1", "generated_assets": dirty}

        assert pm.update_scene_status(scene) == "pending"
        assert scene["generated_assets"] == {"status": "pending"}

    @pytest.mark.parametrize("dirty", [None, "bad", ["bad"], 123, False])
    def test_normalize_scene_recovers_from_corrupted_generated_assets(self, tmp_path, dirty):
        """normalize_scene is the public entry before update_scene_status and also needs to tolerate corrupted
        generated_assets.
        """
        pm = ProjectManager(tmp_path / "projects")
        scene = {"scene_id": "S1", "generated_assets": dirty}

        normalized = pm.normalize_scene(scene)

        assert normalized["generated_assets"]["status"] == "pending"

    def test_entity_and_batch_management_and_paths(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")

        pm.add_project_character("demo", "Alice", "hero", "soft")
        pm.update_project_character_sheet("demo", "Alice", "characters/Alice.png")
        pm.update_character_reference_image("demo", "Alice", "characters/refs/Alice.png")
        assert pm.get_project_character("demo", "Alice")["reference_image"].endswith("Alice.png")

        pm.update_character_reference_audio("demo", "Alice", "characters/refs_audio/Alice.wav")
        alice = pm.get_project_character("demo", "Alice")
        assert alice["reference_audio"].endswith("Alice.wav")
        first_stamp = alice["voice_updated_at"]
        assert isinstance(first_stamp, str)
        assert first_stamp

        # Clearing the reference audio must also refresh voice_updated_at (the basis of the existing transition banner)
        pm.update_character_reference_audio("demo", "Alice", "")
        cleared = pm.get_project_character("demo", "Alice")
        assert cleared["reference_audio"] == ""
        second_stamp = cleared["voice_updated_at"]
        assert isinstance(second_stamp, str)
        assert second_stamp
        assert second_stamp != first_stamp

        # scene lifecycle
        pm.add_scenes_batch("demo", {"客厅": {"description": "宽敞的客厅"}})
        pm.update_scene_sheet("demo", "客厅", "scenes/客厅.png")
        assert pm.get_scene("demo", "客厅")["scene_sheet"].endswith("客厅.png")

        # prop lifecycle
        pm.add_props_batch("demo", {"玉佩": {"description": "古玉"}})
        pm.update_prop_sheet("demo", "玉佩", "props/玉佩.png")
        assert pm.get_prop("demo", "玉佩")["prop_sheet"].endswith("玉佩.png")

        # direct add_* return bool
        assert pm.add_character("demo", "Bob", "side", "") is True
        assert pm.add_character("demo", "Bob", "side", "") is False
        assert pm.add_project_scene("demo", "卧室", "宁静的卧室") is True
        assert pm.add_project_scene("demo", "卧室", "宁静的卧室") is False
        assert pm.add_prop("demo", "宝剑", "古代宝剑") is True
        assert pm.add_prop("demo", "宝剑", "古代宝剑") is False

        added_chars = pm.add_characters_batch("demo", {"Bob": {"description": "d"}, "C": {"description": "d"}})
        assert added_chars == 1
        added_scenes = pm.add_scenes_batch("demo", {"卧室": {"description": "d"}, "书房": {"description": "d"}})
        assert added_scenes == 1
        added_props = pm.add_props_batch("demo", {"玉佩": {"description": "d"}, "铜钱": {"description": "d"}})
        assert added_props == 1

        pm.add_episode("demo", 1, "第一集", "scripts/episode_1.json")
        pm.add_episode("demo", 1, "第一集-改", "scripts/episode_1.json")
        assert pm.load_project("demo")["episodes"][0]["title"].startswith("第一集")

        assert pm.get_source_path("demo", "a.txt").as_posix().endswith("/source/a.txt")
        assert pm.get_character_path("demo", "a.png").as_posix().endswith("/characters/a.png")
        assert pm.get_storyboard_path("demo", "a.png").as_posix().endswith("/storyboards/a.png")
        assert pm.get_video_path("demo", "a.mp4").as_posix().endswith("/videos/a.mp4")
        assert pm.get_output_path("demo", "a.mp4").as_posix().endswith("/output/a.mp4")
        assert pm.get_scene_path("demo", "a.png").as_posix().endswith("/scenes/a.png")
        assert pm.get_prop_path("demo", "a.png").as_posix().endswith("/props/a.png")

        with pytest.raises(KeyError):
            pm.get_project_character("demo", "none")
        with pytest.raises(KeyError):
            pm.update_project_character_sheet("demo", "none", "x")
        with pytest.raises(KeyError):
            pm.update_character_reference_image("demo", "none", "x")
        with pytest.raises(KeyError):
            pm.get_scene("demo", "none")
        with pytest.raises(KeyError):
            pm.update_scene_sheet("demo", "none", "x")
        with pytest.raises(KeyError):
            pm.get_prop("demo", "none")
        with pytest.raises(KeyError):
            pm.update_prop_sheet("demo", "none", "x")

    def test_add_project_character_keeps_the_derivative_table(self, tmp_path):
        """Character entries always carry a derivative table; an overwrite does not erase registered derivatives."""
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")

        pm.add_project_character("demo", "Alice", "hero", "soft")
        assert pm.get_project_character("demo", "Alice")["derivatives"] == {}

        table = {"战斗装": {"description": "黑色重甲", "character_sheet": ""}}
        pm.update_project("demo", lambda project: project["characters"]["Alice"].update({"derivatives": table}))

        pm.add_project_character("demo", "Alice", "hero rewritten", "soft")
        alice = pm.get_project_character("demo", "Alice")
        assert alice["description"] == "hero rewritten"
        assert alice["derivatives"] == table

    def test_replaced_and_cleared_reference_audio_go_to_the_project_trash(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        pm.add_project_character("demo", "Alice", "hero", "soft")
        wav_rel = "characters/refs_audio/Alice.wav"
        mp3_rel = "characters/refs_audio/Alice.mp3"
        pm.install_character_reference_audio("demo", "Alice", wav_rel, b"old-wav")
        pm.install_character_reference_audio("demo", "Alice", mp3_rel, b"new-mp3")
        pm.clear_character_reference_audio("demo", "Alice")

        project_dir = pm.get_project_path("demo")
        assert pm.load_project("demo")["characters"]["Alice"]["reference_audio"] == ""
        assert not (project_dir / wav_rel).exists()
        assert not (project_dir / mp3_rel).exists()
        records = project_trash.list_records(project_dir)
        assert sorted(record.files[0] for record in records) == [mp3_rel, wav_rel]
        assert {record.object["kind"] for record in records} == {"reference_audio"}

    def test_clearing_reference_audio_under_another_name_leaves_the_file(self, tmp_path):
        """Reference audio is owned by name: clearing or replacing only reclaims old files under the character's own name; an
        old value pointing elsewhere is just unreferenced.
        """
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        pm.add_project_character("demo", "Alice", "hero", "soft")
        pm.add_project_character("demo", "Bob", "friend", "calm")
        foreign_rel = "characters/refs_audio/Alice.wav"
        pm.install_character_reference_audio("demo", "Alice", foreign_rel, b"alice")

        def point_bob_at_alice(entry: dict) -> None:
            entry["reference_audio"] = foreign_rel

        pm.update_asset_entry("character", "demo", "Bob", point_bob_at_alice)
        pm.install_character_reference_audio("demo", "Bob", "characters/refs_audio/Bob.mp3", b"bob")
        pm.update_asset_entry("character", "demo", "Bob", point_bob_at_alice)
        pm.clear_character_reference_audio("demo", "Bob")

        project_dir = pm.get_project_path("demo")
        assert pm.load_project("demo")["characters"]["Bob"]["reference_audio"] == ""
        assert (project_dir / foreign_rel).read_bytes() == b"alice"
        assert project_trash.list_records(project_dir) == []

    @pytest.mark.asyncio
    async def test_reference_read_source_and_generate_overview(self, tmp_path, monkeypatch):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")

        pm.add_character("demo", "Alice", "hero")
        pm.add_props_batch("demo", {"玉佩": {"description": "古玉"}})

        project_dir = pm.get_project_path("demo")
        (project_dir / "characters" / "Alice.png").write_bytes(b"png")
        (project_dir / "props" / "玉佩.png").write_bytes(b"png")

        project = pm.load_project("demo")
        project["characters"]["Alice"]["character_sheet"] = "characters/Alice.png"
        project["props"]["玉佩"]["prop_sheet"] = "props/玉佩.png"
        pm.save_project("demo", project)

        refs = pm.collect_reference_images(
            "demo",
            {"characters_in_scene": ["Alice"], "props_in_scene": ["玉佩"]},
        )
        assert len(refs) == 2

        _write(project_dir / "source" / "1.txt", "a" * 10)
        _write(project_dir / "source" / "2.md", "b" * 10)
        _write(project_dir / "source" / "3.bin", "ignored")
        content = pm._read_source_files("demo", max_chars=15)
        assert "1.txt" in content

        async def _fake_create_backend(*args, **kwargs):
            return _FakeTextBackend(), SimpleNamespace(
                provider_id="gemini-aistudio", max_output_tokens=None, is_custom=False, reasoning_effort=None
            )

        monkeypatch.setattr("lib.backends.text_generator.resolve_and_assemble_text", _fake_create_backend)
        overview = await pm.generate_overview("demo")
        assert overview["genre"] == "悬疑"
        assert "generated_at" in overview
        assert overview["language"] == "zh"
        # Top-level source_language must be written by generate_overview, from the same source as overview.language
        assert pm.load_project("demo")["source_language"] == "zh"

        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            project_data = pm.sync_project_status("demo")
        assert captured
        assert project_data["title"] == "Demo"

        pm_empty = ProjectManager(tmp_path / "projects-empty")
        pm_empty.create_project("demo")
        pm_empty.create_project_metadata("demo", "Demo")
        with pytest.raises(EmptySourceError, match=r"The source directory is empty"):
            await pm_empty.generate_overview("demo")

    @pytest.mark.parametrize("lang", ["zh", "en", "vi"])
    @pytest.mark.asyncio
    async def test_generate_overview_source_language_synced(self, tmp_path, monkeypatch, lang):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        _write(pm.get_project_path("demo") / "source" / "1.txt", "source body")

        async def _fake_create_backend(*args, **kwargs):
            return _FakeTextBackend(language=lang), SimpleNamespace(
                provider_id="gemini-aistudio", max_output_tokens=None, is_custom=False, reasoning_effort=None
            )

        monkeypatch.setattr("lib.backends.text_generator.resolve_and_assemble_text", _fake_create_backend)
        overview = await pm.generate_overview("demo")
        assert overview["language"] == lang
        assert pm.load_project("demo")["source_language"] == lang

    @pytest.mark.asyncio
    async def test_generate_overview_invalid_language_raises(self, tmp_path, monkeypatch):
        """Schema violation -> ValidationError raised cleanly, source_language not written."""
        from pydantic import ValidationError

        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        _write(pm.get_project_path("demo") / "source" / "1.txt", "source body")

        async def _fake_create_backend(*args, **kwargs):
            return _FakeTextBackend(language="chinese"), SimpleNamespace(
                provider_id="gemini-aistudio", max_output_tokens=None, is_custom=False, reasoning_effort=None
            )

        monkeypatch.setattr("lib.backends.text_generator.resolve_and_assemble_text", _fake_create_backend)
        with pytest.raises(ValidationError):
            await pm.generate_overview("demo")
        assert "source_language" not in pm.load_project("demo")

    @pytest.mark.parametrize(
        ("content_mode", "kinds", "expected"),
        [
            ("drama", ("screenplay", "screenplay"), "screenplay"),
            ("drama", ("novel", "screenplay"), "novel"),
            ("drama", (None, None), "novel"),
            ("narration", ("screenplay", "screenplay"), "novel"),
        ],
    )
    @pytest.mark.asyncio
    async def test_generate_overview_routes_prompt_by_source_kinds(
        self, tmp_path, monkeypatch, content_mode, kinds, expected
    ):
        """For drama, when all sources are screenplays the overview takes the "extraction first" branch; mixed, default or
        non-drama use the novel rule.
        """
        from lib.prompts.prompt_builders_script import build_overview_prompt

        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo", content_mode=content_mode)
        files = [
            {"source_file": f"source/{index}.txt", **({} if kind is None else {"source_kind": kind})}
            for index, kind in enumerate(kinds, start=1)
        ]
        pm.update_project("demo", lambda project: project.__setitem__("whole_source_files", files))
        for index in range(1, len(kinds) + 1):
            _write(pm.get_project_path("demo") / "source" / f"{index}.txt", f"源文本内容{index}")

        backend = _FakeTextBackend()

        async def _fake_create_backend(*args, **kwargs):
            return backend, SimpleNamespace(
                provider_id="gemini-aistudio", max_output_tokens=None, is_custom=False, reasoning_effort=None
            )

        monkeypatch.setattr("lib.backends.text_generator.resolve_and_assemble_text", _fake_create_backend)
        await pm.generate_overview("demo")

        source_content = pm._read_source_files("demo")
        assert backend.last_request is not None
        assert backend.last_request.prompt == build_overview_prompt(source_content, source_kind=expected)

    @pytest.mark.parametrize("dirty_source_language", [123, ["zh"], {}, "", "   "])
    @pytest.mark.asyncio
    async def test_generate_overview_dirty_source_language_falls_back_to_default(
        self, tmp_path, monkeypatch, dirty_source_language
    ):
        """When project.json's source_language is non-string or blank dirty data, target_language falls back to the default
        instead of passing the dirty object straight into the prompt text.
        """
        from lib.prompts.prompt_builders_script import build_overview_prompt

        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        pm.update_project("demo", lambda project: project.__setitem__("source_language", dirty_source_language))
        _write(pm.get_project_path("demo") / "source" / "1.txt", "源文本内容")

        backend = _FakeTextBackend()

        async def _fake_create_backend(*args, **kwargs):
            return backend, SimpleNamespace(
                provider_id="gemini-aistudio", max_output_tokens=None, is_custom=False, reasoning_effort=None
            )

        monkeypatch.setattr("lib.backends.text_generator.resolve_and_assemble_text", _fake_create_backend)
        await pm.generate_overview("demo")

        source_content = pm._read_source_files("demo")
        assert backend.last_request is not None
        assert backend.last_request.prompt == build_overview_prompt(
            source_content, source_kind="novel", target_language="中文"
        )


class TestForProjectDir:
    """ProjectManager.for_project_dir() derives the data root from the project directory via the data root layout."""

    def test_for_project_dir_addresses_the_project_by_name(self, tmp_path):
        data_root = tmp_path / "projects"
        project_dir = ProjectManager(data_root).create_project("my-proj")

        pm = ProjectManager.for_project_dir(project_dir)
        assert pm.data_root == data_root
        assert pm.get_project_path("my-proj") == project_dir


class TestPathTraversalProtection:
    """Path traversal protection tests"""

    def test_get_project_path_rejects_traversal(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        # The normalize_project_name regex catches it first
        with pytest.raises(ValueError, match=r"Project identifier may only contain English letters, digits and hyphens"):
            pm.get_project_path("../etc")
        with pytest.raises(ValueError, match=r"Project identifier may only contain English letters, digits and hyphens"):
            pm.get_project_path("demo/../../etc")

    def test_normalize_project_name_rejects_special_chars(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        with pytest.raises(ValueError, match=r"Project identifier may only contain English letters, digits and hyphens"):
            pm.normalize_project_name("../hack")
        with pytest.raises(ValueError, match=r"Project identifier may only contain English letters, digits and hyphens"):
            pm.normalize_project_name("foo/bar")
        with pytest.raises(ValueError, match=r"Project identifier must not be empty"):
            pm.normalize_project_name("")

    def test_load_script_rejects_traversal_filename(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        with pytest.raises(ValueError, match="Invalid file name"):
            pm.load_script("demo", "../../etc/passwd")

    def test_save_script_rejects_traversal_filename(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        script = {"novel": {"chapter": "ch1"}, "scenes": [], "metadata": {}}
        with pytest.raises(ValueError, match="Invalid file name"):
            pm.save_script("demo", script, filename="../../evil.json")

    def test_safe_subpath_allows_normal_filenames(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        project_dir = pm.get_project_path("demo")
        scripts_dir = project_dir / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        # Normal file names should not be blocked
        real = pm._safe_subpath(scripts_dir, "episode_1.json")
        assert real.endswith("episode_1.json")


class TestResolveEpisodeFromScript:
    def test_prefers_script_top_level_episode(self):
        ep = ProjectManager.resolve_episode_from_script({"episode": 7, "scenes": []}, "whatever.json")
        assert ep == 7

    def test_falls_back_to_filename_regex(self):
        ep = ProjectManager.resolve_episode_from_script({"scenes": []}, "episode_3.json")
        assert ep == 3

    def test_filename_regex_case_insensitive_and_spaced(self):
        assert ProjectManager.resolve_episode_from_script({}, "Episode 12.json") == 12

    def test_filename_regex_supports_hyphen(self):
        assert ProjectManager.resolve_episode_from_script({}, "episode-5.json") == 5

    def test_ignores_non_int_episode_field(self):
        """A non-integer episode field (e.g. '1') should fall back to the file name."""
        ep = ProjectManager.resolve_episode_from_script({"episode": "1"}, "episode_9.json")
        assert ep == 9

    def test_ignores_bool_episode_field(self):
        """bool is an int subclass: episode: true is treated as a missing field and falls back to the file name, not silently
        counted as episode 1.
        """
        assert ProjectManager.resolve_episode_from_script({"episode": True}, "episode_9.json") == 9

    def test_raises_when_unresolvable(self):
        with pytest.raises(ValueError, match="Cannot determine the episode number"):
            ProjectManager.resolve_episode_from_script({}, "random_name.json")


class TestScenePropLifecycle:
    """scene / prop lifecycle tests (Task 9)"""

    def test_add_scene_creates_entry(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")

        assert pm.add_project_scene("demo", "客厅", "宽敞的客厅") is True
        assert pm.add_project_scene("demo", "客厅", "宽敞的客厅") is False

        project = pm.load_project("demo")
        assert "客厅" in project["scenes"]
        assert project["scenes"]["客厅"]["description"] == "宽敞的客厅"
        assert project["scenes"]["客厅"]["scene_sheet"] == ""

    def test_add_prop_creates_entry(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")

        assert pm.add_prop("demo", "玉佩", "一块古玉") is True
        assert pm.add_prop("demo", "玉佩", "一块古玉") is False

        project = pm.load_project("demo")
        assert "玉佩" in project["props"]
        assert project["props"]["玉佩"]["description"] == "一块古玉"
        assert project["props"]["玉佩"]["prop_sheet"] == ""

    def test_add_scenes_batch_skips_existing(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        pm.add_project_scene("demo", "客厅", "已有的客厅")

        added = pm.add_scenes_batch("demo", {"客厅": {"description": "新描述"}, "书房": {"description": "书房"}})
        assert added == 1

        project = pm.load_project("demo")
        # Existing ones are not overwritten
        assert project["scenes"]["客厅"]["description"] == "已有的客厅"
        # New ones are added
        assert "书房" in project["scenes"]

    def test_add_props_batch_skips_existing(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("demo")
        pm.create_project_metadata("demo", "Demo")
        pm.add_prop("demo", "玉佩", "已有的玉佩")

        added = pm.add_props_batch("demo", {"玉佩": {"description": "新描述"}, "宝剑": {"description": "宝剑"}})
        assert added == 1

        project = pm.load_project("demo")
        assert project["props"]["玉佩"]["description"] == "已有的玉佩"
        assert "宝剑" in project["props"]


def test_read_source_files_raises_on_non_utf8(tmp_path):
    import random

    from lib.script.source_loader.errors import SourceDecodeError

    pm = ProjectManager(tmp_path)
    project_dir = pm.projects_dir / "demo"
    (project_dir / "source").mkdir(parents=True)
    bad = project_dir / "source" / "broken.txt"
    # Use a seeded PRNG to generate high-entropy random bytes, ensuring decode_txt's 5% garbage threshold is triggered
    bad.write_bytes(random.Random(42).randbytes(4000))

    with pytest.raises(SourceDecodeError) as exc_info:
        pm._read_source_files("demo")
    assert exc_info.value.filename == "broken.txt"
