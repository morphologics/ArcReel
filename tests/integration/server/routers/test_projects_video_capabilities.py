"""video-capabilities query of the projects routes."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from lib.catalog.errors import ModelNotInCatalogError
from lib.config.resolver import ConfigResolver
from lib.generation.video_request_facts import (
    ENDPOINT_FIXED_PLANNING_DURATIONS,
    VideoRequestFacts,
    VideoRequestFactsFailure,
)
from lib.i18n.zh import errors as zh_errors
from lib.video_runtime.resolution import read_video_request_facts
from server.routers import projects
from tests.factories import make_display_names, seed_endpoint_fixed_video_model
from tests.integration.server.routers.projects_router_support import (
    _FakePM,
    build_projects_client,
)


class TestGetVideoCapabilities:
    """GET /projects/{name}/video-capabilities"""

    def _patch_resolver(self, monkeypatch, side_effect=None, return_value=None):
        """替换 resolve_project_video_capabilities 以验证路由层的错误映射。"""
        from unittest.mock import AsyncMock

        mock = AsyncMock(side_effect=side_effect) if side_effect is not None else AsyncMock(return_value=return_value)
        monkeypatch.setattr(projects, "resolve_project_video_capabilities", mock)
        return mock

    def test_malformed_video_backend_returns_400(self, tmp_path, monkeypatch):
        self._patch_resolver(monkeypatch, return_value={})
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            resp = client.get(
                "/api/v1/projects/ready/video-capabilities",
                params={"video_backend": "no-slash"},
            )
        assert resp.status_code == 400

    def test_unknown_project_returns_404(self, tmp_path, monkeypatch):
        self._patch_resolver(monkeypatch, return_value={})
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            resp = client.get("/api/v1/projects/nonexistent/video-capabilities")
            assert resp.status_code == 404

    def test_resolver_value_error_returns_422(self, tmp_path, monkeypatch):
        self._patch_resolver(monkeypatch, side_effect=ValueError("model not found: grok/unknown"))
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            resp = client.get("/api/v1/projects/ready/video-capabilities")
            assert resp.status_code == 422
            detail = resp.json()["detail"]
            # The raw exception text only goes to the log, not into the user-visible response (en/vi UIs must not get
            # untranslated English raw text mixed in)
            assert "model not found" not in detail
            assert detail == zh_errors.MESSAGES["video_capabilities_unresolved"].format(name="ready")

    def test_provider_without_catalog_model_returns_unsupported_media_400(self, tmp_path, monkeypatch):
        """A built-in provider written bare in the project has no video models: return a 400 "this provider does not support
        this kind of generation", not swallowed by a generic 422.
        """
        self._patch_resolver(
            monkeypatch, side_effect=ModelNotInCatalogError(provider_id="openai", model_id="", media_type="video")
        )
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            resp = client.get("/api/v1/projects/ready/video-capabilities", headers={"Accept-Language": "en"})
        assert resp.status_code == 400
        assert "does not support video generation" in resp.json()["detail"]

    def test_capability_bucket_error_returns_localized_400(self, tmp_path, monkeypatch):
        """Errors from the task type bucket resolution gate become a structured 400 with fix guidance, not swallowed by the
        generic 422 message.
        """
        from lib.config.resolver import VideoBucketCapabilityError

        self._patch_resolver(
            monkeypatch,
            side_effect=VideoBucketCapabilityError(
                code="video_capability_missing_r2v",
                generation_type="r2v",
                provider_id="kling",
                model_id="kling-v3",
                message="video model kling/kling-v3 lacks the capability required by the r2v bucket",
            ),
        )
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            resp = client.get("/api/v1/projects/ready/video-capabilities")
            assert resp.status_code == 400
            assert resp.json()["detail"] == zh_errors.MESSAGES["video_capability_missing_r2v"].format(
                **make_display_names().apply({"provider": "kling", "model": "kling-v3"})
            )


class TestRealResolverResponse:
    """The success path runs the real ConfigResolver + registry + in-memory DB, covering the actual shape of the response
    body after JSON serialization.
    """

    VEO = "gemini-vertex/veo-3.1-generate-001"

    @pytest.mark.parametrize("fixed_bucket", ["i2v", "r2v"])
    async def test_endpoint_fixed_follows_the_bucket_the_payload_answers(
        self, tmp_path, db_engine, monkeypatch, fixed_bucket
    ):
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        fixed_model = await seed_endpoint_fixed_video_model(factory, reference_images=True)
        pm = _FakePM(tmp_path)
        pm.project_data["ready"].update(
            {
                "generation_mode": "reference_video",
                "video_provider_r2v": fixed_model if fixed_bucket == "r2v" else self.VEO,
                "video_provider_i2v": fixed_model if fixed_bucket == "i2v" else self.VEO,
            }
        )
        client = build_projects_client(monkeypatch, pm, session_factory=factory)
        with client:
            response = client.get("/api/v1/projects/ready/video-capabilities")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["duration_endpoint_fixed"] is (fixed_bucket == "r2v")
        assert body["duration_endpoint_fixed_reason"] == ("endpoint" if fixed_bucket == "r2v" else None)
        # An empty tier set is given only to the timeline; content review picks durations from the tiers borrowed by script
        # planning, the same rule as the review conversion.
        constraints = body["duration_constraints"]
        assert constraints["allowed"] == ([] if fixed_bucket == "r2v" else [8])
        assert constraints["planning"] == (ENDPOINT_FIXED_PLANNING_DURATIONS if fixed_bucket == "r2v" else [8])

    @pytest.fixture
    def client(self, tmp_path, db_engine, monkeypatch) -> TestClient:
        pm = _FakePM(tmp_path)
        pm.project_data["ready"]["content_mode"] = "narration"
        pm.project_data["ready"]["video_backend"] = self.VEO
        pm.project_data["ready"]["model_settings"] = {self.VEO: {"resolution": "1080p"}}
        return build_projects_client(
            monkeypatch, pm, session_factory=async_sessionmaker(db_engine, expire_on_commit=False)
        )

    def test_saved_resolution_narrows_durations_with_reasons(self, client):
        """The default context narrows by the project's saved tier; supported_durations is still the model's full declared
        set.
        """
        with client:
            resp = client.get("/api/v1/projects/ready/video-capabilities")
        assert resp.status_code == 200
        body = resp.json()
        assert body["model"] == "veo-3.1-generate-001"
        assert body["supported_durations"] == [4, 6, 8]
        # excluded has int keys on the Python side; after JSON they can only be string keys, and the frontend looks them up
        # by String(duration).
        assert body["duration_constraints"] == {
            "resolution": "1080p",
            "uses_reference_images": False,
            "allowed": [8],
            "excluded": {"4": "resolution", "6": "resolution"},
            "planning": [8],
        }

    def test_candidate_missing_from_catalog_asks_to_reselect(self, client):
        with client:
            resp = client.get(
                "/api/v1/projects/ready/video-capabilities",
                params={"video_backend": "gemini-aistudio/deleted-model"},
            )
        assert resp.status_code == 400
        assert resp.json()["detail"] == zh_errors.MESSAGES["model_not_in_provider_catalog"].format(
            **make_display_names().apply({"provider": "gemini-aistudio", "model": "deleted-model"})
        )

    def test_explicit_auto_resolution_does_not_fall_back_to_saved(self, client):
        """An empty string for ``resolution`` is the form's "auto": it does not fall back to the saved 1080p, and the full
        set is selectable.
        """
        with client:
            resp = client.get("/api/v1/projects/ready/video-capabilities", params={"resolution": ""})
        assert resp.status_code == 200
        constraints = resp.json()["duration_constraints"]
        assert constraints["resolution"] is None
        assert constraints["allowed"] == [4, 6, 8]
        assert constraints["excluded"] == {}

    def test_reference_context_overrides_project_generation_mode(self, client):
        """An explicit ``uses_reference_images`` overrides the project generation mode, evaluating by the r2v bucket and
        reporting reference as the cause.
        """
        with client:
            resp = client.get(
                "/api/v1/projects/ready/video-capabilities",
                params={"resolution": "720p", "uses_reference_images": "true"},
            )
        assert resp.status_code == 200
        constraints = resp.json()["duration_constraints"]
        assert constraints["resolution"] == "720p"
        assert constraints["uses_reference_images"] is True
        assert constraints["allowed"] == [8]
        assert constraints["excluded"] == {"4": "reference", "6": "reference"}

    @pytest.mark.parametrize("candidate", ["grok/grok-imagine-video"])
    def test_candidate_identity_and_project_preferences(self, client, candidate):
        with client:
            response = client.get("/api/v1/projects/ready/video-capabilities", params={"video_backend": candidate})
        assert response.status_code == 200
        body = response.json()
        assert body["provider_id"] == "grok"
        assert body["model"] == "grok-imagine-video"
        assert body["generation_mode"] == "storyboard"
        assert body["content_mode"] == "narration"

    @pytest.mark.parametrize(("uses_reference_images", "allowed"), [(False, [4, 6, 8]), (True, [8])])
    def test_candidate_explicit_auto_resolution_and_bucket(self, client, uses_reference_images, allowed):
        with client:
            response = client.get(
                "/api/v1/projects/ready/video-capabilities",
                params={
                    "video_backend": self.VEO,
                    "resolution": "",
                    "uses_reference_images": str(uses_reference_images).lower(),
                },
            )
        assert response.status_code == 200
        constraints = response.json()["duration_constraints"]
        assert constraints["resolution"] is None
        assert constraints["uses_reference_images"] is uses_reference_images
        assert constraints["allowed"] == allowed


class TestDurationConstraintsMatchRequestFacts:
    """``duration_constraints`` give the same narrowed result as the video request facts after the same config is
    persisted.

    Previewing an unsaved resolution (the ``resolution`` query parameter) matches evaluating by facts after saving
    that resolution into the project.
    """

    VEO = "gemini-vertex/veo-3.1-generate-001"

    @pytest.mark.parametrize("candidate", [False, True], ids=["saved-model", "candidate-model"])
    @pytest.mark.parametrize(
        ("generation_mode", "generation_type"),
        [("storyboard", "i2v"), ("reference_video", "r2v")],
        ids=["without-reference-images", "with-reference-images"],
    )
    @pytest.mark.parametrize(
        ("saved", "query", "effective"),
        [
            pytest.param("1080p", None, "1080p", id="saved-resolution"),
            pytest.param(None, None, None, id="unset-resolution"),
            pytest.param("1080p", "720p", "720p", id="unsaved-resolution"),
            pytest.param("720p", "1080p", "1080p", id="unsaved-narrower-resolution"),
            pytest.param("1080p", "", None, id="unsaved-auto"),
        ],
    )
    async def test_preview_equals_facts_of_the_saved_configuration(
        self, tmp_path, db_engine, monkeypatch, candidate, generation_mode, generation_type, saved, query, effective
    ):
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        pm = _FakePM(tmp_path)
        bucket_key = f"video_provider_{generation_type}"
        project = {
            **pm.project_data["ready"],
            "generation_mode": generation_mode,
            bucket_key: "grok/grok-imagine-video" if candidate else self.VEO,
        }
        if saved is not None:
            project["model_settings"] = {self.VEO: {"resolution": saved}}
        pm.project_data["ready"] = project
        params: dict[str, str] = {"video_backend": self.VEO} if candidate else {}
        if query is not None:
            params["resolution"] = query
        with build_projects_client(monkeypatch, pm, session_factory=factory) as client:
            response = client.get("/api/v1/projects/ready/video-capabilities", params=params)

        saved_configuration = {**project, bucket_key: self.VEO}
        saved_configuration.pop("model_settings", None)
        if effective is not None:
            saved_configuration["model_settings"] = {self.VEO: {"resolution": effective}}
        facts = await read_video_request_facts(
            saved_configuration,
            route="reference_video" if generation_type == "r2v" else "storyboard",
            generation_type=generation_type,
            resolver=ConfigResolver(factory),
        )
        assert isinstance(facts, VideoRequestFacts)
        assert response.status_code == 200, response.text
        constraints = response.json()["duration_constraints"]
        assert constraints["resolution"] == facts.resolution == effective
        assert constraints["uses_reference_images"] is (generation_type == "r2v")
        assert constraints["allowed"] == list(facts.allowed_durations)
        assert constraints["excluded"] == {str(d): reason for d, reason in facts.excluded_durations}

    async def test_facts_failure_reports_its_problem_code(
        self, tmp_path, db_engine, monkeypatch, set_video_request_facts
    ):
        """When the bucket's video request facts cannot be resolved, return a localized 422 by problem code, giving no tiers."""
        set_video_request_facts(
            VideoRequestFactsFailure(
                "video_supported_durations_incompatible",
                (("provider", "gemini-vertex"), ("model", "veo-3.1-generate-001"), ("resolution", "4k")),
            )
        )
        pm = _FakePM(tmp_path)
        pm.project_data["ready"]["video_backend"] = self.VEO
        with build_projects_client(
            monkeypatch, pm, session_factory=async_sessionmaker(db_engine, expire_on_commit=False)
        ) as client:
            response = client.get("/api/v1/projects/ready/video-capabilities", params={"resolution": "4k"})
        assert response.status_code == 422
        assert response.json()["detail"] == zh_errors.MESSAGES["video_supported_durations_incompatible"].format(
            **make_display_names().apply({"provider": "gemini-vertex", "model": "veo-3.1-generate-001"})
        )

    @pytest.mark.parametrize("candidate", [False, True], ids=["saved-model", "candidate-model"])
    async def test_reference_project_i2v_preview_reports_the_i2v_tier(
        self, tmp_path, db_engine, monkeypatch, candidate
    ):
        """When a reference-to-video project previews an unsaved resolution by the i2v bucket, the tier is exactly the result
        of this i2v evaluation.
        """
        pm = _FakePM(tmp_path)
        pm.project_data["ready"].update(
            {
                "generation_mode": "reference_video",
                "video_provider_r2v": self.VEO,
                "video_provider_i2v": "grok/grok-imagine-video" if candidate else self.VEO,
                "model_settings": {self.VEO: {"resolution": "1080p"}},
            }
        )
        params = {"resolution": "720p", "uses_reference_images": "false"}
        if candidate:
            params["video_backend"] = self.VEO
        with build_projects_client(
            monkeypatch, pm, session_factory=async_sessionmaker(db_engine, expire_on_commit=False)
        ) as client:
            response = client.get("/api/v1/projects/ready/video-capabilities", params=params)

        assert response.status_code == 200, response.text
        constraints = response.json()["duration_constraints"]
        assert constraints["resolution"] == "720p"
        assert constraints["allowed"] == [4, 6, 8]
        assert constraints["excluded"] == {}


@pytest.mark.parametrize("tiers", [(4, 6), (3,)])
def test_capabilities_expose_planning_and_end_frame_tiers(tmp_path, db_engine, monkeypatch, tiers):
    from arcreel_catalog_core import DurationConstraints
    from lib.catalog.query import catalog_data
    from tests.catalog_support import install_catalog, with_entry_facts

    install_catalog(
        monkeypatch,
        with_entry_facts(
            catalog_data(),
            "gemini-vertex",
            "veo-3.1-generate-001",
            duration_constraints=DurationConstraints(with_end_frame=tiers),
        ),
    )
    pm = _FakePM(tmp_path)
    pm.project_data["ready"].update(video_provider_i2v="gemini-vertex/veo-3.1-generate-001")
    with build_projects_client(
        monkeypatch, pm, session_factory=async_sessionmaker(db_engine, expire_on_commit=False)
    ) as client:
        response = client.get("/api/v1/projects/ready/video-capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["duration_constraints"]["allowed"] == [4, 6, 8]
    assert body["end_frame_unit_durations"] == {
        "without_end_frame": [4, 6, 8],
        "with_end_frame": [d for d in [4, 6, 8] if d in tiers],
        "excluded": {str(d): "end_frame" for d in [4, 6, 8] if d not in tiers},
        "problem": body["end_frame_unit_durations"]["problem"] if tiers == (3,) else None,
    }
    if tiers == (3,):
        assert body["end_frame_unit_durations"]["problem"]["code"] == "video_end_frame_durations_incompatible"
