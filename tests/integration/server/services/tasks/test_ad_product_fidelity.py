"""Tests for ad_product_fidelity."""

from server.services.tasks import generation_tasks
from tests.fakes import use_generation_context, use_project_manager, use_video_thumbnail_extractor
from tests.integration.server.services.tasks.generation_tasks_support import (
    FakeGenerator,
    ad_pm,
    async_return,
    fake_resolve_ctx,
    prepare_files,
    seed_current_storyboard,
    skip_artifact_registration,
)


def _ref_paths(refs: list) -> list:
    return [r["image"] if isinstance(r, dict) else r for r in refs]


class TestAdProductFidelityStoryboard:
    """Binary product fidelity injection - shot layer."""

    def _patch(self, monkeypatch, pm, generator):
        use_project_manager(monkeypatch, pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(generator))
        skip_artifact_registration(monkeypatch)

    async def test_product_shot_injects_sheet_then_originals_before_other_sheets(self, tmp_path, monkeypatch):
        """Product shot with a confirmed sheet: the injected set is "multi-angle sheet + original images as anchor",
        ordered with absolute priority over character/scene sheets.
        """
        project_path = prepare_files(tmp_path)
        (project_path / "products" / "保温杯.png").write_bytes(b"png")
        pm = ad_pm(project_path, with_sheet=True)
        generator = FakeGenerator()
        self._patch(monkeypatch, pm, generator)

        await generation_tasks.execute_storyboard_task(
            "demo", "E1S02", {"script_file": "episode_1.json", "prompt": "商品特写"}
        )

        refs = generator.image_calls[0]["reference_images"]
        paths = _ref_paths(refs)
        # Product references are fully injected and first: sheet first, original images as anchor, ahead of
        # character/scene sheets
        assert [path.name for path in paths[:2]] == ["0000-保温杯.png", "0001-保温杯_1.jpg"]
        assert generator.image_reference_bytes[0][:2] == [b"png", b"jpg"]
        # Existing assembly follows the product references as usual (character/scene sheets)
        assert [path.name for path in paths[2:]] == ["0002-Alice.png", "0003-祠堂.png"]
        # Product references are named by position in the declaration line with an exact-match constraint; the
        # reference images themselves carry no labels
        prompt = generator.image_calls[0]["prompt"]
        assert prompt.startswith(
            "Style: Anime\nVisual style: cinematic\n"
            "Reference_Images: 图1、图2为商品参考图，画面中的商品须与之完全一致；图3为角色参考图；图4为场景参考图。\n"
        )
        assert "\n\n商品特写\n\n" in prompt
        assert "保温杯" not in prompt

    async def test_product_shot_without_sheet_injects_originals_directly(self, tmp_path, monkeypatch):
        """Product shot without a sheet: original images injected directly, still first."""
        project_path = prepare_files(tmp_path)
        pm = ad_pm(project_path, with_sheet=False)
        generator = FakeGenerator()
        self._patch(monkeypatch, pm, generator)

        await generation_tasks.execute_storyboard_task(
            "demo", "E1S02", {"script_file": "episode_1.json", "prompt": "商品特写"}
        )

        refs = generator.image_calls[0]["reference_images"]
        paths = _ref_paths(refs)
        assert paths[0].name == "0000-保温杯_1.jpg"
        assert generator.image_reference_bytes[0][0] == b"jpg"
        assert "Reference_Images: 图1为商品参考图，画面中的商品须与之完全一致；" in generator.image_calls[0]["prompt"]

    async def test_declaration_only_numbers_products_with_injected_references(self, tmp_path, monkeypatch):
        """The declaration line numbers only products that actually injected reference images: products with neither
        a sheet nor an original image use text only and take no position.
        """
        project_path = prepare_files(tmp_path)
        pm = ad_pm(project_path, with_sheet=False)
        pm.project["products"]["杯刷"] = {
            "description": "配套杯刷",
            "product_sheet": "",
            "brand": "",
            "reference_images": [],
            "selling_points": [],
        }
        pm.script["shots"][1]["products_in_shot"] = ["保温杯", "杯刷"]
        generator = FakeGenerator()
        self._patch(monkeypatch, pm, generator)

        await generation_tasks.execute_storyboard_task(
            "demo", "E1S02", {"script_file": "episode_1.json", "prompt": "双商品同框"}
        )

        prompt = generator.image_calls[0]["prompt"]
        assert (
            "Reference_Images: 图1为商品参考图，画面中的商品须与之完全一致；图2为角色参考图；图3为场景参考图。\n"
            in prompt
        )
        assert len(generator.image_calls[0]["reference_images"]) == 3

    async def test_atmosphere_shot_zero_product_images(self, tmp_path, monkeypatch):
        """Atmosphere shot (products_in_shot empty): zero product images, scene/character sheets injected as usual,
        no fidelity instruction in the prompt.
        """
        project_path = prepare_files(tmp_path)
        (project_path / "products" / "保温杯.png").write_bytes(b"png")
        pm = ad_pm(project_path, with_sheet=True)
        generator = FakeGenerator()
        self._patch(monkeypatch, pm, generator)

        await generation_tasks.execute_storyboard_task(
            "demo", "E1S01", {"script_file": "episode_1.json", "prompt": "氛围开场"}
        )

        refs = generator.image_calls[0]["reference_images"]
        assert [reference["image"].name for reference in refs] == ["0000-Alice.png", "0001-祠堂.png"]
        assert generator.image_reference_bytes[0] == [b"png", b"png"]
        prompt = generator.image_calls[0]["prompt"]
        assert prompt.startswith(
            "Style: Anime\nVisual style: cinematic\nReference_Images: 图1为角色参考图；图2为场景参考图。\n"
        )
        assert "\n\n氛围开场\n\n" in prompt
        assert "商品参考图" not in prompt


def _patch_video_path(monkeypatch, pm, generator):
    use_project_manager(monkeypatch, pm)
    use_generation_context(monkeypatch, fake_resolve_ctx(generator))
    skip_artifact_registration(monkeypatch)
    use_video_thumbnail_extractor(monkeypatch, async_return(None))


class TestAdProductVideoRequest:
    """The video request for a product shot is pure image-to-video: the storyboard image is the first frame, with no
    reference images.
    """

    async def test_product_shot_video_request_carries_no_reference_images(self, tmp_path, monkeypatch):
        project_path = prepare_files(tmp_path)
        (project_path / "products" / "保温杯.png").write_bytes(b"png")
        (project_path / "storyboards" / "scene_E1S02.png").write_bytes(b"png")
        pm = ad_pm(project_path, with_sheet=True)
        seed_current_storyboard(pm, "E1S02")
        generator = FakeGenerator()
        _patch_video_path(monkeypatch, pm, generator)

        result = await generation_tasks.execute_video_task(
            "demo",
            "E1S02",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "举起保温杯", "camera_motion": "Static", "dialogue": []},
                "duration_seconds": 4,
            },
        )

        assert result["resource_type"] == "videos"
        call = generator.video_calls[0]
        assert "reference_images" not in call
        assert call["start_image"] == project_path / "storyboards" / "scene_E1S02.png"
        # Without references, no product fidelity instruction is attached (the instruction points to reference
        # images and would mislead the model)
        assert "高保真" not in call["prompt"]
