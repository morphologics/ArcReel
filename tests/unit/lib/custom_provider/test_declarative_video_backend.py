from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import ClassVar

import httpx
import pytest

from arcreel_market_core.endpoint_definition import validate_definition
from arcreel_market_core.video_backend_contract import (
    ProviderJobStatus,
    ProviderResponseStage,
    ResumeExpiredError,
    VideoCapabilityError,
    VideoGenerationRequest,
)
from lib.backends.artifact_download_guard import ArtifactDestinationRejectedError
from lib.backends.backend_runtime import VIDEO_POLL_MAX_CONSECUTIVE_FAILURES
from lib.backends.http_status_errors import ProviderRejectedError
from lib.custom_provider.declarative_backend import (
    DeclarativeRuntimeError,
    DeclarativeVideoBackend,
    extract_duration,
    extract_provider_state,
)
from lib.db.repositories.usage_repo import MAX_BILLED_DURATION_SECONDS
from lib.generation.task_failure_encoding import encode_task_failure_message
from tests.factories import custom_endpoint_definition, image_bytes
from tests.fakes import bounded_poll_clock
from tests.http_capture import capture_http, request_json


def _definition() -> dict:
    definition = custom_endpoint_definition()
    definition["poll"]["extract"]["usage"] = {"duration_seconds": {"paths": ["$.usage.duration"], "accept": "scalar"}}
    assert validate_definition(definition).valid
    return definition


def _request(tmp_path: Path, **overrides) -> VideoGenerationRequest:
    values = {
        "prompt": "paper boat on a river",
        "output_path": tmp_path / "out.mp4",
        "aspect_ratio": "16:9",
        "duration_seconds": 5,
        "resolution": "720p",
    }
    values.update(overrides)
    return VideoGenerationRequest(**values)


class TestDeclarativeVideoBackend:
    async def test_definition_drives_submit_poll_download_and_usage(self, tmp_path: Path):
        with capture_http() as router, bounded_poll_clock():
            submit = router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            poll = router.get("https://relay.test/v1/video/fetch/job-42").mock(
                side_effect=[
                    httpx.Response(200, json={"status": "processing"}),
                    httpx.Response(
                        200,
                        json={
                            "status": "completed",
                            "video_url": "https://relay.test/files/job-42.mp4",
                            "usage": {"duration": 7.5},
                        },
                    ),
                ]
            )
            download = router.get("https://relay.test/files/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            result = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert result.video_path.read_bytes() == b"video"
        assert result.video_uri == "https://relay.test/files/job-42.mp4"
        assert result.task_id == "job-42"
        assert result.duration_seconds == 8
        assert poll.call_count == 2
        assert request_json(submit.calls.last.request) == {
            "model": "video-x",
            "prompt": "paper boat on a river",
            "duration": 5,
        }
        assert submit.calls.last.request.headers["Authorization"] == "Bearer secret"
        assert download.calls.last.request.headers["Authorization"] == "Bearer secret"

    async def test_cross_origin_artifact_is_downloaded_without_credentials(self, tmp_path: Path):
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://cdn.example/signed/job-42.mp4?sig=abc"},
                )
            )
            download = router.get("https://cdn.example/signed/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).generate(_request(tmp_path))

        request = download.calls.last.request
        assert "Authorization" not in request.headers
        # The query of a signed URL is part of the signature; appending the auth section's query credentials
        # would break it.
        assert request.url.query == b"sig=abc"

    async def test_artifact_on_the_fixed_submit_host_gets_credentials(self, tmp_path: Path):
        """The trust set comes from the rendered request origins: when submit hard-codes an absolute URL,
        artifacts on the submit host are still downloaded with credentials.
        """
        definition = _definition()
        definition["submit"] = {**definition["submit"], "url": "https://submit.test/v1/video/create"}
        definition["poll"] = {**definition["poll"], "url": "https://poll.test/v1/video/fetch/{{ task_id }}"}
        with capture_http() as router, bounded_poll_clock():
            router.post("https://submit.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://poll.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://submit.test/files/job-42.mp4"}
                )
            )
            download = router.get("https://submit.test/files/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert download.calls.last.request.headers["Authorization"] == "Bearer secret"

    async def test_an_unused_configured_base_origin_is_not_trusted_for_artifacts(self, tmp_path: Path):
        """A configured base_url origin that is never requested does not enter the trust set: artifacts on
        that origin are downloaded with a bare request.
        """
        definition = _definition()
        definition["submit"] = {**definition["submit"], "url": "https://submit.test/v1/video/create"}
        definition["poll"] = {**definition["poll"], "url": "https://submit.test/v1/video/fetch/{{ task_id }}"}
        with capture_http() as router, bounded_poll_clock():
            router.post("https://submit.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://submit.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://unused.test/files/job-42.mp4"}
                )
            )
            download = router.get("https://unused.test/files/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://unused.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert "Authorization" not in download.calls.last.request.headers

    async def test_redirect_to_another_origin_drops_custom_auth_headers(self, tmp_path: Path):
        """When a same-origin artifact URL redirects to a CDN, credentials under custom header names must
        not follow either.

        httpx only strips Authorization across origins, while the auth section may use any header name.
        """
        definition = _definition()
        definition["auth"] = {"headers": {"X-API-Key": "{{ api_key }}"}}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            origin = router.get("https://relay.test/files/job-42.mp4").mock(
                return_value=httpx.Response(302, headers={"location": "https://cdn.example/signed/job-42.mp4"})
            )
            cdn = router.get("https://cdn.example/signed/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert origin.calls.last.request.headers["X-API-Key"] == "secret"
        assert "X-API-Key" not in cdn.calls.last.request.headers

    async def test_submit_redirect_to_another_origin_drops_custom_auth_headers(self, tmp_path: Path):
        """Submit / poll / second fetch also carry the auth section; credentials must not follow a
        cross-origin redirect.
        """
        definition = _definition()
        definition["auth"] = {"headers": {"X-API-Key": "{{ api_key }}"}}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            submit = router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(307, headers={"location": "https://elsewhere.test/v1/video/create"})
            )
            moved = router.post("https://elsewhere.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert submit.calls.last.request.headers["X-API-Key"] == "secret"
        assert "X-API-Key" not in moved.calls.last.request.headers

    async def test_submit_302_does_not_replay_the_creation_payload(self, tmp_path: Path):
        """After a 302, follow with GET and drop the body: replaying the creation request as-is would create
        another paid task at the redirect target.
        """
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(302, headers={"location": "https://relay.test/v1/video/created"})
            )
            replayed = router.post("https://relay.test/v1/video/created")
            followed = router.get("https://relay.test/v1/video/created").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert replayed.call_count == 0
        assert followed.call_count == 1
        assert followed.calls.last.request.read() == b""

    async def test_poll_on_another_host_keeps_credentials_but_scopes_them_there(self, tmp_path: Path):
        """A definition may put the poll endpoint on a host other than base_url: credentials are scoped by
        each request's own origin.
        """
        definition = _definition()
        definition["auth"] = {"headers": {"X-API-Key": "{{ api_key }}"}}
        definition["poll"]["url"] = "https://status.test/v1/video/fetch/{{ task_id }}"
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            poll = router.get("https://status.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(302, headers={"location": "https://elsewhere.test/fetch/job-42"})
            )
            moved = router.get("https://elsewhere.test/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        # The host the definition names gets the credentials; a third-party host the server redirects to does
        # not.
        assert poll.calls.last.request.headers["X-API-Key"] == "secret"
        assert "X-API-Key" not in moved.calls.last.request.headers

    async def test_same_origin_redirect_keeps_query_credentials(self, tmp_path: Path):
        """Credentials passed in the query must be added back on a same-origin follow-up redirect: Location
        replaces the whole query string.

        A single `/fetch/job-42` -> `/fetch/job-42/` normalization redirect is enough to lose api_key.
        """
        definition = _definition()
        definition["auth"] = {"query": {"key": "{{ api_key }}"}}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(302, headers={"location": "/v1/video/fetch/job-42/"})
            )
            followed = router.get("https://relay.test/v1/video/fetch/job-42/").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert followed.calls.last.request.url.params["key"] == "secret"

    async def test_same_origin_redirect_keeps_the_location_query_too(self, tmp_path: Path):
        """Credentials are merged into the query string Location already carries, not replacing it
        wholesale.
        """
        definition = _definition()
        definition["auth"] = {"query": {"key": "{{ api_key }}"}}

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(302, headers={"location": "/v1/video/fetch/job-42/?region=us"})
            )
            followed = router.get("https://relay.test/v1/video/fetch/job-42/").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        params = followed.calls.last.request.url.params
        assert params["key"] == "secret"
        assert params["region"] == "us"

    async def test_artifact_on_the_poll_host_gets_credentials(self, tmp_path: Path):
        """A definition may put endpoints on other hosts, and artifact URLs often come from that host.

        Judging same-origin by base_url alone would make such downloads bare requests that fail auth.
        """
        definition = _definition()
        definition["poll"]["url"] = "https://status.test/v1/video/fetch/{{ task_id }}"
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://status.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://status.test/files/job-42.mp4"},
                )
            )
            download = router.get("https://status.test/files/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert download.calls.last.request.headers["Authorization"] == "Bearer secret"

    async def test_redirect_target_does_not_become_a_trusted_artifact_origin(self, tmp_path: Path):
        """After polling is redirected cross-origin, the destination host does not count as a "visited
        trusted origin".

        Credentials were already stripped on that hop; treating the destination as trusted would let the
        artifact download hand the key to a third-party host that was never verified.
        """
        definition = _definition()
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(302, headers={"location": "https://evil.test/fetch/job-42"})
            )
            router.get("https://evil.test/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://evil.test/files/job-42.mp4"},
                )
            )
            download = router.get("https://evil.test/files/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert "Authorization" not in download.calls.last.request.headers

    async def test_cross_origin_redirect_drops_query_credentials(self, tmp_path: Path):
        definition = _definition()
        definition["auth"] = {"query": {"key": "{{ api_key }}"}}

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(302, headers={"location": "https://elsewhere.test/fetch/job-42"})
            )
            moved = router.get("https://elsewhere.test/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert "key" not in moved.calls.last.request.url.params

    async def test_same_origin_redirect_keeps_credentials(self, tmp_path: Path):
        definition = _definition()
        definition["auth"] = {"headers": {"X-API-Key": "{{ api_key }}"}}

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(
                return_value=httpx.Response(302, headers={"location": "/files/job-42-v2.mp4"})
            )
            final = router.get("https://relay.test/files/job-42-v2.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert final.calls.last.request.headers["X-API-Key"] == "secret"

    async def test_succeeded_without_video_prefers_extracted_error(self, tmp_path: Path):
        with capture_http() as router:
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "completed", "error": "moderated"})
            )

            with pytest.raises(DeclarativeRuntimeError, match="moderated") as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert caught.value.code == "declarative_response_extract_failed"

    async def test_resume_404_expires_without_submit(self, tmp_path: Path):
        with capture_http() as router:
            submit = router.post("https://relay.test/v1/video/create")
            poll = router.get("https://relay.test/v1/video/fetch/job-old").mock(
                return_value=httpx.Response(404, json={"error": "gone"})
            )

            with pytest.raises(ResumeExpiredError):
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).resume_video("job-old", _request(tmp_path))

        assert submit.call_count == 0
        assert poll.call_count == 1

    async def test_download_retries_403_and_404_without_resubmitting(self, tmp_path: Path):
        with capture_http() as router, bounded_poll_clock():
            submit = router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            download = router.get("https://relay.test/files/job-42.mp4").mock(
                side_effect=[
                    httpx.Response(403, json={"error": "not ready"}),
                    httpx.Response(404, json={"error": "propagating"}),
                    httpx.Response(200, content=b"video"),
                ]
            )

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert submit.call_count == 1
        assert download.call_count == 3

    async def test_failed_submit_body_is_recorded(self, tmp_path: Path):
        recorded: list[tuple[str, object]] = []

        async def record(stage: ProviderResponseStage, body: object) -> None:
            recorded.append((stage, body))

        with capture_http() as router:
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(400, json={"error": "bad prompt"})
            )
            with pytest.raises(httpx.HTTPStatusError):
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path, on_provider_response=record))

        assert recorded == [("submit", {"error": "bad prompt"})]

    async def test_rejected_submit_carries_the_provider_reason(self, tmp_path: Path):
        """The declarative backend reuses submit_post, so the summarized rejection reason of an upstream 4xx
        is attached to the exception as well.
        """
        with capture_http() as router:
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(
                    400, json={"error": {"code": "PromptRejected", "message": "prompt violates the policy"}}
                )
            )
            with pytest.raises(ProviderRejectedError) as excinfo:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert excinfo.value.provider_reason == "PromptRejected: prompt violates the policy"
        stored = encode_task_failure_message(excinfo.value)
        assert json.loads(stored.split("] ", 1)[1]) == {
            "provider_reason": "PromptRejected: prompt violates the policy",
            "status": 400,
        }

    async def test_artifact_on_a_link_local_address_is_not_fetched(self, tmp_path: Path):
        artifact_url = "http://169.254.169.254/latest/job-42.mp4"
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "completed", "video_url": artifact_url})
            )
            download = router.get(artifact_url).mock(return_value=httpx.Response(200, content=b"video"))

            # A non-compliant destination is a deterministic outcome, so it does not become the retryable
            # download failure artifact_download_failed
            with pytest.raises(ArtifactDestinationRejectedError):
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert download.call_count == 0

    async def test_result_fetch_redirected_to_link_local_is_not_downgraded_to_download_failure(self, tmp_path: Path):
        definition = _definition()
        definition["poll"]["extract"] = {"status": ["$.status"], "result_id": ["$.result_id"]}
        definition["result"] = {
            "method": "GET",
            "url": "{{ base_url }}/v1/video/result/{{ result_id }}",
            "extract": {"video_url": ["$.video_url"]},
        }

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "completed", "result_id": "r-9"})
            )
            result = router.get("https://relay.test/v1/video/result/r-9").mock(
                return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/"})
            )
            target = router.get("http://169.254.169.254/latest/").mock(return_value=httpx.Response(200, json={}))

            with pytest.raises(ArtifactDestinationRejectedError):
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert result.call_count == 1
        assert target.call_count == 0

    async def test_download_exhausts_shared_ten_failure_budget(self, tmp_path: Path):
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            download = router.get("https://relay.test/files/job-42.mp4").mock(
                return_value=httpx.Response(403, json={"error": "not ready"})
            )

            with pytest.raises(DeclarativeRuntimeError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert caught.value.code == "artifact_download_failed"
        assert download.call_count == 10

    async def test_resume_success_polls_and_downloads_without_submit(self, tmp_path: Path):
        with capture_http() as router:
            submit = router.post("https://relay.test/v1/video/create")
            router.get("https://relay.test/v1/video/fetch/job-old").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-old.mp4"},
                )
            )
            router.get("https://relay.test/files/job-old.mp4").mock(
                return_value=httpx.Response(200, content=b"resumed")
            )

            result = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).resume_video("job-old", _request(tmp_path))

        assert submit.call_count == 0
        assert result.video_path.read_bytes() == b"resumed"

    async def test_submitted_base_url_is_replayed_on_resume(self, tmp_path: Path):
        """The user changed the provider domain mid-flight: resume still polls the domain used at submit,
        instead of misjudging the old task as expired.
        """
        with capture_http() as router:
            old_host = router.get("https://old.relay.test/v1/video/fetch/job-old").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://old.relay.test/files/job-old.mp4"},
                )
            )
            new_host = router.get("https://new.relay.test/v1/video/fetch/job-old")
            download = router.get("https://old.relay.test/files/job-old.mp4").mock(
                return_value=httpx.Response(200, content=b"resumed")
            )

            result = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://new.relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).resume_video("job-old", _request(tmp_path, submitted_base_url="https://old.relay.test"))

        assert old_host.call_count == 1
        assert new_host.call_count == 0
        assert result.video_path.read_bytes() == b"resumed"
        assert download.calls.last.request.headers["Authorization"] == "Bearer secret"

    async def test_submit_persists_the_base_url_it_used(self, tmp_path: Path):
        from tests.fakes import captured_provider_job_ids

        with capture_http() as router, bounded_poll_clock(), captured_provider_job_ids() as persisted:
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"v"))

            await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
            ).generate(_request(tmp_path, task_id="task-1"))

        assert persisted[-1]["base_url"] == "https://relay.test"

    async def test_path_overrides_replace_submit_and_poll_paths(self, tmp_path: Path):
        """The two overridden requests are each sent on their override path, relative to the raw base_url
        without stripping the version segment; download URLs taken from the response are not affected.
        """
        with capture_http() as router, bounded_poll_clock():
            submit = router.post("https://relay.test/api/v1/v2/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            poll = router.get("https://relay.test/api/v1/v2/tasks/job-42", params={"model": "video-x"}).mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
                )
            )
            download = router.get("https://relay.test/files/job-42.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            result = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test/api/v1/",
                model="video-x",
                definition=_definition(),
                provider="custom-1",
                path_overrides={"submit": "/v2/create", "poll": "/v2/tasks/{{ task_id }}?model={{ model }}"},
            ).generate(_request(tmp_path))

        assert submit.call_count == 1
        assert poll.call_count == 1
        assert result.video_path.read_bytes() == b"video"
        assert download.calls.last.request.headers["Authorization"] == "Bearer secret"

    async def test_resume_replays_the_submitted_base_url_for_overridden_and_default_paths(self, tmp_path: Path):
        """Resume replays the raw domain used at submit: overridden polling is relative to the raw value,
        and fetching without an override still uses the normalized domain.
        """
        definition = _definition()
        definition["poll"]["extract"] = {"status": ["$.status"], "result_id": ["$.result_id"]}
        definition["result"] = {
            "method": "GET",
            "url": "{{ base_url }}/v1/video/result/{{ result_id }}",
            "extract": {"video_url": ["$.video_url"]},
        }
        assert validate_definition(definition).valid

        with capture_http() as router:
            poll = router.get("https://old.relay.test/api/v1/v2/tasks/job-old").mock(
                return_value=httpx.Response(200, json={"status": "completed", "result_id": "r-9"})
            )
            result = router.get("https://old.relay.test/api/v1/video/result/r-9").mock(
                return_value=httpx.Response(200, json={"video_url": "https://old.relay.test/files/job-old.mp4"})
            )
            router.get("https://old.relay.test/files/job-old.mp4").mock(
                return_value=httpx.Response(200, content=b"resumed")
            )

            outcome = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://new.relay.test/api/v1",
                model="video-x",
                definition=definition,
                provider="custom-1",
                path_overrides={"poll": "/v2/tasks/{{ task_id }}"},
            ).resume_video("job-old", _request(tmp_path, submitted_base_url="https://old.relay.test/api/v1"))

        assert poll.call_count == 1
        assert result.call_count == 1
        assert outcome.video_path.read_bytes() == b"resumed"

    async def test_unreadable_input_asset_fails_with_the_stable_code(self, tmp_path: Path):
        """When an asset disappears between task preparation and execution, a stable error code must be
        recorded, not bare OSError text with no translation.
        """
        with capture_http() as router:
            submit = router.post("https://relay.test/v1/video/create")

            with pytest.raises(VideoCapabilityError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path, start_image=tmp_path / "vanished.png"))

        assert caught.value.code == "video_start_image_unreadable"
        assert submit.call_count == 0

    async def test_template_failure_keeps_its_detail_locale_neutral(self, tmp_path: Path):
        definition = _definition()
        definition["enum_maps"] = {"duration": {"10": 10}}

        with capture_http() as router:
            submit = router.post("https://relay.test/v1/video/create")
            with pytest.raises(DeclarativeRuntimeError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert caught.value.params["detail"] == {
            "key": "val_ce_enum_map_value_missing",
            "params": {"name": "duration", "value": "5"},
        }
        assert str(caught.value) == "enum_maps.duration 缺少 '5' 的映射"
        assert submit.call_count == 0

    async def test_non_json_success_response_is_recorded(self, tmp_path: Path):
        """When a 2xx is not JSON (a gateway HTML error page, a truncated response), the raw text must be
        traced too.
        """
        recorded: list[tuple[str, object]] = []

        async def _record(stage: ProviderResponseStage, body: object) -> None:
            recorded.append((stage, body))

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, text="<html>gateway timeout</html>")
            )

            with pytest.raises(DeclarativeRuntimeError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path, on_provider_response=_record))

        assert caught.value.code == "declarative_response_extract_failed"
        assert recorded[-1] == ("submit", "<html>gateway timeout</html>")

    async def test_jsonpath_evaluation_failure_keeps_its_detail_locale_neutral(self, tmp_path: Path):
        definition = _definition()
        definition["submit"]["extract"]["task_id"] = ["$[?@.a == 1e400]"]

        with capture_http() as router:
            router.post("https://relay.test/v1/video/create").mock(return_value=httpx.Response(200, json={"a": 1}))

            with pytest.raises(DeclarativeRuntimeError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert caught.value.code == "declarative_response_extract_failed"
        assert caught.value.params["detail"] == {
            "key": "val_ce_jsonpath_evaluation_failed",
            "params": {"path_expression": "$[?@.a == 1e400]"},
        }

    async def test_missing_required_input_fails_before_submitting(self, tmp_path: Path):
        """When an asset declared required is absent, no request may be sent: the template would drop that
        key entirely, and the provider would still create and bill the task.
        """
        definition = _definition()
        definition["inputs"]["first_frame"]["required"] = True
        assert validate_definition(definition).valid

        with capture_http() as router:
            submit = router.post("https://relay.test/v1/video/create")

            with pytest.raises(DeclarativeRuntimeError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert caught.value.code == "declarative_template_render_failed"
        assert "first_frame" in caught.value.params["detail"]
        assert submit.call_count == 0

    async def test_resume_does_not_require_submit_assets(self, tmp_path: Path):
        """Resume requests never carry assets (the validator also forbids poll/result templates from
        referencing inputs).

        Checking required items on resume would kill every paid task of a "required image input" endpoint
        before its first poll.
        """
        definition = _definition()
        definition["inputs"]["first_frame"]["required"] = True

        with capture_http() as router:
            submit = router.post("https://relay.test/v1/video/create")
            router.get("https://relay.test/v1/video/fetch/job-old").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/job-old.mp4"},
                )
            )
            router.get("https://relay.test/files/job-old.mp4").mock(
                return_value=httpx.Response(200, content=b"resumed")
            )

            result = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).resume_video("job-old", _request(tmp_path))

        assert submit.call_count == 0
        assert result.video_path.read_bytes() == b"resumed"

    async def test_numeric_provider_task_id_is_accepted(self, tmp_path: Path):
        """A definition with accept=scalar may match a number; the format rule is to stringify it before
        handing it downstream.
        """
        definition = _definition()
        definition["submit"]["extract"]["task_id"] = {"paths": ["$.task_id"], "accept": "scalar"}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": 12345})
            )
            poll = router.get("https://relay.test/v1/video/fetch/12345").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": "completed", "video_url": "https://relay.test/files/12345.mp4"},
                )
            )
            router.get("https://relay.test/files/12345.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            result = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        assert result.task_id == "12345"
        assert poll.call_count == 1

    async def test_failed_status_without_error_still_fails_immediately(self, tmp_path: Path):
        """When the provider reports failure without a reason, the task must still reach a terminal state
        immediately rather than poll until timeout.
        """
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            poll = router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "failed"})
            )

            with pytest.raises(RuntimeError, match="provider reported failure"):
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=_definition(),
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert poll.call_count == 1

    async def test_result_request_404_on_resume_is_retried_not_expired(self, tmp_path: Path):
        """Only a 404 from the poll endpoint means "the remote task is gone".

        A 404 from the result endpoint means the artifact is not ready yet; treating it as expired during
        resume would permanently lose a paid task that already succeeded, and it should be left to the
        fetch budget to retry.
        """
        definition = _definition()
        definition["poll"]["extract"] = {"status": ["$.status"], "result_id": ["$.result_id"]}
        definition["result"] = {
            "method": "GET",
            "url": "{{ base_url }}/v1/video/result/{{ result_id }}",
            "extract": {"video_url": ["$.video_url"]},
        }
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.get("https://relay.test/v1/video/fetch/job-old").mock(
                return_value=httpx.Response(200, json={"status": "completed", "result_id": "r-9"})
            )
            result = router.get("https://relay.test/v1/video/result/r-9").mock(
                side_effect=[
                    httpx.Response(404, json={"error": "not ready"}),
                    httpx.Response(200, json={"video_url": "https://relay.test/files/job-old.mp4"}),
                ]
            )
            router.get("https://relay.test/files/job-old.mp4").mock(
                return_value=httpx.Response(200, content=b"resumed")
            )

            outcome = await DeclarativeVideoBackend(
                api_key="secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).resume_video("job-old", _request(tmp_path))

        assert result.call_count == 2
        assert outcome.video_path.read_bytes() == b"resumed"

    async def test_poll_404_on_resume_still_expires(self, tmp_path: Path):
        definition = _definition()
        definition["poll"]["extract"] = {"status": ["$.status"], "result_id": ["$.result_id"]}
        definition["result"] = {
            "method": "GET",
            "url": "{{ base_url }}/v1/video/result/{{ result_id }}",
            "extract": {"video_url": ["$.video_url"]},
        }

        with capture_http() as router:
            poll = router.get("https://relay.test/v1/video/fetch/job-old").mock(
                return_value=httpx.Response(404, json={"error": "gone"})
            )

            with pytest.raises(ResumeExpiredError):
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).resume_video("job-old", _request(tmp_path))

        assert poll.call_count == 1

    async def test_query_credentials_are_not_in_the_failure_text(self, tmp_path: Path):
        """When the auth section passes credentials in the query, the message of an HTTP error ends up in
        task.error_message and the logs.
        """
        definition = _definition()
        definition["auth"] = {"query": {"key": "{{ api_key }}"}}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(400, json={"error": "bad request"})
            )

            with pytest.raises(httpx.HTTPStatusError) as caught:
                await DeclarativeVideoBackend(
                    api_key="super-secret-key",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).generate(_request(tmp_path))

        assert "super-secret-key" not in str(caught.value)
        assert caught.value.response.status_code == 400

    async def test_result_request_failure_body_is_recorded(self, tmp_path: Path):
        definition = _definition()
        definition["poll"]["extract"] = {"status": ["$.status"], "result_id": ["$.result_id"]}
        definition["result"] = {
            "method": "GET",
            "url": "{{ base_url }}/v1/video/result/{{ result_id }}",
            "extract": {"video_url": ["$.video_url"]},
        }
        assert validate_definition(definition).valid
        recorded: list[tuple[str, object]] = []

        async def _record(stage: ProviderResponseStage, body: object) -> None:
            recorded.append((stage, body))

        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json={"status": "completed", "result_id": "r-9"})
            )
            result = router.get("https://relay.test/v1/video/result/r-9").mock(
                return_value=httpx.Response(500, json={"error": "result exploded"})
            )

            # The task already succeeded and the money is spent: transient failures of the second fetch share
            # the artifact fetch budget, and once exhausted end in the recoverable artifact_download_failed,
            # rather than discarding a paid final cut on the spot.
            with pytest.raises(DeclarativeRuntimeError) as caught:
                await DeclarativeVideoBackend(
                    api_key="secret",
                    base_url="https://relay.test",
                    model="video-x",
                    definition=definition,
                    provider="custom-1",
                ).generate(_request(tmp_path, on_provider_response=_record))

        assert caught.value.code == "artifact_download_failed"
        assert result.call_count == VIDEO_POLL_MAX_CONSECUTIVE_FAILURES
        assert recorded[-1] == ("result", {"error": "result exploded"})

    async def test_request_log_drops_auth_query_credentials(self, tmp_path: Path, caplog):
        """The request log masks by key name, which cannot reach ``auth.query`` credentials appended to the
        URL query string.
        """
        definition = _definition()
        definition["auth"] = {"query": {"key": "{{ api_key }}"}}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock(), caplog.at_level("INFO"):
            router.post(url__regex=r"^https://relay\.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get(url__regex=r"^https://relay\.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
                )
            )
            router.get(url__regex=r"^https://relay\.test/files/job-42\.mp4").mock(
                return_value=httpx.Response(200, content=b"video")
            )

            await DeclarativeVideoBackend(
                api_key="sk-super-secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        # Assertions are limited to logs written by this module; httpx's own `HTTP Request:` lines are outside
        # it.
        logged = "\n".join(
            record.getMessage() for record in caplog.records if record.name == "lib.custom_provider.declarative_backend"
        )
        assert "declarative video request" in logged
        assert "sk-super-secret" not in logged

    async def test_request_log_summarizes_raw_base64_assets(self, tmp_path: Path, caplog):
        """``encoding: "base64"`` renders a bare base64 string with no data URI prefix to recognize; the log
        summarizes by shape.
        """
        definition = _definition()
        definition["inputs"] = {"first_frame": {"source": "start_image", "encoding": "base64"}}
        assert validate_definition(definition).valid
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())
        encoded_prefix = base64.b64encode(frame.read_bytes()).decode("ascii")[:64]

        with capture_http() as router, bounded_poll_clock(), caplog.at_level("INFO"):
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="sk-super-secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path, start_image=frame))

        logged = "\n".join(
            record.getMessage() for record in caplog.records if record.name == "lib.custom_provider.declarative_backend"
        )
        assert "declarative video request" in logged
        assert encoded_prefix not in logged

    async def test_request_log_summarizes_assets_shorter_than_the_shape_threshold(self, tmp_path: Path, caplog):
        """Assets too small to reach the summary threshold length (such as a 1×1 PNG) are still user media:
        summarize by source, not by size.
        """
        definition = _definition()
        definition["inputs"] = {"first_frame": {"source": "start_image", "encoding": "base64"}}
        assert validate_definition(definition).valid
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())
        encoded = base64.b64encode(frame.read_bytes()).decode("ascii")

        with capture_http() as router, bounded_poll_clock(), caplog.at_level("INFO"):
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="sk-super-secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path, start_image=frame))

        logged = "\n".join(
            record.getMessage() for record in caplog.records if record.name == "lib.custom_provider.declarative_backend"
        )
        assert len(encoded) < 256
        assert encoded not in logged

    async def test_request_log_summarizes_assets_embedded_in_mixed_text(self, tmp_path: Path, caplog):
        """A definition may splice an asset into ``"prefix{{ inputs.first_frame }}"``: it is neither an
        exact match nor caught by the pure base64 fallback.
        """
        definition = _definition()
        definition["inputs"] = {"first_frame": {"source": "start_image", "encoding": "base64"}}
        definition["submit"]["body"]["image"] = "prefix:{{ inputs.first_frame }}"
        assert validate_definition(definition).valid
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())
        encoded = base64.b64encode(frame.read_bytes()).decode("ascii")

        with capture_http() as router, bounded_poll_clock(), caplog.at_level("INFO"):
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="sk-super-secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path, start_image=frame))

        logged = "\n".join(
            record.getMessage() for record in caplog.records if record.name == "lib.custom_provider.declarative_backend"
        )
        assert "prefix:" in logged
        assert encoded not in logged

    async def test_request_log_masks_arbitrary_auth_header_names(self, tmp_path: Path, caplog):
        """The generic sensitive-word list does not recognize names like ``Ocp-Apim-Subscription-Key``; mask
        by the key names of the definition's ``auth.headers``.
        """
        definition = _definition()
        definition["auth"] = {"headers": {"Ocp-Apim-Subscription-Key": "{{ api_key }}"}}
        assert validate_definition(definition).valid

        with capture_http() as router, bounded_poll_clock(), caplog.at_level("INFO"):
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(
                    200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}
                )
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            await DeclarativeVideoBackend(
                api_key="sk-super-secret",
                base_url="https://relay.test",
                model="video-x",
                definition=definition,
                provider="custom-1",
            ).generate(_request(tmp_path))

        logged = "\n".join(
            record.getMessage() for record in caplog.records if record.name == "lib.custom_provider.declarative_backend"
        )
        assert "declarative video request" in logged
        assert "sk-super-secret" not in logged


class TestExtractDuration:
    """``extract_duration`` directly decides the billed duration: out-of-range and unparsable values all
    return ``None`` and use default pricing.
    """

    SPEC: ClassVar[dict[str, object]] = {"paths": ["$.usage.duration"], "accept": "scalar"}

    @pytest.mark.parametrize(
        "raw",
        [0, -3, MAX_BILLED_DURATION_SECONDS + 1, "not-a-number"],
        ids=["zero", "negative", "over-max", "non-numeric"],
    )
    def test_out_of_range_or_unparsable_values_fall_back_to_none(self, raw):
        assert extract_duration(self.SPEC, {"usage": {"duration": raw}}) is None

    def test_half_up_rounding_can_push_the_value_out_of_range(self):
        boundary = MAX_BILLED_DURATION_SECONDS + 0.5
        assert extract_duration(self.SPEC, {"usage": {"duration": boundary}}) is None

    def test_boundary_values_inside_the_range_are_kept(self):
        assert extract_duration(self.SPEC, {"usage": {"duration": 1}}) == 1
        assert extract_duration(self.SPEC, {"usage": {"duration": MAX_BILLED_DURATION_SECONDS}}) == (
            MAX_BILLED_DURATION_SECONDS
        )

    def test_jsonpath_evaluation_failure_reaches_the_shared_runtime_diagnostic(self):
        extract = {
            "usage": {
                "duration_seconds": {"paths": ["$[?@.a == 1e400]"], "accept": "scalar"},
            }
        }

        with pytest.raises(DeclarativeRuntimeError) as caught:
            extract_provider_state({"a": 1}, extract, status=ProviderJobStatus.SUCCEEDED)

        assert caught.value.code == "declarative_response_extract_failed"
        assert caught.value.params == {
            "detail": {
                "key": "val_ce_jsonpath_evaluation_failed",
                "params": {"path_expression": "$[?@.a == 1e400]"},
            }
        }


@pytest.mark.parametrize(
    ("mode", "override", "expected"),
    [
        ("always_off", None, False),
        ("always_on", None, True),
        ("controllable", None, True),
        ("controllable", "always_off", False),
    ],
)
async def test_output_audio_and_metering_follow_effective_capabilities(tmp_path, mode, override, expected):
    definition = _definition()
    definition.setdefault("capabilities", {})["audio_track"] = mode
    backend = DeclarativeVideoBackend(
        api_key="k", base_url="https://relay.test", model="m", definition=definition, provider="custom-1"
    )
    if override:
        from arcreel_market_core.video_backend_contract import VideoAudioMode, VideoCapabilities
        from lib.custom_provider.backends import CustomVideoBackend

        backend = CustomVideoBackend(
            provider_id="custom-1",
            model="m",
            delegate=backend,
            video_capabilities=VideoCapabilities(audio_track=VideoAudioMode(override)),
        )
    request = _request(tmp_path, generate_audio=True)
    with capture_http() as http, bounded_poll_clock():
        http.post("https://relay.test/v1/video/create").respond(200, json={"task_id": "1"})
        http.get("https://relay.test/v1/video/fetch/1").respond(
            200, json={"status": "completed", "video_url": "https://relay.test/video.mp4"}
        )
        http.get("https://relay.test/video.mp4").respond(200, content=b"video")
        result = await backend.generate(request)
    assert result.generate_audio is expected
    assert backend.metered_usage("m", request).dimensions["audio"] is expected
    assert backend.metered_usage("m", request, result).dimensions["audio"] is expected


async def test_a_video_template_without_a_reference_input_cannot_drop_the_reference(tmp_path):
    image = tmp_path / "ref.png"
    image.write_bytes(image_bytes())
    backend = DeclarativeVideoBackend(
        api_key="test", base_url="https://relay.test", model="m", definition=_definition(), provider="custom-1"
    )
    with capture_http() as router, pytest.raises(VideoCapabilityError) as refusal:
        await backend.generate(_request(tmp_path, reference_images=[image]))
    assert refusal.value.code == "video_reference_images_unsupported"
    assert not router.calls
