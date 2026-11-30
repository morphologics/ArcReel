"""Endpoint test API: the three endpoints preview request, validate response and test connection.

All three share the one validator of the save API, so their error code sets are the same; this file locks that in by hitting four entry points with the same invalid definition.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Generator
from io import BytesIO
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lib.billing.ledger import Ledger
from lib.config.resolver import ConfigResolver
from lib.config.service import ConfigService
from lib.custom_provider import make_endpoint_key, make_provider_id
from lib.custom_provider.endpoint_test import TrialRunManager
from lib.db import get_async_session
from lib.db.models.api_call import ApiCall
from lib.db.repositories.custom_endpoint_repo import CustomEndpointRepository
from lib.db.repositories.custom_provider_repo import CustomProviderRepository
from server.auth import CurrentUserInfo, get_current_user
from server.error_handlers import register_error_handlers
from server.routers import custom_endpoints
from server.routers.endpoint_tests import get_config_resolver, get_trial_run_manager
from tests.auth_deps import AUTH_DEPENDENCIES
from tests.factories import comfyui_endpoint_definition, custom_endpoint_definition, image_bytes
from tests.fakes import MP4_BYTES, PNG_BYTES, bounded_poll_clock
from tests.http_capture import capture_http, only_request, request_json

PARAMETERS = {"model": "video-x", "prompt": "纸船顺流而下", "duration_seconds": 5}
INLINE_CREDENTIALS = {"base_url": "https://relay.test", "api_key": "sk-secret-key-1234"}
COMFYUI_CREDENTIALS = {"base_url": "https://comfy.test", "api_key": ""}


@pytest.fixture
def file_db_engine(file_db_factory: async_sessionmaker[AsyncSession]) -> AsyncEngine:
    """File-DB engine shared by this file's fixtures, with an independent connection each.

    ``TestClient`` returns as soon as the response body is sent, while the request dependency's session teardown and the background trial run's ledger entry write the DB concurrently;
    independent connections keep the two transactions from entangling.
    """
    return file_db_factory.kw["bind"]


@pytest.fixture
def trial_runs(tmp_path, file_db_engine) -> TrialRunManager:
    """Registry isolated to tmp_path and the file DB, injected via dependency override."""
    return TrialRunManager(
        root=tmp_path / "trial_runs",
        ledger=Ledger(session_factory=async_sessionmaker(file_db_engine, expire_on_commit=False)),
        read_poll_timeout=_fixed_timeout,
    )


@pytest.fixture
def endpoint_tests_app(file_db_engine, trial_runs: TrialRunManager) -> FastAPI:
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    app = FastAPI()

    async def _override_session():
        async with session_factory() as db_session:
            yield db_session

    app.dependency_overrides[get_async_session] = _override_session
    app.dependency_overrides[get_trial_run_manager] = lambda: trial_runs
    app.dependency_overrides[get_config_resolver] = lambda: ConfigResolver(session_factory)
    app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id="test", sub="test", role="admin")
    app.include_router(custom_endpoints.router, prefix="/api/v1", dependencies=AUTH_DEPENDENCIES)
    register_error_handlers(app)
    return app


@pytest.fixture
def client(endpoint_tests_app: FastAPI) -> Generator[TestClient, None, None]:
    with TestClient(endpoint_tests_app) as test_client:
        yield test_client


async def _fixed_timeout() -> int:
    return 600


def _mock_successful_run(router) -> None:
    router.post("https://relay.test/v1/video/create").mock(return_value=httpx.Response(200, json={"task_id": "job-42"}))
    router.get("https://relay.test/v1/video/fetch/job-42").mock(
        return_value=httpx.Response(
            200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
        )
    )
    router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))


def _mock_successful_comfyui_run(router) -> None:
    """A fake ComfyUI that works: submission returns a prompt_id, the second history query gives the terminal state, and the artifact is fetched via /view.

    ``/queue`` is provided too: in the round where history is still empty, this table decides whether the job was lost; only if the job is in the queue
    is it still waiting.
    """
    router.post("https://comfy.test/prompt").mock(return_value=httpx.Response(200, json={"prompt_id": "p-1"}))
    router.get("https://comfy.test/queue").mock(
        return_value=httpx.Response(200, json={"queue_running": [[0, "p-1", {}, [], {}]], "queue_pending": []})
    )
    router.get("https://comfy.test/history/p-1").mock(
        side_effect=[
            httpx.Response(200, json={}),
            httpx.Response(
                200,
                json={
                    "p-1": {
                        "status": {"completed": True, "status_str": "success"},
                        "outputs": {"9": {"gifs": [{"filename": "final.mp4", "subfolder": "", "type": "output"}]}},
                    }
                },
            ),
        ]
    )
    router.get("https://comfy.test/view").mock(return_value=httpx.Response(200, content=MP4_BYTES))


def _mock_successful_comfyui_image_run(router) -> None:
    """Same as above, but the artifact is an image: it hangs on the ``images`` key, and the fetched bytes carry a PNG header."""
    router.post("https://comfy.test/prompt").mock(return_value=httpx.Response(200, json={"prompt_id": "p-1"}))
    router.get("https://comfy.test/queue").mock(
        return_value=httpx.Response(200, json={"queue_running": [[0, "p-1", {}, [], {}]], "queue_pending": []})
    )
    router.get("https://comfy.test/history/p-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "p-1": {
                    "status": {"completed": True, "status_str": "success"},
                    "outputs": {
                        "9": {"images": [{"filename": "ArcReel_00001_.png", "subfolder": "", "type": "output"}]}
                    },
                }
            },
        )
    )
    router.get("https://comfy.test/view").mock(return_value=httpx.Response(200, content=PNG_BYTES))


def _comfyui_image_definition() -> dict[str, Any]:
    """An image ComfyUI endpoint definition: image endpoints lack the two semantic keys frame rate and negative input."""
    definition = comfyui_endpoint_definition(media_type="image")
    definition["bindings"] = {
        key: value for key, value in definition["bindings"].items() if key not in ("fps", "negative_prompt")
    }
    return definition


def _mock_comfyui_run_stuck_in_polling(router) -> asyncio.Event:
    """A fake ComfyUI that accepts the submission but never yields a terminal state; the returned event is set on the first history query.

    Waiting for this handshake gets exactly the situation "the remote already has a job running and the local side has entered polling", which is what cancel must stop,
    without guessing how many times the event loop has to yield.
    """
    polling = asyncio.Event()
    gate = asyncio.Event()

    async def _never_settles(_request: httpx.Request) -> httpx.Response:
        polling.set()
        await gate.wait()
        raise AssertionError("闸口只由取消解除，不该走到这里")

    router.post("https://comfy.test/prompt").mock(return_value=httpx.Response(200, json={"prompt_id": "p-1"}))
    router.get("https://comfy.test/history/p-1").mock(side_effect=_never_settles)
    router.get("https://comfy.test/system_stats").mock(
        return_value=httpx.Response(200, json={"system": {"comfyui_version": "0.26.1"}})
    )
    return polling


def _post(client: TestClient, path: str, payload: dict[str, Any]):
    return client.post(f"/api/v1/custom-endpoints/{path}", json=payload)


def _hold_submit(router) -> asyncio.Queue[None]:
    """Hold the submit request at a gate that only cancellation releases, so the run is certainly still in progress until the test says stop.

    If "still in progress" were maintained by polling ``status: processing``, it would be a race: one poll round under the fake table takes almost
    no real time, so the background task could exhaust ``poll_timeout`` between two assertions, hit a terminal state and release the slot. The gate
    hands this lifetime to the test, so the conclusion holds however loaded the machine is.

    Each submit request arriving at the gate puts one item into the returned queue. Before cancelling, wait for it via ``client.portal.call(queue.get)``:
    when ``create`` returns, the background task may still be in the ledger insert before submission; a cancel landing there would make SQLAlchemy
    invalidate the connection, the in-memory DB would lose its tables along with its only connection, the next run's ledger insert would fail and end on its own, and cancelling it would give 404.
    """
    arrived: asyncio.Queue[None] = asyncio.Queue()
    gate = asyncio.Event()

    async def _never_responds(_request: httpx.Request) -> httpx.Response:
        arrived.put_nowait(None)
        await gate.wait()
        raise AssertionError("闸口只由取消解除，不该走到这里")

    router.post("https://relay.test/v1/video/create").mock(side_effect=_never_responds)
    return arrived


class TestPreviewRequest:
    def test_returns_the_rendered_submit_and_poll_requests(self, client: TestClient):
        resp = _post(
            client,
            "preview-request",
            {
                "definition": custom_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": INLINE_CREDENTIALS,
            },
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["submit"]["url"] == "https://relay.test/v1/video/create"
        assert body["submit"]["headers"]["Authorization"] == "Bearer ****1234"
        assert body["poll"]["url"].endswith("{{ task_id }}")
        assert body["result"] is None

    def test_a_fixed_url_definition_previews_with_only_an_api_key(self, client: TestClient):
        """When all three URL sections are hard-coded absolute addresses, a credential with only an api_key must not be dropped to a placeholder."""
        definition = custom_endpoint_definition()
        definition["submit"] = {**definition["submit"], "url": "https://fixed.test/v1/video/create"}
        definition["poll"] = {**definition["poll"], "url": "https://fixed.test/v1/video/fetch/{{ task_id }}"}

        resp = _post(
            client,
            "preview-request",
            {
                "definition": definition,
                "parameters": PARAMETERS,
                "credentials": {"api_key": "sk-secret-key-1234"},
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["submit"]["headers"]["Authorization"] == "Bearer ****1234"

    def test_reads_credentials_from_a_stored_provider(self, client: TestClient, stored_provider):
        resp = _post(
            client,
            "preview-request",
            {
                "definition": custom_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": {"provider_id": stored_provider["provider_id"]},
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["submit"]["url"].startswith("https://api.example.com/")

    def test_an_uploaded_asset_becomes_a_size_summary(self, client: TestClient):
        resp = client.post(
            "/api/v1/custom-endpoints/preview-request",
            data={
                "payload": json.dumps(
                    {
                        "definition": custom_endpoint_definition(),
                        "parameters": PARAMETERS,
                        "credentials": INLINE_CREDENTIALS,
                    }
                )
            },
            files={"start_image": ("frame.png", b"x" * 1024, "image/png")},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["submit"]["body"]["image"] == "<data:image/png;base64, 1024 bytes>"


class TestComfyuiPreviewAudio:
    def test_image_workflow_refuses_an_uploaded_reference_without_a_slot(self, client: TestClient):
        response = client.post(
            "/api/v1/custom-endpoints/preview-request",
            data={
                "payload": json.dumps(
                    {
                        "definition": _comfyui_image_definition(),
                        "parameters": PARAMETERS,
                        "credentials": COMFYUI_CREDENTIALS,
                    }
                )
            },
            files={"reference_images": ("ref.png", image_bytes(), "image/png")},
        )
        assert response.status_code == 400, response.text
        assert "最多接受 0 张参考图" in response.text
        assert "#1" in response.text

    def test_audio_the_workflow_cannot_take_is_a_400(self, client: TestClient):
        resp = client.post(
            "/api/v1/custom-endpoints/preview-request",
            data={
                "payload": json.dumps(
                    {
                        "definition": comfyui_endpoint_definition(),
                        "parameters": PARAMETERS,
                        "credentials": COMFYUI_CREDENTIALS,
                    }
                )
            },
            files={"reference_audio_files": ("voice.wav", b"x", "audio/wav")},
        )

        assert resp.status_code == 400, resp.text


class TestAssetLimits:
    def test_more_files_than_the_cap_are_rejected(self, client: TestClient):
        files = [("reference_images", (f"r{i}.png", b"x", "image/png")) for i in range(17)]
        resp = client.post(
            "/api/v1/custom-endpoints/preview-request",
            data={
                "payload": json.dumps(
                    {
                        "definition": custom_endpoint_definition(),
                        "parameters": PARAMETERS,
                        "credentials": INLINE_CREDENTIALS,
                    }
                )
            },
            files=files,
        )

        assert resp.status_code == 400
        # The response body is the rendered product message (no error code is sent); asserting the limit number is present pins that the count limit was hit, not some other 400.
        assert "16" in resp.json()["detail"]

    def test_files_under_unknown_field_names_still_count(self, client: TestClient):
        """Files under a different field name have also been parsed and buffered; if they were not counted, the limit would be a decoration bypassed by changing the key."""
        files = [(f"junk_{i}", (f"r{i}.png", b"x", "image/png")) for i in range(17)]
        resp = client.post(
            "/api/v1/custom-endpoints/preview-request",
            data={
                "payload": json.dumps(
                    {
                        "definition": custom_endpoint_definition(),
                        "parameters": PARAMETERS,
                        "credentials": INLINE_CREDENTIALS,
                    }
                )
            },
            files=files,
        )

        assert resp.status_code == 400
        assert "16" in resp.json()["detail"]


class TestCheckResponse:
    def test_reports_hits_misses_and_the_mapped_status(self, client: TestClient):
        definition = custom_endpoint_definition()
        definition["poll"]["extract"]["video_url"] = ["$.data.url", "$.video_url"]

        resp = _post(
            client,
            "check-response",
            {
                "definition": definition,
                "stage": "poll",
                "response_body": {"status": "completed", "video_url": "https://cdn/v.mp4"},
            },
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "succeeded"
        video = next(field for field in body["fields"] if field["key"] == "video_url")
        assert [attempt["matched"] for attempt in video["attempts"]] == [False, True]

    def test_accepts_a_pasted_response_string(self, client: TestClient):
        resp = _post(
            client,
            "check-response",
            {"definition": custom_endpoint_definition(), "stage": "poll", "response_body": '{"status": "pending"}'},
        )

        assert resp.json()["status"] == "queued"


class TestSharedValidation:
    """An invalid definition reports the same error code set at the three test endpoints and the save API."""

    @staticmethod
    def _codes(payload: dict[str, Any]) -> set[str]:
        return {error["code"] for error in payload["diagnostic"]["errors"]}

    def test_the_same_definition_yields_the_same_codes_everywhere(self, client: TestClient):
        broken = custom_endpoint_definition()
        broken["submit"]["body"]["key"] = "{{ api_key }}"

        saved = client.post("/api/v1/custom-endpoints", json=broken)
        previewed = _post(
            client,
            "preview-request",
            {"definition": broken, "parameters": PARAMETERS, "credentials": INLINE_CREDENTIALS},
        )
        checked = _post(client, "check-response", {"definition": broken, "stage": "poll", "response_body": {}})
        tried = _post(
            client,
            "trial-runs",
            {"definition": broken, "parameters": PARAMETERS, "credentials": INLINE_CREDENTIALS},
        )

        assert [saved.status_code, previewed.status_code, checked.status_code, tried.status_code] == [422] * 4
        assert [self._codes(resp.json()) for resp in (saved, previewed, checked, tried)] == [
            {"api_key_outside_auth"}
        ] * 4

    def test_a_render_failure_reports_the_shared_diagnostic_shape(self, client: TestClient):
        definition = custom_endpoint_definition()
        definition["enum_maps"] = {"duration": {"10": 10}}

        resp = client.post(
            "/api/v1/custom-endpoints/preview-request",
            json={"definition": definition, "parameters": PARAMETERS, "credentials": INLINE_CREDENTIALS},
            headers={"Accept-Language": "en"},
        )

        assert resp.status_code == 422
        assert resp.json()["diagnostic"]["errors"][0] == {
            "path": "submit",
            "code": "enum_map_value_missing",
            "message": "enum_maps.duration has no entry for '5'",
        }


class TestTrialRuns:
    def test_unreadable_start_image_reports_the_uploaded_basename(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        with capture_http() as outbound:
            created = client.post(
                "/api/v1/custom-endpoints/trial-runs",
                data={
                    "payload": json.dumps(
                        {
                            "definition": custom_endpoint_definition(),
                            "parameters": PARAMETERS,
                            "credentials": INLINE_CREDENTIALS,
                        }
                    )
                },
                files={"start_image": ("upload/坏图.png", b"invalid png", "image/png")},
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["error_code"] == "video_start_image_unreadable"
        assert "坏图.png" in fetched["error"]
        assert "upload/" not in fetched["error"]
        assert not outbound.calls

    def test_comfyui_overflow_reports_only_the_excess_upload(self, client: TestClient, trial_runs: TrialRunManager):
        definition = _comfyui_image_definition()
        definition["workflow"]["20"] = {"class_type": "LoadImage", "inputs": {"image": "placeholder.png"}}
        definition["bindings"]["reference_images"] = [{"node": "20", "input": "image", "class_type": "LoadImage"}]
        with capture_http() as outbound:
            created = client.post(
                "/api/v1/custom-endpoints/trial-runs",
                data={
                    "payload": json.dumps(
                        {
                            "definition": definition,
                            "parameters": PARAMETERS,
                            "credentials": COMFYUI_CREDENTIALS,
                        }
                    )
                },
                files=[
                    ("reference_images", ("accepted.png", PNG_BYTES, "image/png")),
                    ("reference_images", ("excess.png", PNG_BYTES, "image/png")),
                ],
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["error_code"] == "image_reference_images_exceeded"
        assert "excess.png" in fetched["error"]
        assert "accepted.png" not in fetched["error"]
        assert not outbound.calls

    def test_runs_to_a_terminal_state_and_serves_the_artifact(self, client: TestClient, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": custom_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": INLINE_CREDENTIALS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}")
        assert fetched.json()["status"] == "succeeded"
        assert fetched.json()["request"]["url"] == "https://relay.test/v1/video/create"
        artifact = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}/artifact")
        assert artifact.status_code == 200
        assert artifact.content == b"video"

    def test_failed_run_diagnostic_is_rendered_in_the_read_request_locale(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        definition = custom_endpoint_definition()
        definition["submit"]["extract"]["task_id"] = ["$[?@.a == 1e400]"]
        with capture_http() as router:
            router.post("https://relay.test/v1/video/create").mock(return_value=httpx.Response(200, json={"a": 1}))
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": definition,
                    "parameters": PARAMETERS,
                    "credentials": INLINE_CREDENTIALS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        en = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}", headers={"Accept-Language": "en"}).json()
        vi = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}", headers={"Accept-Language": "vi"}).json()
        assert en["error"] == (
            "Endpoint response extraction failed: Could not evaluate extraction path: $[?@.a == 1e400]"
        )
        assert vi["error"] == (
            "Không thể trích xuất phản hồi endpoint: Không thể đánh giá đường dẫn trích xuất: $[?@.a == 1e400]"
        )

    def test_a_second_concurrent_run_is_refused(self, client: TestClient, trial_runs: TrialRunManager):
        with capture_http() as router:
            submits = _hold_submit(router)
            payload = {
                "definition": custom_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": INLINE_CREDENTIALS,
            }
            first = _post(client, "trial-runs", payload)
            second = _post(client, "trial-runs", payload)

            assert first.status_code == 201
            assert second.status_code == 409

            run_id = first.json()["id"]
            client.portal.call(submits.get)
            cancelled = client.post(f"/api/v1/custom-endpoints/trial-runs/{run_id}/cancel")
            assert cancelled.status_code == 204
            third = _post(client, "trial-runs", payload)
            assert third.status_code == 201
            # This one must also be stopped before leaving the http stand-in, otherwise it would hang at the gate until the event loop dies.
            third_id = third.json()["id"]
            client.portal.call(submits.get)
            assert client.post(f"/api/v1/custom-endpoints/trial-runs/{third_id}/cancel").status_code == 204

    def test_a_cancelled_run_leaves_nothing_to_read(self, client: TestClient, trial_runs: TrialRunManager):
        with capture_http() as router:
            submits = _hold_submit(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": custom_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": INLINE_CREDENTIALS,
                },
            )
            run_id = created.json()["id"]
            client.portal.call(submits.get)
            # The 204 itself is the criterion: cancellation stopped a run still in progress, not one that had already finished by itself.
            assert client.post(f"/api/v1/custom-endpoints/trial-runs/{run_id}/cancel").status_code == 204

        assert client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").status_code == 404

    def test_requires_credentials(self, client: TestClient, trial_runs: TrialRunManager):
        resp = _post(client, "trial-runs", {"definition": custom_endpoint_definition(), "parameters": PARAMETERS})

        assert resp.status_code == 400

    def test_a_definition_with_fixed_urls_runs_without_a_base_url(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        """A definition with all three URL sections hard-coded uses the API address nowhere, so the caller need not invent a fake one."""
        definition = custom_endpoint_definition()
        definition["submit"] = {**definition["submit"], "url": "https://fixed.test/v1/video/create"}
        definition["poll"] = {**definition["poll"], "url": "https://fixed.test/v1/video/fetch/{{ task_id }}"}

        with capture_http() as router, bounded_poll_clock():
            router.post("https://fixed.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://fixed.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "processing"})
            )
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": definition,
                    "parameters": PARAMETERS,
                    "credentials": {"api_key": "sk-secret-key-1234"},
                },
            )
            assert created.status_code == 201, created.text
            # Inline credentials have no provider identity, so the ledger records the host of the submit address, i.e. who actually gets paid.
            assert created.json()["provider"] == "fixed.test"
            client.post(f"/api/v1/custom-endpoints/trial-runs/{created.json()['id']}/cancel")

    def test_a_credential_free_definition_runs_without_credentials(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        """A definition with empty auth and all three URL sections hard-coded uses credentials nowhere, so it can be launched without them."""
        definition = custom_endpoint_definition(auth={})
        definition["submit"] = {**definition["submit"], "url": "https://fixed.test/v1/video/create"}
        definition["poll"] = {**definition["poll"], "url": "https://fixed.test/v1/video/fetch/{{ task_id }}"}

        with capture_http() as router, bounded_poll_clock():
            router.post("https://fixed.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://fixed.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "processing"})
            )
            created = _post(client, "trial-runs", {"definition": definition, "parameters": PARAMETERS})
            assert created.status_code == 201, created.text
            client.post(f"/api/v1/custom-endpoints/trial-runs/{created.json()['id']}/cancel")

    def test_a_model_ref_to_a_builtin_declarative_endpoint_reports_diagnostics(
        self, client: TestClient, trial_runs: TrialRunManager, stored_builtin_endpoint_model_row: dict[str, Any]
    ):
        """A definition being bundled should not make the result body miss the rendered request and per-stage extraction; it takes the same diagnostic path as ce-*."""
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/generations").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/generations/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "succeeded", "url": "https://relay.test/files/job-42.mp4"}
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))
            created = _post(
                client,
                "trial-runs",
                {
                    "model_ref": {
                        "provider_id": stored_builtin_endpoint_model_row["provider_id"],
                        "model_id": stored_builtin_endpoint_model_row["model_id"],
                    },
                    "parameters": PARAMETERS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded"
        assert fetched["request"]["url"] == "https://relay.test/v1/video/generations"
        assert fetched["extractions"]["submit"]["task_id"] == "job-42"

    def test_a_builtin_minimax_model_ref_reports_declarative_diagnostics(
        self, client: TestClient, trial_runs: TrialRunManager, stored_minimax_config: None
    ):
        """Built-in model rows use declarative assembly: the result body also gives the rendered request and per-stage extraction, without missing sections just because the definition is bundled."""
        with capture_http() as router, bounded_poll_clock():
            router.post("https://api.minimaxi.com/v2/video_generation").mock(
                return_value=httpx.Response(200, json={"task_id": "t-1"})
            )
            router.get("https://api.minimaxi.com/v2/query/video_generation/t-1").mock(
                return_value=httpx.Response(
                    200, json={"task": {"status": "succeeded", "content": {"url": "https://cdn.test/mm/h3.mp4"}}}
                )
            )
            router.get("https://cdn.test/mm/h3.mp4").mock(return_value=httpx.Response(200, content=b"video"))
            created = _post(
                client,
                "trial-runs",
                {"model_ref": {"provider_id": "minimax", "model_id": "MiniMax-H3"}, "parameters": PARAMETERS},
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert fetched["request"]["url"] == "https://api.minimaxi.com/v2/video_generation"
        # No resolution specified: the definition's defaults.resolution is rendered into the request and is also visible in the result body's rendered request.
        assert fetched["request"]["body"]["resolution"] == "768P"
        assert fetched["extractions"]["submit"]["task_id"] == "t-1"

    def test_requires_a_definition_or_a_model_ref(self, client: TestClient, trial_runs: TrialRunManager):
        resp = _post(client, "trial-runs", {"parameters": PARAMETERS, "credentials": INLINE_CREDENTIALS})

        assert resp.status_code == 400

    def test_a_model_ref_to_an_unknown_provider_is_not_found(self, client: TestClient, trial_runs: TrialRunManager):
        resp = _post(
            client,
            "trial-runs",
            {"model_ref": {"provider_id": "custom-999", "model_id": "video-x"}, "parameters": PARAMETERS},
        )

        assert resp.status_code == 404

    def test_a_model_ref_to_an_unknown_model_is_not_found(
        self, client: TestClient, trial_runs: TrialRunManager, stored_provider
    ):
        resp = _post(
            client,
            "trial-runs",
            {
                "model_ref": {"provider_id": stored_provider["provider_id"], "model_id": "no-such-model"},
                "parameters": PARAMETERS,
            },
        )

        assert resp.status_code == 404

    def test_mixed_credential_sources_are_rejected(self, client: TestClient, stored_provider):
        """When provider_id and inline fields coexist, the stored one is not silently taken: the paid target must be what the caller explicitly chose."""
        resp = _post(
            client,
            "preview-request",
            {
                "definition": custom_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": {"provider_id": stored_provider["provider_id"], "api_key": "sk-inline"},
            },
        )

        assert resp.status_code == 400

    def test_a_model_ref_run_records_the_referenced_model(
        self, client: TestClient, trial_runs: TrialRunManager, stored_model_row: dict[str, Any]
    ):
        """When parameters.model and model_ref disagree, the model row wins: the result body records the one actually executed and billed."""
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "model_ref": {
                        "provider_id": stored_model_row["provider_id"],
                        "model_id": stored_model_row["model_id"],
                    },
                    "parameters": {**PARAMETERS, "model": "some-other-model"},
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert fetched["request"]["body"]["model"] == stored_model_row["model_id"]

    def test_supplying_both_definition_and_model_ref_is_rejected(
        self, client: TestClient, trial_runs: TrialRunManager, stored_model_row: dict[str, Any]
    ):
        """When both target forms coexist, neither is silently picked: a paid request must not hit a target the caller did not choose."""
        resp = _post(
            client,
            "trial-runs",
            {
                "definition": custom_endpoint_definition(),
                "credentials": INLINE_CREDENTIALS,
                "model_ref": {
                    "provider_id": stored_model_row["provider_id"],
                    "model_id": stored_model_row["model_id"],
                },
                "parameters": PARAMETERS,
            },
        )

        assert resp.status_code == 400

    def test_a_model_ref_to_a_disabled_model_is_rejected(
        self, client: TestClient, trial_runs: TrialRunManager, stored_disabled_model_row: dict[str, Any]
    ):
        """Checking existence is not enough: a disabled row makes the assembly layer fall back to the default model, so the paid test would hit and bill another model."""
        resp = _post(
            client,
            "trial-runs",
            {
                "model_ref": {
                    "provider_id": stored_disabled_model_row["provider_id"],
                    "model_id": stored_disabled_model_row["model_id"],
                },
                "parameters": PARAMETERS,
            },
        )

        assert resp.status_code == 400

    def test_a_model_ref_without_a_provider_base_url_is_rejected(
        self, client: TestClient, trial_runs: TrialRunManager, stored_model_row_without_base_url: dict[str, Any]
    ):
        """When base_url is missing, the assembly layer only raises an untranslatable Chinese sentence, and in a background task detached from the request; the request thread rejects first."""
        resp = _post(
            client,
            "trial-runs",
            {
                "model_ref": {
                    "provider_id": stored_model_row_without_base_url["provider_id"],
                    "model_id": stored_model_row_without_base_url["model_id"],
                },
                "parameters": PARAMETERS,
            },
        )

        assert resp.status_code == 400
        assert "base_url" in resp.json()["detail"]

    def test_stored_provider_credentials_missing_the_required_api_key_are_rejected(
        self, client: TestClient, trial_runs: TrialRunManager, stored_provider_without_api_key: dict[str, Any]
    ):
        """An empty api_key read via provider_id is judged the same as a missing inline field: 400 on the request thread, never reaching the background task."""
        resp = _post(
            client,
            "trial-runs",
            {
                "definition": custom_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": {"provider_id": stored_provider_without_api_key["provider_id"]},
            },
        )

        assert resp.status_code == 400

    def test_a_model_ref_to_a_provider_without_an_api_key_is_rejected(
        self, client: TestClient, trial_runs: TrialRunManager, stored_model_row_without_api_key: dict[str, Any]
    ):
        """The definition's auth section is non-empty but the provider stored no api_key: allowing it would make a paid call with an empty auth header that is bound to be refused."""
        resp = _post(
            client,
            "trial-runs",
            {
                "model_ref": {
                    "provider_id": stored_model_row_without_api_key["provider_id"],
                    "model_id": stored_model_row_without_api_key["model_id"],
                },
                "parameters": PARAMETERS,
            },
        )

        assert resp.status_code == 400

    def test_a_builtin_model_ref_to_a_non_video_model_is_rejected(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        """If a built-in provider's text tier were allowed, it would be dispatched to the video endpoint and bill another model."""
        resp = _post(
            client,
            "trial-runs",
            {"model_ref": {"provider_id": "minimax", "model_id": "MiniMax-M3"}, "parameters": PARAMETERS},
        )

        assert resp.status_code == 400

    def test_a_builtin_model_ref_to_an_unregistered_model_is_not_found(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        """An unregistered model makes the assembly layer fall back to that provider's default video model, again billing another model."""
        resp = _post(
            client,
            "trial-runs",
            {"model_ref": {"provider_id": "minimax", "model_id": "no-such-model"}, "parameters": PARAMETERS},
        )

        assert resp.status_code == 404

    def test_a_builtin_model_ref_without_credentials_is_rejected(self, client: TestClient, trial_runs: TrialRunManager):
        """When credentials are missing, the assembly layer raises a Chinese sentence written by the backend itself, in the background task; the request thread rejects first."""
        resp = _post(
            client,
            "trial-runs",
            {"model_ref": {"provider_id": "minimax", "model_id": "MiniMax-H3"}, "parameters": PARAMETERS},
        )

        assert resp.status_code == 400

    def test_an_unknown_run_is_not_found(self, client: TestClient, trial_runs: TrialRunManager):
        assert client.get("/api/v1/custom-endpoints/trial-runs/nope").status_code == 404
        assert client.post("/api/v1/custom-endpoints/trial-runs/nope/cancel").status_code == 404

    def test_a_model_ref_runs_the_stored_row_to_a_terminal_state(
        self, client: TestClient, trial_runs: TrialRunManager, stored_model_row: dict[str, Any]
    ):
        """The model-row entry point carries a backend built by the production construction seam, not some other object that exists only in tests."""
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "model_ref": {
                        "provider_id": stored_model_row["provider_id"],
                        "model_id": stored_model_row["model_id"],
                    },
                    "parameters": PARAMETERS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert fetched["video_url"] == "https://relay.test/files/job-42.mp4"
        # The billing identity comes from the model row, rather than falling back to the base_url host as with inline definitions.
        assert (fetched["provider"], fetched["model"]) == (
            stored_model_row["provider_id"],
            stored_model_row["model_id"],
        )
        # The model row carries a custom call endpoint, which is why the result body has the rendered request and per-stage extraction sections.
        assert fetched["request"]["url"] == "https://relay.test/v1/video/create"
        assert fetched["extractions"]["submit"]["task_id"] == "job-42"

    def test_a_model_ref_run_sends_and_records_the_overridden_path(
        self, client: TestClient, trial_runs: TrialRunManager, stored_model_row_with_submit_override: dict[str, Any]
    ):
        row = stored_model_row_with_submit_override
        with capture_http() as router, bounded_poll_clock():
            submit = router.post("https://relay.test/v2/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            _mock_successful_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "model_ref": {"provider_id": row["provider_id"], "model_id": row["model_id"]},
                    "parameters": PARAMETERS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert submit.call_count == 1
        assert fetched["request"]["url"] == "https://relay.test/v2/create"


@pytest.fixture
async def stored_model_row(file_db_engine) -> dict[str, Any]:
    """A video model row attached to a custom call endpoint, referenced by the ``model_ref`` cases."""
    return await _store_model_row(file_db_engine)


@pytest.fixture
async def stored_model_row_with_submit_override(file_db_engine) -> dict[str, Any]:
    """Same as ``stored_model_row``, with the submit request path overridden to ``/v2/create``."""
    return await _store_model_row(file_db_engine, path_overrides={"submit": "/v2/create"})


async def _store_model_row(file_db_engine, *, path_overrides: dict[str, str] | None = None) -> dict[str, Any]:
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        endpoint = await CustomEndpointRepository(session).create(
            definition=custom_endpoint_definition(),
            kind="declarative",
            schema_version="1.0.0",
            media_type="video",
            display_name="示例端点",
        )
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="https://relay.test",
            api_key="sk-secret-key-1234",
            models=[
                {
                    "model_id": "video-x",
                    "display_name": "video-x",
                    "endpoint": make_endpoint_key(endpoint.id),
                    "is_enabled": True,
                    "is_default": True,
                    "path_overrides": path_overrides,
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "video-x"}


@pytest.fixture
async def stored_minimax_config(file_db_engine) -> None:
    """Credential config of the built-in minimax, referenced by the built-in direct ``model_ref`` cases."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        await ConfigService(session).set_provider_config("minimax", "api_key", "sk-minimax-key-0001")
        await session.commit()


@pytest.fixture
async def stored_provider_without_api_key(file_db_engine) -> dict[str, Any]:
    """A provider row with no stored api_key, referenced by the "credential read from DB missing a field" case."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="https://relay.test",
            api_key="",
            models=[],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id)}


@pytest.fixture
async def stored_model_row_without_api_key(file_db_engine) -> dict[str, Any]:
    """The same model row, but the provider stored no api_key: the definition's auth section is non-empty, so empty credentials cannot produce a valid request."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        endpoint = await CustomEndpointRepository(session).create(
            definition=custom_endpoint_definition(),
            kind="declarative",
            schema_version="1.0.0",
            media_type="video",
            display_name="示例端点",
        )
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="https://relay.test",
            api_key="",
            models=[
                {
                    "model_id": "video-x",
                    "display_name": "video-x",
                    "endpoint": make_endpoint_key(endpoint.id),
                    "is_enabled": True,
                    "is_default": True,
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "video-x"}


@pytest.fixture
async def stored_builtin_endpoint_model_row(file_db_engine) -> dict[str, Any]:
    """A model row attached to a built-in declarative endpoint (newapi-video): the definition is bundled and not stored in the custom_endpoint table."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="https://relay.test",
            api_key="sk-secret-key-1234",
            models=[
                {
                    "model_id": "video-nv",
                    "display_name": "video-nv",
                    "endpoint": "newapi-video",
                    "is_enabled": True,
                    "is_default": True,
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "video-nv"}


@pytest.fixture
async def stored_model_row_without_base_url(file_db_engine) -> dict[str, Any]:
    """The same model row, but the provider has no API address: the declarative endpoint's submit URL needs it."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        endpoint = await CustomEndpointRepository(session).create(
            definition=custom_endpoint_definition(),
            kind="declarative",
            schema_version="1.0.0",
            media_type="video",
            display_name="示例端点",
        )
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="",
            api_key="sk-secret-key-1234",
            models=[
                {
                    "model_id": "video-x",
                    "display_name": "video-x",
                    "endpoint": make_endpoint_key(endpoint.id),
                    "is_enabled": True,
                    "is_default": True,
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "video-x"}


@pytest.fixture
async def stored_disabled_model_row(file_db_engine) -> dict[str, Any]:
    """A disabled video model row, referenced by the rejection cases."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        endpoint = await CustomEndpointRepository(session).create(
            definition=custom_endpoint_definition(),
            kind="declarative",
            schema_version="1.0.0",
            media_type="video",
            display_name="示例端点",
        )
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="https://relay.test",
            api_key="sk-secret-key-1234",
            models=[
                {
                    "model_id": "video-x",
                    "display_name": "video-x",
                    "endpoint": make_endpoint_key(endpoint.id),
                    "is_enabled": False,
                    "is_default": False,
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "video-x"}


class TestComfyuiEndpoints:
    """Dispatch of ComfyUI endpoints at the three entry points: preview yes, test connection yes, validate response returns structured not-supported."""

    def test_checking_a_response_is_refused_as_unsupported(self, client: TestClient):
        resp = _post(
            client,
            "check-response",
            {"definition": comfyui_endpoint_definition(), "stage": "poll", "response_body": {}},
        )

        assert resp.status_code == 400
        assert "comfyui" in resp.json()["detail"]

    def test_previewing_returns_the_prompt_body_and_the_conversions(self, client: TestClient):
        resp = _post(
            client,
            "preview-request",
            {
                "definition": comfyui_endpoint_definition(),
                "parameters": {**PARAMETERS, "resolution": "720p"},
                "credentials": COMFYUI_CREDENTIALS,
            },
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["submit"]["url"] == "https://comfy.test/prompt"
        assert body["submit"]["body"]["prompt"]["6"]["inputs"]["text"] == "纸船顺流而下"
        assert body["conversions"]["width"] == 720
        assert body["result"] is None

    def test_previewing_a_declarative_endpoint_has_nothing_to_convert(self, client: TestClient):
        resp = _post(
            client,
            "preview-request",
            {
                "definition": custom_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": INLINE_CREDENTIALS,
            },
        )

        assert resp.json()["conversions"] is None

    def test_an_empty_api_key_is_enough_to_preview(self, client: TestClient):
        """ComfyUI natively has no auth: a definition without an ``auth`` section must not be stopped at "please enter an API Key first"."""
        resp = _post(
            client,
            "preview-request",
            {
                "definition": comfyui_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": COMFYUI_CREDENTIALS,
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["submit"]["headers"] == {}

    def test_a_workflow_that_cannot_be_edited_down_is_refused_with_its_failure_text(self, client: TestClient):
        """The image-editing cascade reaches the output node: the definition is not wrong, but this definition with this set of inputs cannot render a request."""
        # Three slots, the last two merge into one path connected directly to the output node: when only one image is uploaded that whole path is removed, and the cascade hits the output node.
        definition = comfyui_endpoint_definition()
        workflow = definition["workflow"]
        workflow["20"] = {"class_type": "LoadImage", "inputs": {"image": "a.png"}}
        workflow["21"] = {"class_type": "LoadImage", "inputs": {"image": "b.png"}}
        workflow["23"] = {"class_type": "LoadImage", "inputs": {"image": "c.png"}}
        workflow["22"] = {"class_type": "ImageBatch", "inputs": {"image1": ["21", 0], "image2": ["23", 0]}}
        workflow["30"] = {
            "class_type": "WanVaceToVideo",
            "inputs": {"positive": ["6", 0], "reference_image": ["20", 0]},
        }
        workflow["3"]["inputs"]["latent_image"] = ["30", 0]
        workflow["9"]["inputs"]["images"] = ["22", 0]
        definition["bindings"]["reference_images"] = [
            {
                "node": "20",
                "input": "image",
                "class_type": "LoadImage",
                "consumer": {"node": "30", "input": "reference_image", "class_type": "WanVaceToVideo"},
            },
            {
                "node": "21",
                "input": "image",
                "class_type": "LoadImage",
                "consumer": {"node": "22", "input": "image1", "class_type": "ImageBatch"},
            },
            {
                "node": "23",
                "input": "image",
                "class_type": "LoadImage",
                "consumer": {"node": "22", "input": "image2", "class_type": "ImageBatch"},
            },
        ]

        resp = client.post(
            "/api/v1/custom-endpoints/preview-request",
            data={
                "payload": json.dumps(
                    {"definition": definition, "parameters": PARAMETERS, "credentials": COMFYUI_CREDENTIALS}
                )
            },
            files={"reference_images": ("ref.png", b"x" * 16, "image/png")},
        )

        assert resp.status_code == 400
        assert "无法改图" in resp.json()["detail"]

    def test_a_trial_run_reports_the_prompt_id_stages_and_artifact(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_comfyui_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": comfyui_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": COMFYUI_CREDENTIALS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert fetched["error_code"] is None
        assert fetched["error_action"] is None
        assert fetched["provider_job_id"] == "p-1"
        assert fetched["stages"] == {"submit": "done", "poll": "done", "result": "done", "artifact": "done"}
        # The seed and asset reference names of the actually sent workflow are only fixed at submit time, so the result body does not show a preview just to fill space.
        assert fetched["request"] is None
        assert fetched["extractions"] == {}
        artifact = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}/artifact")
        assert artifact.content == MP4_BYTES
        assert artifact.headers["content-type"] == "video/mp4"

    def test_the_queue_shows_a_readable_name_for_a_trial_run(self, client: TestClient, trial_runs: TrialRunManager):
        """In the ComfyUI queue they run manually, users need to recognize which job is the "test connection" they just clicked."""
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_comfyui_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": comfyui_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": COMFYUI_CREDENTIALS,
                },
            )
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)
            submitted = json.loads(
                next(call.request for call in router.calls if call.request.url.path == "/prompt").content
            )

        assert submitted["client_id"].startswith("arcreel-endpoint-test-")

    def test_a_refused_workflow_comes_back_as_a_localised_failure_code(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        with capture_http() as router, bounded_poll_clock():
            router.post("https://comfy.test/prompt").mock(
                return_value=httpx.Response(
                    400,
                    json={"node_errors": {"3": {"class_type": "KSampler", "errors": [{"message": "value too large"}]}}},
                )
            )
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": comfyui_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": COMFYUI_CREDENTIALS,
                },
            )
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "failed"
        assert "KSampler: value too large" in fetched["error"]
        # The message varies with Accept-Language, the code does not: the read side branches on the code for "what kind of failure is this and what to do".
        assert fetched["error_code"] == "comfyui_node_errors"
        # The action comes from the same lookup table as project-page generation failures, not a sentence written here: three of ComfyUI's eight codes point to retrying.
        assert fetched["error_action"] == "configure_provider"
        assert fetched["provider_job_id"] is None
        assert fetched["stages"]["submit"] == "done"

    def test_a_lost_job_points_at_retrying_rather_than_at_the_provider_settings(
        self, client: TestClient, trial_runs: TrialRunManager
    ):
        """A transient failure and a configuration error must say different things on the card; the action is decided by the failure code itself."""
        with capture_http() as router, bounded_poll_clock():
            router.post("https://comfy.test/prompt").mock(return_value=httpx.Response(200, json={"prompt_id": "p-1"}))
            # The job is in neither the queue nor the history: ComfyUI most likely restarted, and a retry will work.
            router.get("https://comfy.test/queue").mock(
                return_value=httpx.Response(200, json={"queue_running": [], "queue_pending": []})
            )
            router.get("https://comfy.test/history/p-1").mock(return_value=httpx.Response(200, json={}))
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": comfyui_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": COMFYUI_CREDENTIALS,
                },
            )
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "failed"
        assert fetched["error_code"] == "comfyui_job_lost"
        assert fetched["error_action"] == "retry"

    def test_a_trial_run_needs_the_service_address(self, client: TestClient, trial_runs: TrialRunManager):
        """ComfyUI's routes are all under the service address root; the definition does not contain a single absolute address."""
        resp = _post(
            client,
            "trial-runs",
            {
                "definition": comfyui_endpoint_definition(),
                "parameters": PARAMETERS,
                "credentials": {"base_url": "", "api_key": ""},
            },
        )

        assert resp.status_code == 400

    def test_giving_up_stops_the_remote_job(self, client: TestClient, trial_runs: TrialRunManager):
        """While the remote is still running it still occupies the user's GPU, and nobody wants this job's artifact anymore."""
        assert client.portal is not None
        with capture_http() as router:
            polling = _mock_comfyui_run_stuck_in_polling(router)
            job_cancel = router.post("https://comfy.test/api/jobs/p-1/cancel").mock(
                return_value=httpx.Response(200, json={})
            )
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": comfyui_endpoint_definition(),
                    "parameters": PARAMETERS,
                    "credentials": COMFYUI_CREDENTIALS,
                },
            )
            run_id = created.json()["id"]
            client.portal.call(polling.wait)

            assert client.post(f"/api/v1/custom-endpoints/trial-runs/{run_id}/cancel").status_code == 204

        assert job_cancel.called

    def test_an_image_endpoint_can_still_be_previewed(self, client: TestClient):
        """Previewing a request is independent of media type: for endpoints that cannot run test connection, you still need to see what they would send."""
        resp = _post(
            client,
            "preview-request",
            {
                "definition": _comfyui_image_definition(),
                "parameters": PARAMETERS,
                "credentials": COMFYUI_CREDENTIALS,
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["submit"]["url"] == "https://comfy.test/prompt"

    def test_an_image_endpoint_runs_a_trial_run_and_serves_the_image(
        self, client: TestClient, trial_runs: TrialRunManager, file_db_engine
    ):
        """Image endpoints run the same test connection: all four status points are present, and the artifact is served with the image's MIME type."""
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_comfyui_image_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "definition": _comfyui_image_definition(),
                    "parameters": PARAMETERS,
                    "credentials": COMFYUI_CREDENTIALS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert fetched["media_type"] == "image"
        assert fetched["stages"] == {"submit": "done", "poll": "done", "result": "done", "artifact": "done"}
        # The image dimension has no duration: recording seconds would show a nonexistent duration on the usage page.
        assert fetched["duration_seconds"] is None
        artifact = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}/artifact")
        assert artifact.content == PNG_BYTES
        assert artifact.headers["content-type"] == "image/png"
        # This ledger row records the call actually sent: the image request shape has no duration or audio track dimensions.
        assert client.portal is not None
        row = client.portal.call(_only_api_call, async_sessionmaker(file_db_engine, expire_on_commit=False))
        assert (row.call_type, row.duration_seconds, row.generate_audio) == ("image", None, False)

    def test_an_image_model_row_with_a_reference_image_passes_the_capability_gate(
        self, client: TestClient, trial_runs: TrialRunManager, stored_comfyui_image_model_row: dict[str, Any]
    ):
        """The model-row entry point runs the image capability gate: an image-to-image endpoint with a reference image must not be judged by the video gate as not supporting reference images."""
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_comfyui_image_run(router)
            router.post("https://comfy.test/upload/image").mock(
                return_value=httpx.Response(200, json={"name": "ref.png", "subfolder": "arcreel"})
            )
            created = client.post(
                "/api/v1/custom-endpoints/trial-runs",
                data={
                    "payload": json.dumps(
                        {
                            "model_ref": {
                                "provider_id": stored_comfyui_image_model_row["provider_id"],
                                "model_id": stored_comfyui_image_model_row["model_id"],
                            },
                            "parameters": PARAMETERS,
                        }
                    )
                },
                files={"reference_images": ("ref.png", image_bytes(), "image/png")},
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "succeeded", fetched["error"]
        assert fetched["media_type"] == "image"

    def test_an_image_model_row_without_its_required_reference_image_is_rejected_in_words(
        self, client: TestClient, trial_runs: TrialRunManager, stored_comfyui_image_model_row: dict[str, Any]
    ):
        """When an image-to-image endpoint receives no reference image it is refused by the image gate, with a localized capability reason, not a string of failure codes."""
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_comfyui_image_run(router)
            created = _post(
                client,
                "trial-runs",
                {
                    "model_ref": {
                        "provider_id": stored_comfyui_image_model_row["provider_id"],
                        "model_id": stored_comfyui_image_model_row["model_id"],
                    },
                    "parameters": PARAMETERS,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            _drain(client, trial_runs, run_id)

        fetched = client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()
        assert fetched["status"] == "failed"
        assert fetched["error_code"] == "image_capability_missing_t2i"
        assert "不支持文生图" in fetched["error"]
        assert router.calls.call_count == 0


@pytest.fixture
async def stored_comfyui_image_model_row(file_db_engine) -> dict[str, Any]:
    """An image model row attached to a ComfyUI image-to-image endpoint, referenced by the image ``model_ref`` cases."""
    definition = _comfyui_image_definition()
    definition["workflow"]["20"] = {"class_type": "LoadImage", "inputs": {"image": "draft.png"}}
    definition["bindings"]["reference_images"] = [{"node": "20", "input": "image", "class_type": "LoadImage"}]
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        endpoint = await CustomEndpointRepository(session).create(
            definition=definition,
            kind="comfyui",
            schema_version="1.0.0",
            media_type="image",
            display_name="示例图像 workflow",
        )
        provider = await CustomProviderRepository(session).create_provider(
            display_name="本地 ComfyUI",
            discovery_format="openai",
            base_url="https://comfy.test",
            api_key="sk-secret-key-1234",
            models=[
                {
                    "model_id": "flux-workflow",
                    "display_name": "flux-workflow",
                    "endpoint": make_endpoint_key(endpoint.id),
                    "is_enabled": True,
                    "is_default": True,
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "flux-workflow"}


@pytest.fixture
async def stored_gemini_image_model_row(file_db_factory) -> dict[str, str]:
    async with file_db_factory() as session:
        provider = await CustomProviderRepository(session).create_provider(
            display_name="Gemini relay",
            discovery_format="openai",
            base_url="https://relay.test",
            api_key="trial-key",
            models=[
                {
                    "model_id": "gemini-3.1-flash-image",
                    "display_name": "Gemini Flash Image",
                    "endpoint": "gemini-image",
                    "is_enabled": True,
                    "is_default": True,
                    "path_overrides": {"generate": "/gemini/trial"},
                }
            ],
        )
        await session.commit()
        return {"provider_id": make_provider_id(provider.id), "model_id": "gemini-3.1-flash-image"}


def test_gemini_trial_run_sends_a_gif_reference_as_png(
    client: TestClient, trial_runs: TrialRunManager, stored_gemini_image_model_row: dict[str, str]
):
    with capture_http() as router:
        image = {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG_BYTES).decode()}}
        submitted = router.post("https://relay.test/gemini/trial").mock(
            return_value=httpx.Response(200, json={"candidates": [{"content": {"parts": [image]}}]})
        )
        created = client.post(
            "/api/v1/custom-endpoints/trial-runs",
            data={"payload": json.dumps({"model_ref": stored_gemini_image_model_row, "parameters": PARAMETERS})},
            files={"reference_images": ("ref.gif", image_bytes(127, fmt="GIF"), "image/gif")},
        )
        assert created.status_code == 201, created.text
        run_id = created.json()["id"]
        _drain(client, trial_runs, run_id)

    parts = request_json(only_request(submitted))["contents"][0]["parts"]
    reference = parts[0]["inlineData"]
    assert reference["mime_type"] == "image/png"
    with Image.open(BytesIO(base64.b64decode(reference["data"]))) as sent:
        assert sent.format == "PNG"
        assert sent.convert("RGB").getpixel((0, 0)) == (127, 0, 0)
    assert client.get(f"/api/v1/custom-endpoints/trial-runs/{run_id}").json()["status"] == "succeeded"


@pytest.fixture
async def stored_provider(file_db_engine) -> dict[str, Any]:
    """A custom provider row, referenced by the "credential read from DB" cases."""
    session_factory = async_sessionmaker(file_db_engine, expire_on_commit=False)
    async with session_factory() as session:
        provider = await CustomProviderRepository(session).create_provider(
            display_name="中转站",
            discovery_format="openai",
            base_url="https://api.example.com",
            api_key="sk-stored-key-9876",
            models=[],
        )
        await session.commit()
        return {"id": provider.id, "provider_id": make_provider_id(provider.id)}


async def _only_api_call(session_factory: async_sessionmaker) -> ApiCall:
    """The one and only ledger record this run wrote."""
    async with session_factory() as session:
        rows = (await session.execute(select(ApiCall))).scalars().all()
    assert len(rows) == 1
    return rows[0]


def _drain(client: TestClient, trial_runs: TrialRunManager, run_id: str) -> None:
    """Wait for the background run to reach a terminal state.

    ``TestClient`` runs the app on an event loop in another thread; via its portal, ``await manager.wait()`` runs in that loop,
    synchronizing on the event rather than polling the wall clock.
    """
    assert client.portal is not None
    run = client.portal.call(trial_runs.wait, run_id)
    assert run is not None
    assert run.status.value in ("succeeded", "failed")
