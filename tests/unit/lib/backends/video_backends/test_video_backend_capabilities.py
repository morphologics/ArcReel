from pathlib import Path

import pytest

from arcreel_market_core.video_backend_contract import (
    ReferenceAudioMode,
    VideoAudioMode,
    VideoCapabilities,
    VideoGenerationRequest,
)


class TestVideoCapabilities:
    def test_defaults(self):
        caps = VideoCapabilities()
        assert caps.text_to_video is True
        assert caps.first_frame is True
        assert caps.last_frame is False
        assert caps.max_reference_images == 0
        assert caps.reference_audio_mode is ReferenceAudioMode.NONE
        assert caps.max_reference_audio_count == 0
        assert caps.first_frame_ratio_adaptive_only is False

    def test_first_frame_ratio_adaptive_only_declared(self):
        caps = VideoCapabilities(first_frame_ratio_adaptive_only=True)
        assert caps.first_frame_ratio_adaptive_only is True

    def test_first_last(self):
        caps = VideoCapabilities(last_frame=True)
        assert caps.last_frame is True

    def test_custom_values(self):
        caps = VideoCapabilities(
            last_frame=True,
            max_reference_images=9,
            reference_audio_mode=ReferenceAudioMode.DIRECT,
            max_reference_audio_count=3,
        )
        assert caps.last_frame is True
        assert caps.max_reference_images == 9
        assert caps.reference_audio_mode is ReferenceAudioMode.DIRECT
        assert caps.max_reference_audio_count == 3


class TestVideoGenerationRequestNewFields:
    def test_end_image_default_none(self):
        req = VideoGenerationRequest(prompt="t", output_path=Path("/tmp/o.mp4"))
        assert req.end_image is None
        assert req.reference_images is None

    def test_end_image_set(self):
        req = VideoGenerationRequest(
            prompt="t",
            output_path=Path("/tmp/o.mp4"),
            start_image=Path("/tmp/f.png"),
            end_image=Path("/tmp/l.png"),
        )
        assert req.end_image == Path("/tmp/l.png")

    def test_reference_images(self):
        req = VideoGenerationRequest(
            prompt="t",
            output_path=Path("/tmp/o.mp4"),
            reference_images=[Path("/tmp/r1.png"), Path("/tmp/r2.png")],
        )
        assert len(req.reference_images) == 2

    def test_existing_fields_unchanged(self):
        """Ensure existing fields still work as before."""
        req = VideoGenerationRequest(
            prompt="test prompt",
            output_path=Path("/tmp/out.mp4"),
            aspect_ratio="16:9",
            duration_seconds=5,
            resolution="720p",
            start_image=Path("/tmp/start.png"),
            generate_audio=False,
            project_name="my_project",
            service_tier="flex",
            seed=42,
        )
        assert req.prompt == "test prompt"
        assert req.start_image == Path("/tmp/start.png")
        assert req.generate_audio is False
        assert req.seed == 42


class TestGrokVideoCapabilities:
    def test_no_start_frame_overlay_field(self):
        """Grok sends both image_url and reference_image_urls, but the fields have converged, so that combined capability is no longer declared separately."""
        from unittest.mock import patch

        from lib.backends.video_backends.grok import GrokVideoBackend

        with patch("lib.backends.video_backends.grok.create_grok_client"):
            caps = GrokVideoBackend(api_key="test-key").video_capabilities
        assert caps.max_reference_images is None
        assert not hasattr(caps, "reference_images_with_start_frame")


class TestVideoCapabilitiesForModel:
    """各 backend 的 client-free 静态 caps 方法给出通道声明，不构造实例 / 不需 api_key；生效能力再与条目两侧求值。

    resolver 解析参考图上限走这条纯函数路径，故不应触发 SDK client 构造或 api_key 校验。"""

    def test_ark_seedance_2_returns_nine(self):
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model
        from lib.backends.video_backends.ark import Seedance2VideoBackend

        assert (
            Seedance2VideoBackend.video_capabilities_for_model("doubao-seedance-2-0-260128").max_reference_images
            is None
        )
        assert builtin_video_capabilities_for_model("ark", "doubao-seedance-2-0-260128").max_reference_images == 9

    def test_vidu_returns_seven(self):
        from lib.backends.video_backends.vidu import ViduVideoBackend

        assert ViduVideoBackend.video_capabilities_for_model("viduq3-turbo").max_reference_images == 7

    def test_minimax_h3_declares_multimodal_limits(self):
        from arcreel_market_core.video_backend_contract import ReferenceAudioMode
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model

        caps = builtin_video_capabilities_for_model("minimax", "MiniMax-H3")
        assert caps.max_reference_images == 9
        assert caps.last_frame is True
        assert caps.reference_audio_mode is ReferenceAudioMode.DIRECT
        assert caps.max_reference_audio_count == 3
        assert caps.max_prompt_chars == 7000
        assert caps.first_frame_ratio_adaptive_only is True

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("MiniMax-Hailuo-2.3", True),
            # Fast is image-to-video only: that narrowing is carried by the required first-frame input in the minimax-hailuo-v1-fast definition.
            ("MiniMax-Hailuo-2.3-Fast", False),
            ("MiniMax-H3", True),
        ],
    )
    def test_minimax_declares_text_to_video(self, model: str, expected: bool):
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model

        assert builtin_video_capabilities_for_model("minimax", model).text_to_video is expected

    @pytest.mark.parametrize(
        ("model", "expected"),
        [("kling-v3", True), ("kling-video-o1", False)],
    )
    def test_kling_declares_text_to_video(self, model: str, expected: bool):
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model

        assert builtin_video_capabilities_for_model("kling", model).text_to_video is expected

    @pytest.mark.parametrize(
        ("model", "expected"),
        [("viduq3-pro", True), ("viduq3", False), ("vidu2.0", False)],
    )
    def test_vidu_declares_text_to_video(self, model: str, expected: bool):
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model

        assert builtin_video_capabilities_for_model("vidu", model).text_to_video is expected

    def test_v2_returns_four(self):
        from lib.custom_provider.endpoints import ENDPOINT_REGISTRY

        caps = ENDPOINT_REGISTRY["v2-video-generations"].video_caps_for_model
        assert caps is not None
        assert caps("whatever", None).max_reference_images == 4

    def test_instance_property_delegates_to_static(self):
        """The instance video_capabilities delegates to the static method, keeping the backend as the single source of truth.

        create_ark_client is patched out: this test only verifies the property -> static method delegation and should not really
        construct an Ark SDK client in __init__ (the caps path does not depend on the client).
        """
        from unittest.mock import patch

        from lib.backends.video_backends.ark import Seedance25VideoBackend

        with patch("lib.backends.video_backends.ark.create_ark_client"):
            backend = Seedance25VideoBackend(api_key="k", model="doubao-seedance-2-0")
        assert backend.video_capabilities == Seedance25VideoBackend.video_capabilities_for_model("doubao-seedance-2-0")


class TestVideoAudioTrack:
    """音轨形态：逐路径声明、按路径取值，以及配置侧的派生查询与 backend 声明同值。"""

    def test_default_is_controllable_and_shared_by_both_routes(self):
        """Undeclared means "no signal, no tightening": both paths are treated as switch-controllable."""
        caps = VideoCapabilities()
        assert caps.audio_track is VideoAudioMode.CONTROLLABLE
        assert caps.reference_route_audio_track is None
        assert caps.audio_track_for_route("i2v") is VideoAudioMode.CONTROLLABLE
        assert caps.audio_track_for_route("r2v") is VideoAudioMode.CONTROLLABLE

    def test_reference_route_declaration_narrows_only_that_route(self):
        caps = VideoCapabilities(
            audio_track=VideoAudioMode.CONTROLLABLE,
            reference_route_audio_track=VideoAudioMode.ALWAYS_OFF,
        )
        assert caps.audio_track_for_route("i2v") is VideoAudioMode.CONTROLLABLE
        assert caps.audio_track_for_route("r2v") is VideoAudioMode.ALWAYS_OFF

    def test_video_route_vocabulary_matches_generation_type_buckets(self):
        """VideoRoute and lib.config.resolver.VideoGenerationType are the same bucket-name vocabulary.

        The layering contract does not allow the backend layer to import the config layer, so each side declares it once; if the values
        drift apart, ``audio_track_for_route`` would silently take the i2v value for r2v.
        """
        from typing import get_args

        from arcreel_market_core.video_backend_contract import VideoRoute
        from lib.config.resolver import VideoGenerationType

        assert get_args(VideoRoute) == get_args(VideoGenerationType)


class TestVideoCapabilitySingleSourceOfTruth:
    """Full catalog scan: the input modes, reference image limits and audio track shapes of built-in video models have only one hand-written declaration, in the backend.

    The catalog's model info `CatalogModel` does not describe these dimensions -- a second declaration would have nothing to compare
    against, drift between the two would go unnoticed, and it would point reviewers at the copy that takes no part in resolution.
    These cases guard the shape of the single source of truth.
    """

    def test_registry_declares_no_video_capability_bits(self):
        """Video model capabilities must not contain input-mode or audio-track tokens -- the source of truth is VideoCapabilities."""
        from lib.catalog import query as catalog
        from lib.config.registry import PROVIDER_REGISTRY

        banned = {"text_to_video", "image_to_video", "reference_to_video", "generate_audio"}
        offenders = [
            f"{provider_id}/{model_id}: {sorted(banned & set(info.capabilities))}"
            for provider_id in PROVIDER_REGISTRY
            for model_id, info in catalog.list_models(provider_id).items()
            if info.media_type == "video" and banned & set(info.capabilities)
        ]
        assert offenders == []

    def test_model_info_has_no_audio_cap_field(self):
        """Same as above: CatalogModel must not grow an audio-track field.

        A single per-model declaration cannot express "branching by execution sub-path within one model"; adding it would create the split
        "the UI allows turning audio off, execution silently drops it".
        """
        from dataclasses import fields

        from lib.catalog.query import CatalogModel

        names = {f.name for f in fields(CatalogModel)}
        assert not {n for n in names if "audio" in n}

    def test_every_registry_video_model_resolves_backend_capabilities(self):
        """Every built-in video model can get its capability declaration from the backend -- the single source of truth must cover all built-in providers."""
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model
        from lib.catalog import query as catalog
        from lib.config.registry import PROVIDER_REGISTRY

        unresolved: list[str] = []
        for provider_id in PROVIDER_REGISTRY:
            for model_id, info in catalog.list_models(provider_id).items():
                if info.media_type != "video":
                    continue
                try:
                    builtin_video_capabilities_for_model(provider_id, model_id)
                except ValueError as exc:
                    unresolved.append(f"{provider_id}/{model_id}: {exc}")
        assert unresolved == []
