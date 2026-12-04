"""Sync construction unit tests for the built-in ProviderSpec table + the _build_simple closure.

The assembly layer's output is "which media registry, which backend name and which constructor args to build
the backend with": recording factories replace the real backends of the four registries, and each
(provider, media) pair asserts the whole construction record, covering the simple-family base_url priority
and the branching and parameter decoupling of the gemini/kling special families.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

import pytest

from lib.backends.backend_assembly.loaded_config import LoadedConfig
from lib.backends.backend_assembly.specs import (
    PROVIDER_ENDPOINT_SPECS,
    PROVIDER_SPEC_REGISTRY,
    ProviderSpec,
    _validate_provider_specs,
    builtin_model_spec,
    get_provider_spec,
)
from lib.backends.provider_assets import InferenceCredentialRef
from lib.config.registry import PROVIDER_REGISTRY
from lib.custom_provider.declarative_backend import DeclarativeVideoBackend
from lib.custom_provider.endpoints import ENDPOINT_REGISTRY
from lib.video_runtime.builtin import build_builtin_backend


@contextmanager
def _captured_backend_construction() -> Generator[list[dict[str, Any]]]:
    """四个后端 registry 的构造记录器：工厂换成只记参数的哑后端，不建 SDK 客户端。"""
    from lib.backends.audio_backends import registry as audio_registry
    from lib.backends.image_backends import registry as image_registry
    from lib.backends.text_backends import registry as text_registry
    from lib.backends.video_backends import registry as video_registry

    records: list[dict[str, Any]] = []
    factories: dict[str, dict[str, Any]] = {
        "text": text_registry._BACKEND_FACTORIES,
        "image": image_registry._BACKEND_FACTORIES,
        "video": video_registry._BACKEND_FACTORIES,
        "audio": audio_registry._BACKEND_FACTORIES,
    }

    def _recorder(media: str, name: str) -> Callable[..., Any]:
        def _build(**kwargs: Any) -> Any:
            records.append({"media": media, "backend": name, "kwargs": kwargs})
            return object()

        return _build

    saved = {media: dict(table) for media, table in factories.items()}
    for media, table in factories.items():
        for name in list(table):
            table[name] = _recorder(media, name)
    try:
        yield records
    finally:
        for media, table in factories.items():
            table.clear()
            table.update(saved[media])


def _loaded(*, credentials: dict, provider_id: str) -> LoadedConfig:
    return LoadedConfig(
        credentials=credentials,
        provider_meta=PROVIDER_REGISTRY.get(provider_id),
        rate_limiter=None,
    )


def _built(spec: ProviderSpec, config: LoadedConfig, model: str | None) -> dict[str, Any]:
    """Run assembly once and return the single construction record (media / backend name / constructor args)."""
    with _captured_backend_construction() as records:
        build_builtin_backend(spec, config, model)
    assert len(records) == 1
    return records[0]


@pytest.mark.parametrize(
    ("provider_id", "model", "endpoint"),
    [
        ("minimax", "MiniMax-Hailuo-2.3", "minimax-hailuo-v1"),
        ("minimax", "MiniMax-Hailuo-2.3-Fast", "minimax-hailuo-v1-fast"),
        ("minimax", "S2V-01", "minimax-s2v-01"),
        ("minimax", "proxy/minimax-h3", "minimax-h3"),
    ],
)
def test_migrated_builtin_video_providers_use_shipped_definitions(provider_id: str, model: str, endpoint: str):
    backend = build_builtin_backend(
        get_provider_spec(provider_id, "video", endpoint),
        _loaded(credentials={"api_key": "sk-test"}, provider_id=provider_id),
        model,
    )

    assert isinstance(backend, DeclarativeVideoBackend)
    assert backend.model == model
    assert backend.name == provider_id
    assert backend._definition is ENDPOINT_REGISTRY[endpoint].definition


class TestBuildSimpleBaseUrlPriority:
    """Simple-family base_url priority: explicit user value > registry default > not passed."""

    def test_ark_image_falls_back_to_registry_default(self):
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="ark")
        assert _built(get_provider_spec("ark", "image"), config, "doubao-seed-2-0-pro-260215") == {
            "media": "image",
            "backend": "ark-seedream-4",
            "kwargs": {
                "api_key": "sk-test",
                "model": "doubao-seed-2-0-pro-260215",
                "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            },
        }

    def test_user_base_url_wins_over_registry_default(self):
        config = _loaded(
            credentials={"api_key": "sk-test", "base_url": "https://custom.example.com/v3"},
            provider_id="ark",
        )
        assert _built(get_provider_spec("ark", "image"), config, "model-x")["kwargs"] == {
            "api_key": "sk-test",
            "model": "model-x",
            "base_url": "https://custom.example.com/v3",
        }

    def test_ark_agent_plan_uses_own_plan_base_url(self):
        # ark-agent-plan reuses the Ark backend on the media side, but its registry default is a separate /api/plan/v3
        # (not ark's /api/v3).
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="ark-agent-plan")
        built = _built(get_provider_spec("ark-agent-plan", "video"), config, "doubao-seedance-2.0")
        assert built == {
            "media": "video",
            "backend": "ark-seedance-2",
            "kwargs": {
                "api_key": "sk-test",
                "model": "doubao-seedance-2.0",
                "base_url": "https://ark.cn-beijing.volces.com/api/plan/v3",
            },
        }

    @pytest.mark.parametrize("provider_id", ["ark", "ark-agent-plan"])
    def test_ark_video_reports_the_inference_credential_record(self, provider_id: str):
        """方舟视频通道报出实际使用的凭证记录（供素材库核对绑定）；凭证不来自记录时不报出。"""
        meta = PROVIDER_REGISTRY.get(provider_id)
        assert meta is not None
        config = dataclasses.replace(
            _loaded(credentials={"api_key": "TEST-ark-key"}, provider_id=provider_id), credential_id=11
        )
        kwargs = _built(get_provider_spec(provider_id, "video"), config, "doubao-seedance-2-0-260128")["kwargs"]
        assert kwargs["inference_credential"] == InferenceCredentialRef(
            credential_type="builtin",
            credential_id=11,
            api_key="TEST-ark-key",
            base_url=None,
            default_base_url=meta.default_base_url,
        )
        plain = _loaded(credentials={"api_key": "TEST-ark-key"}, provider_id=provider_id)
        assert "inference_credential" not in _built(get_provider_spec(provider_id, "video"), plain, "m")["kwargs"]

    @pytest.mark.parametrize(
        ("provider_id", "model_id", "endpoint"),
        [
            ("ark", "doubao-seedance-2-0-260128", "ark-seedance-2"),
            ("ark", "doubao-seedance-2-0-mini-260615", "ark-seedance-2"),
            ("ark", "doubao-seedance-2-5-260628", "ark-seedance-2-5"),
            ("ark-agent-plan", "doubao-seedance-2.0-fast", "ark-seedance-2"),
        ],
    )
    def test_ark_video_builds_through_the_seedance_endpoint_of_the_model(
        self, provider_id: str, model_id: str, endpoint: str
    ):
        """官方收录的方舟视频模型按数据声明的 Seedance 端点装配。"""
        config = _loaded(credentials={"api_key": "TEST-ark-key"}, provider_id=provider_id)
        spec = builtin_model_spec(provider_id, "video", model_id)
        assert spec.endpoint == endpoint
        assert _built(spec, config, model_id)["backend"] == endpoint

    def test_grok_image_no_default_no_user_omits_base_url(self):
        # grok has no registry default and the user set none -> base_url not passed (the grok backend does not accept it).
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="grok")
        assert _built(get_provider_spec("grok", "image"), config, "grok-2-image")["kwargs"] == {
            "api_key": "sk-test",
            "model": "grok-2-image",
        }

    def test_missing_api_key_omitted_so_sdk_env_fallback_survives(self):
        # User has no api_key -> api_key not passed (rather than passing None): each backend decides on its env-var
        # fallback (the OpenAI SDK reads OPENAI_API_KEY) or fails loudly; an explicit None would override the fallback.
        config = _loaded(credentials={}, provider_id="openai")
        assert _built(get_provider_spec("openai", "image"), config, "gpt-image-1")["kwargs"] == {"model": "gpt-image-1"}


class TestMediaRegistryRouting:
    """_build_simple picks the create_backend of the matching registry by media_type (the only branching logic)."""

    def test_dashscope_video_uses_video_registry_and_default(self):
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="dashscope")
        assert _built(get_provider_spec("dashscope", "video"), config, "wan2.7-r2v") == {
            "media": "video",
            "backend": "dashscope-always-on-video",
            "kwargs": {
                "api_key": "sk-test",
                "model": "wan2.7-r2v",
                "base_url": "https://dashscope.aliyuncs.com",
            },
        }

    def test_dashscope_video_passes_wan3_base_url(self):
        # The wan3-only maas domain is a separate key, consumed only by the video lane; not written to kwargs when unset.
        config = _loaded(
            credentials={"api_key": "sk-test", "wan3_base_url": "https://maas.example.com/ws-1/api/v1"},
            provider_id="dashscope",
        )
        built = _built(get_provider_spec("dashscope", "video"), config, "wan3.0-video")
        assert built["kwargs"]["wan3_base_url"] == "https://maas.example.com/ws-1/api/v1"

    def test_dashscope_video_omits_unset_wan3_base_url(self):
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="dashscope")
        built = _built(get_provider_spec("dashscope", "video"), config, "wan3.0-video")
        assert "wan3_base_url" not in built["kwargs"]

    def test_dashscope_audio_uses_audio_registry(self):
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="dashscope")
        assert _built(get_provider_spec("dashscope", "audio"), config, "qwen3-tts-flash") == {
            "media": "audio",
            "backend": "dashscope-tts",
            "kwargs": {
                "api_key": "sk-test",
                "model": "qwen3-tts-flash",
                "base_url": "https://dashscope.aliyuncs.com",
            },
        }

    def test_dashscope_speech_synthesizer_endpoint_uses_its_own_registry_name(self):
        config = _loaded(credentials={"api_key": "sk-test"}, provider_id="dashscope")
        spec = get_provider_spec("dashscope", "audio", "dashscope-speech-synthesizer")
        assert _built(spec, config, "qwen-audio-3.1-tts-flash") == {
            "media": "audio",
            "backend": "dashscope-speech-synthesizer",
            "kwargs": {
                "api_key": "sk-test",
                "model": "qwen-audio-3.1-tts-flash",
                "base_url": "https://dashscope.aliyuncs.com",
            },
        }


class TestGeminiSpec:
    """gemini special family: backend_type branches by provider_id (one row each for aistudio/vertex), image/video
    pass base_url through symmetrically, the shared rate_limiter is injected, and image_model/video_model differ
    in naming. api_key and base_url are passed through unconditionally (including None): the backend's
    resolve_gemini_api_key / normalize_base_url handle None (read env var / omit); the vertex branch structurally
    ignores base_url (vertexai=True + service-account credentials, no injection point).
    """

    def test_aistudio_image_sets_base_url_and_image_model(self):
        spec = get_provider_spec("gemini-aistudio", "image")
        assert spec.registry_backend == "gemini"
        limiter = object()
        config = LoadedConfig(
            credentials={"api_key": "sk-aistudio", "base_url": "https://custom.example.com"},
            provider_meta=PROVIDER_REGISTRY.get("gemini-aistudio"),
            rate_limiter=limiter,
        )
        assert _built(spec, config, "gemini-3.1-flash-image-preview") == {
            "media": "image",
            "backend": "gemini",
            "kwargs": {
                "backend_type": "aistudio",
                "api_key": "sk-aistudio",
                "base_url": "https://custom.example.com",
                "rate_limiter": limiter,
                "image_model": "gemini-3.1-flash-image-preview",
            },
        }

    def test_vertex_image_backend_type_vertex(self):
        config = LoadedConfig(
            credentials={"api_key": None, "base_url": None, "credentials_path": "/legacy/vertex.json"},
            provider_meta=PROVIDER_REGISTRY.get("gemini-vertex"),
            rate_limiter=None,
        )
        # vertex has no api_key/base_url: still passes None through unconditionally (backend falls back to the credentials file / omits base_url).
        assert _built(get_provider_spec("gemini-vertex", "image"), config, None)["kwargs"] == {
            "backend_type": "vertex",
            "api_key": None,
            "base_url": None,
            "rate_limiter": None,
            "image_model": None,
            "credentials_path": "/legacy/vertex.json",
        }

    def test_aistudio_video_sets_base_url_uses_video_model(self):
        spec = get_provider_spec("gemini-aistudio", "video")
        assert spec.registry_backend == "gemini"
        limiter = object()
        config = LoadedConfig(
            credentials={"api_key": "sk-aistudio", "base_url": "https://custom.example.com"},
            provider_meta=PROVIDER_REGISTRY.get("gemini-aistudio"),
            rate_limiter=limiter,
        )
        # video mirrors image: aistudio passes the user base_url through; the named param is video_model, not image_model.
        assert _built(spec, config, "veo-3.1-lite-generate-preview") == {
            "media": "video",
            "backend": "gemini",
            "kwargs": {
                "backend_type": "aistudio",
                "api_key": "sk-aistudio",
                "base_url": "https://custom.example.com",
                "rate_limiter": limiter,
                "video_model": "veo-3.1-lite-generate-preview",
            },
        }

    def test_vertex_video_backend_type_vertex(self):
        config = LoadedConfig(
            credentials={"api_key": None, "base_url": None, "credentials_path": "/legacy/vertex.json"},
            provider_meta=PROVIDER_REGISTRY.get("gemini-vertex"),
            rate_limiter=None,
        )
        # vertex has no api_key/base_url: still passes None unconditionally (symmetric with vertex image, ignored structurally in the backend).
        assert _built(get_provider_spec("gemini-vertex", "video"), config, "veo-3.1-generate-preview")["kwargs"] == {
            "backend_type": "vertex",
            "api_key": None,
            "base_url": None,
            "rate_limiter": None,
            "video_model": "veo-3.1-generate-preview",
            "credentials_path": "/legacy/vertex.json",
        }

    @pytest.mark.parametrize(
        ("provider_id", "backend_type", "credentials", "extra"),
        [
            ("gemini-aistudio", "aistudio", {"api_key": "sk-aistudio", "base_url": "https://custom.example.com"}, {}),
            (
                "gemini-vertex",
                "vertex",
                {"credentials_path": "/legacy/vertex.json"},
                {"credentials_path": "/legacy/vertex.json"},
            ),
        ],
    )
    def test_audio_both_modes_build_gemini_tts(self, provider_id, backend_type, credentials, extra):
        config = LoadedConfig(
            credentials=credentials, provider_meta=PROVIDER_REGISTRY.get(provider_id), rate_limiter=None
        )
        assert _built(get_provider_spec(provider_id, "audio"), config, "gemini-3.8-flash-tts") == {
            "media": "audio",
            "backend": "gemini",
            "kwargs": {
                "backend_type": backend_type,
                "api_key": credentials.get("api_key"),
                "base_url": credentials.get("base_url"),
                "model": "gemini-3.8-flash-tts",
                **extra,
            },
        }

    @pytest.mark.parametrize(
        ("provider_id", "endpoint", "backend_type", "credentials", "extra"),
        [
            ("gemini-aistudio", "gemini-interactions-video", "aistudio", {"api_key": "sk-aistudio"}, {}),
            (
                "gemini-vertex",
                "gemini-vertex-interactions-video",
                "vertex",
                {"credentials_path": "/legacy/vertex.json"},
                {"credentials_path": "/legacy/vertex.json"},
            ),
        ],
    )
    def test_interactions_video_endpoint_builds_its_own_backend_with_the_same_credentials(
        self, provider_id, endpoint, backend_type, credentials, extra
    ):
        assert get_provider_spec(provider_id, "video").endpoint != endpoint
        config = LoadedConfig(
            credentials=credentials, provider_meta=PROVIDER_REGISTRY.get(provider_id), rate_limiter=None
        )
        assert _built(get_provider_spec(provider_id, "video", endpoint), config, "gemini-omni-1.1-flash") == {
            "media": "video",
            "backend": endpoint,
            "kwargs": {
                "backend_type": backend_type,
                "api_key": credentials.get("api_key"),
                "base_url": credentials.get("base_url"),
                "rate_limiter": None,
                "video_model": "gemini-omni-1.1-flash",
                **extra,
            },
        }

    def test_bare_gemini_not_registered(self):
        # A bare "gemini" (no aistudio/vertex suffix) is a dead path: the resolver only produces suffixed ids.
        # Fail loudly; do not register a fallback row for a dead path.
        assert ("gemini", "image") not in PROVIDER_SPEC_REGISTRY
        assert ("gemini", "video") not in PROVIDER_SPEC_REGISTRY


class TestKlingSpec:
    """kling special family: dual-mode auth, one or the other (api_key wins -> auth_mode=bearer; otherwise
    access_key+secret_key -> auth_mode=jwt); on the image side api_model_name is decoupled (the amphibious alias
    key reads the registry api_model_name) and base_url has a fallback (db > registry default; the domestic
    domain has moved to api-beijing). The video backend does not accept api_model_name -- asymmetric, the video
    closure does not pass it.
    """

    @staticmethod
    def _kling_config(**credentials) -> LoadedConfig:
        return LoadedConfig(
            credentials=credentials,
            provider_meta=PROVIDER_REGISTRY.get("kling"),
            rate_limiter=None,
        )

    def test_image_dual_secret_and_jwt(self):
        spec = get_provider_spec("kling", "image")
        assert spec.registry_backend == "kling"
        config = self._kling_config(access_key="ak-1", secret_key="sk-1")
        assert _built(spec, config, "kling-image-o1") == {
            "media": "image",
            "backend": "kling",
            "kwargs": {
                "auth_mode": "jwt",
                "access_key": "ak-1",
                "secret_key": "sk-1",
                "model": "kling-image-o1",
                "base_url": "https://api-beijing.klingai.com/v1",
            },
        }

    def test_image_api_model_name_decoupled_for_amphibious_alias(self):
        # The registry api_model_name of the amphibious alias key kling-v3-omni-image is kling-v3-omni (the real API name is sent).
        config = self._kling_config(access_key="ak-1", secret_key="sk-1")
        assert _built(get_provider_spec("kling", "image"), config, "kling-v3-omni-image")["kwargs"] == {
            "auth_mode": "jwt",
            "access_key": "ak-1",
            "secret_key": "sk-1",
            "model": "kling-v3-omni-image",
            "api_model_name": "kling-v3-omni",
            "base_url": "https://api-beijing.klingai.com/v1",
        }

    def test_image_production_assembly_forwards_api_model_name(self):
        from lib.config.resolver import ProviderModel
        from lib.video_runtime.image_assembly import BuiltinImageSpec, build_image
        from lib.video_runtime.image_resolution import _builtin_image_snapshot

        snapshot, builtin, api_model_name = _builtin_image_snapshot(ProviderModel("kling", "kling-v3-omni-image"))
        assert api_model_name == "kling-v3-omni"
        spec = BuiltinImageSpec(
            snapshot,
            builtin.endpoint,
            builtin.registry_backend,
            self._kling_config(access_key="ak-1", secret_key="sk-1"),
            api_model_name=api_model_name,
        )
        with _captured_backend_construction() as records:
            build_image(spec)
        assert len(records) == 1
        assert records[0]["kwargs"]["api_model_name"] == "kling-v3-omni"

    def test_image_user_base_url_wins_over_registry_default(self):
        config = self._kling_config(access_key="ak-1", secret_key="sk-1", base_url="https://relay.example.com")
        assert _built(get_provider_spec("kling", "image"), config, "kling-image-o1")["kwargs"] == {
            "auth_mode": "jwt",
            "access_key": "ak-1",
            "secret_key": "sk-1",
            "model": "kling-image-o1",
            "base_url": "https://relay.example.com",
        }

    def test_video_dual_secret_no_api_model_name(self):
        spec = get_provider_spec("kling", "video")
        assert spec.registry_backend == "kling-video-pro-silent"
        config = self._kling_config(access_key="ak-1", secret_key="sk-1")
        # The video backend does not accept api_model_name: not passed even when the model is an alias.
        assert _built(spec, config, "kling-v3") == {
            "media": "video",
            "backend": "kling-video-pro-silent",
            "kwargs": {
                "auth_mode": "jwt",
                "access_key": "ak-1",
                "secret_key": "sk-1",
                "model": "kling-v3",
                "base_url": "https://api-beijing.klingai.com/v1",
            },
        }

    def test_video_api_key_dispatches_bearer_mode(self):
        """Only api_key set (no access_key/secret_key) -> auth_mode=bearer; access_key/secret_key are not passed through."""
        config = self._kling_config(api_key="sk-api-1")
        assert _built(get_provider_spec("kling", "video"), config, "kling-v3")["kwargs"] == {
            "auth_mode": "bearer",
            "api_key": "sk-api-1",
            "model": "kling-v3",
            "base_url": "https://api-beijing.klingai.com/v1",
        }

    def test_image_api_key_dispatches_bearer_mode_with_api_model_name(self):
        """On the image side, bearer mode also layers on the api_model_name decoupling (amphibious alias key)."""
        config = self._kling_config(api_key="sk-api-1")
        assert _built(get_provider_spec("kling", "image"), config, "kling-v3-omni-image")["kwargs"] == {
            "auth_mode": "bearer",
            "api_key": "sk-api-1",
            "model": "kling-v3-omni-image",
            "api_model_name": "kling-v3-omni",
            "base_url": "https://api-beijing.klingai.com/v1",
        }

    def test_model_path_endpoint_uses_api_key_without_version_segment(self):
        from lib.backends.video_backends.kling_model_path import KlingModelPathVideoBackend

        spec = get_provider_spec("kling", "video", "kling-video-model-path")
        backend = build_builtin_backend(spec, self._kling_config(api_key="sk-api-1"), "kling-4.0")
        assert isinstance(backend, KlingModelPathVideoBackend)
        assert backend._base_url == "https://api-beijing.klingai.com"

    def test_model_path_endpoint_refuses_dual_secret(self):
        from arcreel_market_core.video_backend_contract import VideoCapabilityError

        spec = get_provider_spec("kling", "video", "kling-video-model-path")
        with pytest.raises(VideoCapabilityError) as caught:
            build_builtin_backend(spec, self._kling_config(access_key="ak-1", secret_key="sk-1"), "kling-4.0")
        assert caught.value.code == "video_kling_api_key_required"
        assert caught.value.params == {"model": "kling-4.0"}

    def test_image_model_path_endpoint_uses_api_key_without_version_segment(self):
        from lib.backends.image_backends.kling_model_path import KlingModelPathImageBackend

        spec = get_provider_spec("kling", "image", "kling-image-model-path")
        backend = build_builtin_backend(spec, self._kling_config(api_key="sk-api-1"), "kling-4.0")
        assert isinstance(backend, KlingModelPathImageBackend)
        assert backend._base_url == "https://api-beijing.klingai.com"

    def test_image_model_path_endpoint_refuses_dual_secret(self):
        from lib.backends.image_errors import ImageCapabilityError

        spec = get_provider_spec("kling", "image", "kling-image-model-path")
        with pytest.raises(ImageCapabilityError) as caught:
            build_builtin_backend(spec, self._kling_config(access_key="ak-1", secret_key="sk-1"), "kling-4.0")
        assert caught.value.code == "image_kling_api_key_required"
        assert caught.value.params == {"model": "kling-4.0"}

    def test_api_key_takes_priority_over_dual_secret_when_both_set(self):
        """When both are set, api_key wins (access_key/secret_key are not passed through)."""
        config = self._kling_config(api_key="sk-api-1", access_key="ak-1", secret_key="sk-1")
        assert _built(get_provider_spec("kling", "video"), config, "kling-v3")["kwargs"] == {
            "auth_mode": "bearer",
            "api_key": "sk-api-1",
            "model": "kling-v3",
            "base_url": "https://api-beijing.klingai.com/v1",
        }


class TestTextSimpleSpec:
    def test_user_base_url_wins(self):
        config = _loaded(credentials={"api_key": "k", "base_url": "https://relay.test/v3"}, provider_id="ark")
        built = _built(get_provider_spec("ark", "text"), config, "m")
        assert built["kwargs"]["base_url"] == "https://relay.test/v3"

    def test_grok_no_default_no_user_omits_base_url(self):
        config = _loaded(credentials={"api_key": "grok-key"}, provider_id="grok")
        assert _built(get_provider_spec("grok", "text"), config, "grok-4")["kwargs"] == {
            "model": "grok-4",
            "api_key": "grok-key",
        }

    def test_api_key_passed_unconditionally_even_when_missing(self):
        # The text simple family passes api_key through unconditionally (including None), asymmetric with the media simple family's "omit when unset".
        config = _loaded(credentials={}, provider_id="grok")
        assert _built(get_provider_spec("grok", "text"), config, "grok-4")["kwargs"] == {
            "model": "grok-4",
            "api_key": None,
        }


class TestTextGeminiSpec:
    """gemini text: aistudio (base_url always passes the user value through) / vertex (backend=vertex + gcs_bucket)
    are two rows by provider_id; registry_backend is "gemini" for both. Text gemini does not accept rate_limiter.
    """

    def test_aistudio_passes_user_base_url_unconditionally(self):
        spec = get_provider_spec("gemini-aistudio", "text")
        assert spec.registry_backend == "gemini"
        config = _loaded(credentials={"api_key": "g-key", "base_url": ""}, provider_id="gemini-aistudio")
        # base_url is passed through unconditionally (including the empty string), no fallback to the registry default.
        assert _built(spec, config, "gemini-3-flash-preview") == {
            "media": "text",
            "backend": "gemini",
            "kwargs": {"model": "gemini-3-flash-preview", "api_key": "g-key", "base_url": ""},
        }

    def test_vertex_uses_gcs_bucket_no_api_key(self):
        spec = get_provider_spec("gemini-vertex", "text")
        assert spec.registry_backend == "gemini"
        config = _loaded(
            credentials={"gcs_bucket": "my-bucket", "credentials_path": "/legacy/vertex.json"},
            provider_id="gemini-vertex",
        )
        assert _built(spec, config, "gemini-3-flash-preview")["kwargs"] == {
            "model": "gemini-3-flash-preview",
            "backend": "vertex",
            "gcs_bucket": "my-bucket",
            "credentials_path": "/legacy/vertex.json",
        }


class TestTextOpenAICompatSpec:
    """OpenAI-compat text: openai maps to "openai-responses" (Responses) and passes the user base_url directly;
    dashscope/minimax map to "openai" (Chat Completions), derive base_url from host via the helper and pass
    provider_name through for billing attribution (so usage accounting hits their own CNY rate, not OpenAI USD).
    """

    def test_openai_uses_responses_and_passes_user_base_url(self):
        spec = get_provider_spec("openai", "text")
        assert spec.registry_backend == "openai-responses"
        config = _loaded(credentials={"api_key": "oa", "base_url": "https://relay.test/v1"}, provider_id="openai")
        assert _built(spec, config, "gpt-5") == {
            "media": "text",
            "backend": "openai-responses",
            "kwargs": {"model": "gpt-5", "api_key": "oa", "base_url": "https://relay.test/v1"},
        }

    def test_dashscope_derives_base_url_and_passes_provider_name(self):
        spec = get_provider_spec("dashscope", "text")
        assert spec.registry_backend == "openai"
        assert spec.endpoint == "dashscope-chat"
        config = _loaded(credentials={"api_key": "ds"}, provider_id="dashscope")
        assert _built(spec, config, "qwen-max")["kwargs"] == {
            "model": "qwen-max",
            "api_key": "ds",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "provider_name": "dashscope",
            "endpoint": "dashscope-chat",
        }
        compat_spec = get_provider_spec("dashscope", "text", "openai-chat")
        assert _built(compat_spec, config, "qwen-max")["kwargs"]["endpoint"] == "openai-chat"

    def test_dashscope_user_host_derives_compatible_mode_path(self):
        # User enters a custom host -> the helper still derives the /compatible-mode/v1 suffix.
        config = _loaded(
            credentials={"api_key": "ds", "base_url": "https://dashscope-intl.aliyuncs.com"},
            provider_id="dashscope",
        )
        built = _built(get_provider_spec("dashscope", "text"), config, "qwen-max")
        assert built["kwargs"]["base_url"] == "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"

    def test_minimax_derives_base_url_and_passes_provider_name(self):
        spec = get_provider_spec("minimax", "text")
        assert spec.registry_backend == "openai"
        config = _loaded(credentials={"api_key": "mm"}, provider_id="minimax")
        assert _built(spec, config, "minimax-text-01")["kwargs"] == {
            "model": "minimax-text-01",
            "api_key": "mm",
            "base_url": "https://api.minimaxi.com/v1",
            "provider_name": "minimax",
            "endpoint": "openai-chat",
        }


class TestRegistryShape:
    def test_unknown_provider_media_fails_loud(self):
        with pytest.raises(ValueError, match="no builtin ProviderSpec"):
            get_provider_spec("ark", "audio")

    def test_audio_registered(self):
        audio_keys = {k for k in PROVIDER_SPEC_REGISTRY if k[1] == "audio"}
        assert audio_keys == {
            ("dashscope", "audio"),
            ("minimax", "audio"),
            ("grok", "audio"),
            ("ark-agent-plan", "audio"),
            ("gemini-aistudio", "audio"),
            ("gemini-vertex", "audio"),
        }

    def test_simple_family_image_video_complete(self):
        for provider in ("ark", "ark-agent-plan", "grok", "openai", "vidu", "dashscope", "minimax"):
            assert (provider, "image") in PROVIDER_SPEC_REGISTRY
            assert (provider, "video") in PROVIDER_SPEC_REGISTRY

    def test_text_family_complete(self):
        text_keys = {k for k in PROVIDER_SPEC_REGISTRY if k[1] == "text"}
        assert text_keys == {
            ("ark", "text"),
            ("ark-agent-plan", "text"),
            ("grok", "text"),
            ("agnes", "text"),
            ("gemini-aistudio", "text"),
            ("gemini-vertex", "text"),
            ("openai", "text"),
            ("dashscope", "text"),
            ("minimax", "text"),
        }

    def test_bare_gemini_text_not_registered(self):
        # Same as the media side: a bare "gemini" is a dead path, the resolver only produces suffixed ids; fail loudly, no fallback row.
        assert ("gemini", "text") not in PROVIDER_SPEC_REGISTRY


class TestValidateProviderSpecs:
    """内置装配表的条目与端点清单须在导入时通过校验。"""

    def test_passes_on_real_registry(self):
        _validate_provider_specs()
        # An empty table does not raise either; validation must rest on the real table being non-empty.
        assert PROVIDER_SPEC_REGISTRY

    def test_key_field_mismatch_rejected(self, monkeypatch: pytest.MonkeyPatch):
        bad = dataclasses.replace(PROVIDER_ENDPOINT_SPECS[("ark", "ark-seedream-4")], provider_id="drifted")
        monkeypatch.setitem(PROVIDER_ENDPOINT_SPECS, ("ark", "ark-seedream-4"), bad)
        with pytest.raises(ValueError, match=r"key .* does not match spec"):
            _validate_provider_specs()

    def test_registry_backend_names_are_registered(self):
        """Registry names all exist in the matching backend registry -- kept in unit tests (importing all backends is fine), not checked at import time."""
        from lib.backends.audio_backends import get_registered_backends as audio_names
        from lib.backends.image_backends import get_registered_backends as image_names
        from lib.backends.text_backends import get_registered_backends as text_names
        from lib.backends.video_backends import get_registered_backends as video_names

        registered = {
            "image": set(image_names()),
            "video": set(video_names()),
            "audio": set(audio_names()),
            "text": set(text_names()),
        }
        for spec in PROVIDER_ENDPOINT_SPECS.values():
            media = spec.media_type
            if spec.registry_backend == "declarative":
                continue
            assert spec.registry_backend in registered[media], (
                f"{spec.registry_backend!r} 未注册到 {media} backend registry"
            )
