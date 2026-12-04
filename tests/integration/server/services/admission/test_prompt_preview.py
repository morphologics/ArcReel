"""Tests for prompt_preview."""

from pathlib import Path

import pytest

from lib.backends.image_errors import ImageCapabilityError
from lib.infra.api_errors import BadRequestError
from server.services.admission import prompt_preview
from server.services.tasks import generation_tasks
from tests.fakes import (
    use_generation_context,
    use_image_admission_context,
    use_project_manager,
    use_video_thumbnail_extractor,
)
from tests.integration.server.services.tasks.generation_tasks_support import (
    FakeGenerator,
    _FakePM,
    ad_pm,
    async_return,
    fake_resolve_ctx,
    pm_with_eight_references,
    prepare_files,
    register_asset_sheet_claims,
    seed_current_storyboard,
    skip_artifact_registration,
)

ITEM_ID = "E1S02"

STRUCTURED_IMAGE_PROMPT = {
    "scene": "在雨夜街道",
    "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
}
STRUCTURED_VIDEO_PROMPT = {
    "action": "撑伞走过",
    "camera_motion": "Static",
    "ambiance_audio": "雨声",
}


def _drama_pm(project_path: Path) -> _FakePM:
    """drama project: entries carry ordered utterances; character assets have a non-empty voice_style."""
    pm = _FakePM(project_path)
    pm.project["content_mode"] = "drama"
    pm.project["characters"]["Alice"]["voice_style"] = "低沉沙哑"
    pm.script = {
        "episode": 1,
        "content_mode": "drama",
        "scenes": [
            {
                "scene_id": ITEM_ID,
                "duration_seconds": 4,
                "segment_break": False,
                "characters_in_scene": ["Alice"],
                "scenes": ["祠堂"],
                "props": [],
                "image_prompt": STRUCTURED_IMAGE_PROMPT,
                "video_prompt": STRUCTURED_VIDEO_PROMPT,
                "utterances": [
                    {"kind": "voiceover", "speaker": None, "text": "那是命运的开端。"},
                    {"kind": "dialogue", "speaker": "Alice", "text": "你来了。"},
                ],
            }
        ],
    }
    register_asset_sheet_claims(pm)
    return pm


def _pm_for(content_mode: str, project_path: Path) -> _FakePM:
    if content_mode == "drama":
        return _drama_pm(project_path)
    if content_mode == "ad":
        (project_path / "products" / "保温杯.png").write_bytes(b"png")
        pm = ad_pm(project_path, with_sheet=True)
        shot = pm.script["shots"][1]
        shot["image_prompt"] = STRUCTURED_IMAGE_PROMPT
        shot["video_prompt"] = STRUCTURED_VIDEO_PROMPT
        return pm
    pm = _FakePM(project_path)
    register_asset_sheet_claims(pm)
    segment = pm.script["segments"][1]
    segment["image_prompt"] = STRUCTURED_IMAGE_PROMPT
    segment["video_prompt"] = {**STRUCTURED_VIDEO_PROMPT, "dialogue": [{"speaker": "Alice", "line": "hello"}]}
    segment["novel_text"] = "旁白正文"
    return pm


def _item_of(pm: _FakePM) -> dict:
    items, id_field, _kind = generation_tasks.resolve_items(pm.script)
    return next(item for item in items if str(item.get(id_field)) == ITEM_ID)


def _patch_execution(monkeypatch, pm: _FakePM, generator: FakeGenerator, *, register_artifacts: bool = False) -> None:
    use_project_manager(monkeypatch, pm)
    use_generation_context(monkeypatch, fake_resolve_ctx(generator))
    use_video_thumbnail_extractor(monkeypatch, async_return(None))
    if not register_artifacts:
        skip_artifact_registration(monkeypatch)
    monkeypatch.setattr(prompt_preview, "get_project_manager", lambda: pm)


CONTENT_MODES = ["narration", "drama", "ad"]


class TestPreviewMatchesExecution:
    """Preview text matches the prompt actually sent at execution, character for character."""

    @pytest.mark.parametrize("content_mode", CONTENT_MODES)
    async def test_storyboard_image_prompt_is_verbatim(self, tmp_path, monkeypatch, content_mode):
        project_path = prepare_files(tmp_path)
        pm = _pm_for(content_mode, project_path)
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        await generation_tasks.execute_storyboard_task(
            "demo", ITEM_ID, {"script_file": "episode_1.json", "prompt": STRUCTURED_IMAGE_PROMPT}
        )

        assert preview.storyboard_image.text == generator.image_calls[0]["prompt"]

    @pytest.mark.parametrize("content_mode", CONTENT_MODES)
    async def test_video_prompt_is_verbatim(self, tmp_path, monkeypatch, content_mode):
        project_path = prepare_files(tmp_path)
        pm = _pm_for(content_mode, project_path)
        (project_path / "storyboards" / f"scene_{ITEM_ID}.png").write_bytes(b"png")
        seed_current_storyboard(pm, ITEM_ID)
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        await generation_tasks.execute_video_task("demo", ITEM_ID, {"script_file": "episode_1.json"})

        assert preview.video.text == generator.video_calls[0]["prompt"]

    async def test_drama_text_form_video_prompt_keeps_utterance_speech(self, tmp_path, monkeypatch):
        """The text form does not carry dialogue lines: the utterance sequence is still decided by utterances, and the
        rendering layer injects them as usual.
        """
        project_path = prepare_files(tmp_path)
        pm = _drama_pm(project_path)
        _item_of(pm)["video_prompt"] = "镜头缓缓推近，雨水顺着伞沿滑落"
        (project_path / "storyboards" / f"scene_{ITEM_ID}.png").write_bytes(b"png")
        seed_current_storyboard(pm, ITEM_ID)
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        await generation_tasks.execute_video_task("demo", ITEM_ID, {"script_file": "episode_1.json"})

        text = preview.video.text
        assert text is not None
        assert preview.video.is_text_form
        assert text.startswith("镜头缓缓推近，雨水顺着伞沿滑落")
        assert text.count("Line: 你来了。") == 1
        assert text.count("Voice_Style: 低沉沙哑") == 1
        assert "那是命运的开端。" not in text
        assert text == generator.video_calls[0]["prompt"]

    @pytest.mark.parametrize("content_mode", CONTENT_MODES)
    async def test_text_form_image_prompt_is_the_prompt_body(self, tmp_path, monkeypatch, content_mode):
        """The text-form storyboard image prompt is the prompt body; the rendering layer injects only the project style
        and negative constraints.
        """
        body = "一条被雨水打湿的老街，霓虹反射在积水上"
        project_path = prepare_files(tmp_path)
        pm = _pm_for(content_mode, project_path)
        _item_of(pm)["image_prompt"] = body
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        await generation_tasks.execute_storyboard_task(
            "demo", ITEM_ID, {"script_file": "episode_1.json", "prompt": body}
        )

        text = preview.storyboard_image.text
        assert text is not None
        assert preview.storyboard_image.is_text_form
        assert text.startswith("Style: Anime\nVisual style: cinematic\nReference_Images: 图1")
        assert f"\n\n{body}\n\nAvoid: 水印、多余文字、Logo" in text
        assert text == generator.image_calls[0]["prompt"]

    async def test_reference_numbering_covers_the_previous_storyboard_and_mentions(self, tmp_path, monkeypatch):
        """Preview and execution read the same reference image assembly: the previous storyboard image takes the last
        slot, and @[registered name] in the body is replaced with the matching imageN.
        """
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        seed_current_storyboard(pm, "E1S01")
        _item_of(pm)["image_prompt"] = {
            **STRUCTURED_IMAGE_PROMPT,
            "scene": "@[Alice]站在@[祠堂]门口，手里握着@[玉佩]，身后是@[无名路人]",
        }
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        await generation_tasks.execute_storyboard_task(
            "demo", ITEM_ID, {"script_file": "episode_1.json", "prompt": _item_of(pm)["image_prompt"]}
        )

        assert preview.storyboard_image.previous_storyboard == "E1S01"
        assert preview.storyboard_image.reference_count == 4
        text = preview.storyboard_image.text
        assert text is not None
        assert (
            "Reference_Images: 图1为角色参考图；图2为场景参考图；图3为道具参考图；图4为上一分镜图，只参考构图与色调。\n"
            "Scene: 图1站在图2门口，手里握着图3，身后是无名路人\n"
        ) in text
        assert text == generator.image_calls[0]["prompt"]

    @pytest.mark.parametrize("content_mode", CONTENT_MODES)
    async def test_text_form_video_prompt_is_the_prompt_body(self, tmp_path, monkeypatch, content_mode):
        """Same on the video side: the text-form body leads and equals the text actually sent at execution verbatim."""
        body = "镜头缓缓推近，雨水顺着伞沿滑落"
        project_path = prepare_files(tmp_path)
        pm = _pm_for(content_mode, project_path)
        _item_of(pm)["video_prompt"] = body
        (project_path / "storyboards" / f"scene_{ITEM_ID}.png").write_bytes(b"png")
        seed_current_storyboard(pm, ITEM_ID)
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        await generation_tasks.execute_video_task("demo", ITEM_ID, {"script_file": "episode_1.json"})

        text = preview.video.text
        assert text is not None
        assert preview.video.is_text_form
        assert text.startswith(body)
        assert text == generator.video_calls[0]["prompt"]

    async def test_rendering_a_preview_text_again_does_not_duplicate_injections(self, tmp_path, monkeypatch):
        """Structured -> text starts from the current render: rendering again does not stack a second copy of style and
        negative constraints.
        """
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        structured = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        seed = structured.storyboard_image.text
        assert seed is not None
        _item_of(pm)["image_prompt"] = seed
        as_text = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert as_text.storyboard_image.text == seed

    @pytest.mark.parametrize("content_mode", CONTENT_MODES)
    async def test_rendering_a_preview_video_text_again_does_not_duplicate_injections(
        self, tmp_path, monkeypatch, content_mode
    ):
        """Same on the video side: when drama's Voice_Profiles / Dialogue declaration sections are already in the body,
        a second copy is not appended.
        """
        project_path = prepare_files(tmp_path)
        pm = _pm_for(content_mode, project_path)
        _patch_execution(monkeypatch, pm, FakeGenerator())

        structured = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        seed = structured.video.text
        assert seed is not None
        _item_of(pm)["video_prompt"] = seed
        as_text = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert as_text.video.text == seed


class TestPreviewMatchesReferenceLimit:
    """预览与执行按同一上限准入。"""

    async def test_preview_and_worker_report_the_same_over_limit_problem(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = pm_with_eight_references(project_path)
        generator = FakeGenerator(project_path)
        _patch_execution(monkeypatch, pm, generator, register_artifacts=True)
        limited_lane = fake_resolve_ctx(generator, image_max_reference_images=7)
        use_generation_context(monkeypatch, limited_lane)
        use_image_admission_context(monkeypatch, limited_lane)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        with pytest.raises(ImageCapabilityError) as exc:
            await generation_tasks.execute_storyboard_task(
                "demo", ITEM_ID, {"script_file": "episode_1.json", "prompt": "queued prompt"}
            )
        assert preview.storyboard_image.unavailable == exc.value.code
        assert preview.storyboard_image.unavailable_params == exc.value.params
        assert preview.storyboard_image.reference_count == 8
        assert not generator.image_calls

    async def test_preview_within_the_limit_carries_no_warning(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = pm_with_eight_references(project_path)
        generator = FakeGenerator(project_path)
        _patch_execution(monkeypatch, pm, generator, register_artifacts=True)
        use_image_admission_context(monkeypatch, fake_resolve_ctx(generator, image_max_reference_images=8))

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.storyboard_image.text is not None
        assert "图8为道具参考图。" in preview.storyboard_image.text
        assert preview.storyboard_image.warnings == ()

    async def test_preview_without_a_resolvable_lane(self, tmp_path, monkeypatch):
        """凭证缺失等解析失败只让预览退回不裁剪，仍渲染出提示词。"""
        project_path = prepare_files(tmp_path)
        pm = pm_with_eight_references(project_path)
        monkeypatch.setattr(prompt_preview, "get_project_manager", lambda: pm)

        async def _unresolvable(*_args, **_kwargs):
            raise RuntimeError("no image provider configured")

        use_image_admission_context(monkeypatch, _unresolvable)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.storyboard_image.text is not None
        assert "图8为道具参考图。" in preview.storyboard_image.text
        assert preview.storyboard_image.warnings == ()


class TestPreviewIsReadOnly:
    async def test_preview_calls_no_provider_and_writes_no_manifest(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("ad", project_path)
        (project_path / "storyboards" / f"scene_{ITEM_ID}.png").write_bytes(b"png")
        seed_current_storyboard(pm, ITEM_ID)
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)
        manifest = project_path / ".arcreel_artifacts.json"
        manifest_before = manifest.read_bytes()

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.storyboard_image.text
        assert preview.video.text
        assert generator.image_calls == []
        assert generator.video_calls == []
        assert manifest.read_bytes() == manifest_before


class TestPreviewUnavailableSides:
    async def test_pending_image_prompt_reports_reference_gaps_together(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _item_of(pm)["image_prompt"] = None
        _item_of(pm)["characters_in_segment"] = ["Alice", "未登记角色"]
        _patch_execution(monkeypatch, pm, FakeGenerator())

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.storyboard_image.unavailable == "script_prompt_pending"
        gaps = preview.storyboard_image.unavailable_params["gaps"]
        assert isinstance(gaps, list)
        assert [gap["code"] for gap in gaps] == [
            "script_prompt_pending",
            "reference_asset_unregistered",
        ]

    async def test_pending_prompt_reports_that_side_only(self, tmp_path, monkeypatch):
        """Both ``None`` written by the mechanical conversion and legacy entries without the field at all are pending
        generation: the other side renders as usual.
        """
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _item_of(pm)["video_prompt"] = None
        _patch_execution(monkeypatch, pm, FakeGenerator())

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.video.text is None
        assert preview.video.unavailable == prompt_preview.UNAVAILABLE_PENDING
        assert preview.storyboard_image.text

        _item_of(pm).pop("video_prompt")
        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        assert preview.video.unavailable == prompt_preview.UNAVAILABLE_PENDING

    async def test_blank_prompt_reports_missing(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _item_of(pm)["video_prompt"] = "   "
        _patch_execution(monkeypatch, pm, FakeGenerator())

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.video.unavailable == prompt_preview.UNAVAILABLE_MISSING

    async def test_malformed_prompt_reports_invalid(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _item_of(pm)["image_prompt"] = {"composition": {}}
        _patch_execution(monkeypatch, pm, FakeGenerator())

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)

        assert preview.storyboard_image.text is None
        assert preview.storyboard_image.unavailable == prompt_preview.UNAVAILABLE_INVALID

    async def test_refused_generation_input_reports_its_gaps_and_matches_execution(self, tmp_path, monkeypatch):
        """When generation would be refused, the preview shows unavailable and the gap codes, the same refusal as at
        execution; the video side renders as usual.
        """
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        (project_path / "props" / "玉佩.png").unlink()
        _item_of(pm)["characters_in_segment"] = ["Alice", "Bob"]
        generator = FakeGenerator()
        _patch_execution(monkeypatch, pm, generator)

        preview = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        with pytest.raises(BadRequestError) as refused:
            await generation_tasks.execute_storyboard_task(
                "demo", ITEM_ID, {"script_file": "episode_1.json", "prompt": STRUCTURED_IMAGE_PROMPT}
            )

        assert preview.storyboard_image.text is None
        assert preview.storyboard_image.unavailable == "reference_asset_unregistered"
        assert preview.storyboard_image.unavailable_params == refused.value.params
        assert preview.storyboard_image.unavailable_params["gaps"] == [
            {"code": "reference_asset_unregistered", "asset_type": "character", "name": "Bob"},
            {"code": "reference_asset_missing", "asset_type": "prop", "name": "玉佩"},
        ]
        assert preview.video.text
        assert generator.image_calls == []

    async def test_unknown_item_id_is_reported(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _patch_execution(monkeypatch, pm, FakeGenerator())

        with pytest.raises(prompt_preview.ScriptItemNotFound):
            await prompt_preview.preview_item_prompts("demo", "episode_1.json", "E9S99")


class TestPromptPreviewTool:
    """The MCP tool layer is a thin wrapper over the service layer: the same preview, one entry point for both hosts."""

    def _services(self, pm: _FakePM):
        from typing import Any, cast

        from server.tool_runtime import Services

        return Services(projects=cast(Any, pm), workflow_planner=cast(Any, None), capabilities=cast(Any, None))

    def _scope(self, project_path: Path):
        from server.tool_runtime import ProjectScope

        return ProjectScope(project_name="demo", data_root=project_path.parent)

    async def _call(self, pm: _FakePM, project_path: Path, **kwargs):
        from server.tool_runtime import CallerContext, PromptPreviewRequest, ToolRequest, get_prompt_preview

        if "item_id" in kwargs:
            kwargs["target_id"] = kwargs.pop("item_id")
        request = PromptPreviewRequest(
            **{"target_type": "script_item", "script": "episode_1.json", "target_id": ITEM_ID, **kwargs}
        )
        return await get_prompt_preview(
            ToolRequest(request),
            self._scope(project_path),
            CallerContext(user_id="default", source="mcp"),
            self._services(pm),
        )

    async def test_returns_the_same_preview_as_the_service(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("drama", project_path)
        _patch_execution(monkeypatch, pm, FakeGenerator())

        outcome = await self._call(pm, project_path)

        assert outcome.problem is None
        expected = await prompt_preview.preview_item_prompts("demo", "episode_1.json", ITEM_ID)
        assert outcome.value is not None
        assert outcome.value.target_type == "script_item"
        assert outcome.value.target_id == expected.item_id
        assert outcome.value.content_mode == expected.content_mode
        assert outcome.value.prompts["storyboard_image"] == expected.storyboard_image
        assert outcome.value.prompts["video"] == expected.video

    async def test_agent_preview_reports_the_same_over_limit_reference_as_the_worker(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = pm_with_eight_references(project_path)
        generator = FakeGenerator(project_path)
        _patch_execution(monkeypatch, pm, generator, register_artifacts=True)
        lane = fake_resolve_ctx(generator, image_max_reference_images=7)
        use_generation_context(monkeypatch, lane)
        use_image_admission_context(monkeypatch, lane)

        preview = await self._call(pm, project_path)
        with pytest.raises(ImageCapabilityError) as failure:
            await generation_tasks.execute_storyboard_task(
                "demo", ITEM_ID, {"script_file": "episode_1.json", "prompt": "queued prompt"}
            )

        assert preview.value is not None
        sb_prompt = preview.value.prompts["storyboard_image"]
        assert sb_prompt.unavailable == failure.value.code == "image_reference_images_exceeded"
        assert sb_prompt.unavailable_params == failure.value.params
        assert not generator.image_calls

    async def test_unknown_item_is_a_typed_problem(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _patch_execution(monkeypatch, pm, FakeGenerator())

        outcome = await self._call(pm, project_path, item_id="E9S99")

        assert outcome.value is None
        assert outcome.problem is not None
        assert outcome.problem.code == "item_not_found"

    async def test_script_must_be_a_bare_filename(self, tmp_path, monkeypatch):
        from pydantic import ValidationError

        project_path = prepare_files(tmp_path)
        pm = _pm_for("narration", project_path)
        _patch_execution(monkeypatch, pm, FakeGenerator())

        with pytest.raises(ValidationError, match="bare file name"):
            await self._call(pm, project_path, script="../other/episode_1.json")

    def test_registered_in_the_tool_catalogue(self):
        """The embedded host's tool catalogue; equivalence for the remote host is covered by test_remote_mcp's tool-set
        equality assertion.
        """
        from server.agent_toolset.toolset import ARCREEL_MCP_TOOL_IDS

        assert "get_prompt_preview" in ARCREEL_MCP_TOOL_IDS

    async def test_reference_unit_matches_shared_renderer(self, tmp_path, set_video_request_facts):
        import asyncio

        from lib.script.reference_video.request_projection import project_reference_unit_request
        from server.services.admission.reference_prompt_preview import render_reference_prompt_preview
        from tests.factories import make_display_names, make_video_request_facts

        project_path = prepare_files(tmp_path)
        pm = _drama_pm(project_path)
        pm.project["generation_mode"] = "reference_video"
        unit = {"unit_id": "E1U01", "text": "A tree sways in the breeze.", "duration_seconds": 8}
        pm.script = {"episode": 1, "content_mode": "drama", "video_units": [unit]}
        set_video_request_facts(make_video_request_facts(route="reference_video"))
        outcome = await self._call(pm, project_path, item_id="E1U01")

        assert outcome.problem is None
        assert outcome.value is not None
        projection = await project_reference_unit_request(
            project=pm.project, script=pm.script, unit=unit, project_path=project_path
        )
        shared = await asyncio.to_thread(
            render_reference_prompt_preview,
            project=pm.project,
            unit=unit,
            project_path=project_path,
            projection=projection,
            translate=lambda key, **params: key,
            names=make_display_names(),
        )
        assert outcome.value.prompts["video"].text == shared["text"]
        assert "A tree sways in the breeze." in (outcome.value.prompts["video"].text or "")
        assert outcome.value.prompts["storyboard_image"].unavailable == "storyboard_script_required"

    async def test_reference_project_reads_units_despite_residual_storyboard_items(
        self, tmp_path, monkeypatch, set_video_request_facts
    ):
        """残留的分镜数组不改变路径：参考生视频项目按生成模式读 video_units，与执行期相同。"""
        from tests.factories import make_video_request_facts

        project_path = prepare_files(tmp_path)
        pm = _drama_pm(project_path)
        pm.project["generation_mode"] = "reference_video"
        unit = {"unit_id": "E1U01", "text": "A tree sways in the breeze.", "duration_seconds": 8}
        pm.script = {**pm.script, "video_units": [unit]}
        _patch_execution(monkeypatch, pm, FakeGenerator())
        set_video_request_facts(make_video_request_facts(route="reference_video"))

        outcome = await self._call(pm, project_path, item_id="E1U01")

        assert outcome.problem is None
        assert outcome.value is not None
        assert "A tree sways in the breeze." in (outcome.value.prompts["video"].text or "")

    async def test_stray_unit_in_storyboard_project_stays_not_found(self, tmp_path, monkeypatch):
        """分镜图生视频项目不会按 video_units 生成，失配剧本的单元不能预览出一份不会发出的文本。"""
        project_path = prepare_files(tmp_path)
        pm = _drama_pm(project_path)
        unit = {"unit_id": "E1U01", "text": "A tree sways in the breeze.", "duration_seconds": 8}
        pm.script = {"episode": 1, "content_mode": "drama", "video_units": [unit]}
        _patch_execution(monkeypatch, pm, FakeGenerator())

        outcome = await self._call(pm, project_path, item_id="E1U01")

        assert outcome.value is None
        assert outcome.problem is not None
        assert outcome.problem.code == "item_not_found"
