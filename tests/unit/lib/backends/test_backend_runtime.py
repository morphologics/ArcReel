import asyncio
import itertools
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from arcreel_market_core.video_backend_contract import (
    ProviderResponseStage,
    ResumeExpiredError,
    VideoGenerationRequest,
)
from lib.backends.artifact_download_guard import (
    ERROR_BODY_MAX_BYTES,
    VIDEO_ARTIFACT_MAX_BYTES,
    ArtifactDestinationRejectedError,
    ArtifactTooLargeError,
)
from lib.backends.backend_runtime import (
    PROVIDER_REASON_MAX_CHARS,
    ProviderJobIdPersistenceMixin,
    _dig,
    _rewrites_to_get,
    download_resumable_video,
    download_video,
    extract_provider_error_message,
    first_mapping_by_paths,
    first_str_by_paths,
    is_retryable_http_status,
    persist_provider_job_id,
    poll_with_retry,
    provider_reason_summary,
    recording_poll,
    request_with_scoped_credentials,
    resume_expiry_gate,
    should_retry_download,
    should_retry_poll,
    should_retry_signed_download,
    should_retry_submit,
    stream_to_file,
    submit_post,
    url_origin,
    with_artifact_retry,
)
from lib.backends.http_status_errors import AmbiguousSubmitError, ProviderRejectedError
from lib.billing.call_failure import CallErrorCode, classify_call_failure
from lib.generation.task_failure_encoding import encode_task_failure_message
from lib.infra.retry import with_retry_async
from tests.fakes import bounded_poll_clock, captured_provider_job_ids
from tests.http_capture import capture_http, only_request, request_json


class _FakeClock:
    """Polling clock stand-in: sleep only records and does not wait; monotonic advances by a given sequence or a fixed step.

    Without times it advances by step indefinitely -- a regression where the terminal-state check breaks hits max_wait
    and raises TimeoutError within a few rounds, instead of spinning into a hang with almost zero real time.
    """

    def __init__(self, times: list[float] | None = None, *, step: float = 1.0) -> None:
        self._times: Iterator[float] = iter(times) if times is not None else itertools.count(0.0, step)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return next(self._times)

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)


def _http_status_error(status_code: int, *, text: str = "boom") -> httpx.HTTPStatusError:
    """Build a real httpx.HTTPStatusError; the URL deliberately contains "503" to verify there is no string-based misjudgment."""
    request = httpx.Request("GET", "https://relay.example/v2/video/generations?generation_id=task-503")
    response = httpx.Response(status_code, request=request, text=text)
    return httpx.HTTPStatusError(f"error '{status_code}'", request=request, response=response)


def _http_status_error_with_headers(status_code: int, headers: dict[str, str]) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://relay.example/tasks/1")
    response = httpx.Response(status_code, request=request, headers=headers)
    return httpx.HTTPStatusError(f"error '{status_code}'", request=request, response=response)


class TestPollWithRetry:
    """Tests for the generic polling helper poll_with_retry."""

    async def test_immediate_done(self):
        """poll_fn completes on its first return."""
        poll_fn = AsyncMock(return_value="done_result")

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done_result",
            is_failed=lambda r: None,
            poll_interval=1,
            max_wait=10,
            clock=_FakeClock(),
        )

        assert result == "done_result"
        assert poll_fn.await_count == 1

    async def test_polls_until_done(self):
        """Completes after several polls."""
        poll_fn = AsyncMock(side_effect=["pending", "pending", "done"])

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda r: None,
            poll_interval=1,
            max_wait=60,
            clock=_FakeClock(),
        )

        assert result == "done"
        assert poll_fn.await_count == 3

    async def test_transient_error_retries(self):
        """Retry succeeds after a transient polling error."""
        poll_fn = AsyncMock(side_effect=[ConnectionError("reset"), "done"])

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda r: None,
            poll_interval=1,
            max_wait=60,
            clock=_FakeClock(),
        )

        assert result == "done"
        assert poll_fn.await_count == 2

    async def test_non_retryable_error_propagates(self):
        """A non-retryable error is raised immediately."""
        poll_fn = AsyncMock(side_effect=ValueError("invalid"))

        with pytest.raises(ValueError, match="invalid"):
            await poll_with_retry(
                poll_fn=poll_fn,
                is_done=lambda r: True,
                is_failed=lambda r: None,
                poll_interval=1,
                max_wait=60,
                clock=_FakeClock(),
            )

        assert poll_fn.await_count == 1

    async def test_timeout_raises(self):
        """Timeout raises TimeoutError."""
        poll_fn = AsyncMock(return_value="pending")
        clock = _FakeClock([0.0, 0.0, 100.0])

        with pytest.raises(TimeoutError, match="timed out"):
            await poll_with_retry(
                poll_fn=poll_fn,
                is_done=lambda r: False,
                is_failed=lambda r: None,
                poll_interval=1,
                max_wait=10,
                clock=clock,
            )

        assert clock.sleeps == [1]

    async def test_sleeps_poll_interval_on_injected_clock_between_polls(self):
        poll_fn = AsyncMock(side_effect=["pending", "done"])
        clock = _FakeClock([0.0, 1.0, 2.0, 3.0])

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda r: None,
            poll_interval=5,
            max_wait=10,
            on_progress=lambda _result, _elapsed: None,
            clock=clock,
        )

        assert result == "done"
        assert clock.sleeps == [5]

    async def test_failed_status_raises(self):
        """RuntimeError is raised when is_failed returns an error message."""
        poll_fn = AsyncMock(return_value="failed_result")

        with pytest.raises(RuntimeError, match="任务失败"):
            await poll_with_retry(
                poll_fn=poll_fn,
                is_done=lambda r: False,
                is_failed=lambda r: "任务失败" if r == "failed_result" else None,
                poll_interval=1,
                max_wait=60,
                clock=_FakeClock(),
            )

    async def test_on_progress_called(self):
        """on_progress is called once per non-terminal round, not on the terminal round."""
        poll_fn = AsyncMock(side_effect=["pending", "done"])
        progress_calls = []
        clock = _FakeClock([0.0, 1.0, 2.0, 3.0])

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda r: None,
            poll_interval=1,
            max_wait=60,
            on_progress=lambda r, elapsed: progress_calls.append(r),
            clock=clock,
        )

        assert result == "done"
        assert clock.sleeps == [1]
        assert progress_calls == ["pending"]

    async def test_retry_if_overrides_default_and_fails_fast(self):
        """When retry_if returns False, raise immediately without retrying, even if the exception is a "retryable type"."""
        poll_fn = AsyncMock(side_effect=ConnectionError("would normally retry"))

        with pytest.raises(ConnectionError):
            await poll_with_retry(
                poll_fn=poll_fn,
                is_done=lambda r: True,
                is_failed=lambda r: None,
                poll_interval=1,
                max_wait=60,
                retry_if=lambda e: False,
                clock=_FakeClock(),
            )

        assert poll_fn.await_count == 1

    async def test_retry_if_overrides_default_and_retries(self):
        """When retry_if returns True, retry even if the exception type is not retryable by default."""
        poll_fn = AsyncMock(side_effect=[ValueError("transient"), "done"])

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda r: None,
            poll_interval=1,
            max_wait=60,
            retry_if=lambda e: isinstance(e, ValueError),
            clock=_FakeClock(),
        )

        assert result == "done"
        assert poll_fn.await_count == 2

    async def test_ten_consecutive_retryable_failures_exhaust_budget(self):
        poll_fn = AsyncMock(side_effect=[ConnectionError(f"failure-{n}") for n in range(1, 11)])
        clock = _FakeClock(step=0)

        with pytest.raises(RuntimeError, match="failure-10"):
            await poll_with_retry(
                poll_fn=poll_fn,
                is_done=lambda _r: False,
                is_failed=lambda _r: None,
                max_wait=3600,
                clock=clock,
            )

        assert poll_fn.await_count == 10
        assert clock.sleeps == [5, 10, 20, 40, 60, 60, 60, 60, 60]

    async def test_successful_response_resets_failure_backoff(self):
        poll_fn = AsyncMock(side_effect=[ConnectionError("first"), "pending", ConnectionError("second"), "done"])
        clock = _FakeClock(step=0)

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda _r: None,
            max_wait=3600,
            clock=clock,
        )

        assert result == "done"
        assert clock.sleeps == [5, 5, 5]

    async def test_retry_after_integer_seconds_takes_precedence(self):
        poll_fn = AsyncMock(side_effect=[_http_status_error_with_headers(429, {"Retry-After": "37"}), "done"])
        clock = _FakeClock(step=0)

        result = await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda _r: None,
            max_wait=3600,
            retry_if=should_retry_poll,
            clock=clock,
        )

        assert result == "done"
        assert clock.sleeps == [37]

    @pytest.mark.parametrize("retry_after", ["61", "Wed, 21 Oct 2015 07:28:00 GMT", "invalid"])
    async def test_invalid_retry_after_falls_back_to_exponential_backoff(self, retry_after: str):
        poll_fn = AsyncMock(side_effect=[_http_status_error_with_headers(429, {"Retry-After": retry_after}), "done"])
        clock = _FakeClock(step=0)

        await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda _r: None,
            max_wait=3600,
            retry_if=should_retry_poll,
            clock=clock,
        )

        assert clock.sleeps == [5]

    async def test_backoff_base_follows_caller_poll_interval(self):
        """Callers such as the image channel bring their own cadence: backoff is based on the caller's poll_interval, not the video channel's 5 seconds."""
        poll_fn = AsyncMock(side_effect=[ConnectionError("a"), ConnectionError("b"), "done"])
        clock = _FakeClock(step=0)

        await poll_with_retry(
            poll_fn=poll_fn,
            is_done=lambda r: r == "done",
            is_failed=lambda _r: None,
            max_wait=3600,
            poll_interval=3,
            clock=clock,
        )

        assert clock.sleeps == [3, 6]

    async def test_backoff_never_sleeps_past_the_deadline(self):
        """Backoff waits are capped by the remaining budget: the second backoff wants 10s but only 5s remain; after sleeping 5s the deadline is reached."""
        poll_fn = AsyncMock(side_effect=[ConnectionError("a"), ConnectionError("b"), ConnectionError("c")])
        clock = _FakeClock([0.0, 0.0, 55.0, 60.0])

        with pytest.raises(TimeoutError, match="timed out"):
            await poll_with_retry(
                poll_fn=poll_fn,
                is_done=lambda r: r == "done",
                is_failed=lambda _r: None,
                max_wait=60,
                poll_interval=5,
                clock=clock,
            )

        assert clock.sleeps == [5, 5]
        assert poll_fn.await_count == 3


class TestDigAndFirstStrByPaths:
    def test_walks_dict_and_list_index(self):
        payload = {"data": {"videos": [{"url": "u0"}, {"url": "u1"}]}}
        assert _dig(payload, ("data", "videos", 1, "url")) == "u1"

    def test_missing_segment_returns_none(self):
        assert _dig({"a": 1}, ("a", "b")) is None

    def test_first_str_by_paths_priority(self):
        paths = (("url",), ("data", "result_url"))
        assert first_str_by_paths({"url": "a", "data": {"result_url": "b"}}, paths) == "a"
        assert first_str_by_paths({"data": {"result_url": "b"}}, paths) == "b"
        assert first_str_by_paths({"url": "   ", "data": {"result_url": "b"}}, paths) == "b"
        assert first_str_by_paths({"foo": "bar"}, paths) is None

    def test_first_mapping_by_paths_priority(self):
        paths = (("metadata",), ("data", "metadata"))
        assert first_mapping_by_paths({"metadata": {"seed": 1}, "data": {"metadata": {"seed": 2}}}, paths) == {
            "seed": 1
        }
        assert first_mapping_by_paths({"data": {"metadata": {"seed": 2}}}, paths) == {"seed": 2}
        assert first_mapping_by_paths({"metadata": "not-a-mapping", "data": {"metadata": {"seed": 2}}}, paths) == {
            "seed": 2
        }
        assert first_mapping_by_paths({"foo": "bar"}, paths) is None


class TestExtractProviderErrorMessage:
    def test_dict_error_message(self):
        assert extract_provider_error_message({"error": {"code": 500, "message": "upstream down"}}) == "upstream down"

    def test_dict_error_name_fallback(self):
        assert extract_provider_error_message({"error": {"name": "moderation"}}) == "moderation"

    def test_blank_message_falls_back_to_name(self):
        assert extract_provider_error_message({"error": {"message": "   ", "name": "moderation"}}) == "moderation"

    def test_non_string_message_falls_back_to_name(self):
        assert (
            extract_provider_error_message({"error": {"message": {"detail": "x"}, "name": "moderation"}})
            == "moderation"
        )

    def test_string_error(self):
        assert extract_provider_error_message({"error": " boom "}) == "boom"

    def test_wrapped_error(self):
        assert extract_provider_error_message({"data": {"error": {"message": "nested"}}}) == "nested"

    def test_missing_error_is_unknown(self):
        assert extract_provider_error_message({"status": "failed"}) == "unknown"


class TestIsRetryableHttpStatus:
    """Status-code classification of is_retryable_http_status."""

    def test_transient_statuses_retry(self):
        for code in (408, 425, 429, 500, 502, 503, 504):
            assert is_retryable_http_status(code) is True
            assert is_retryable_http_status(code, retry_not_found=True) is True

    def test_deterministic_4xx_fail_fast(self):
        for code in (400, 401, 403, 405, 409, 422):
            assert is_retryable_http_status(code) is False
            assert is_retryable_http_status(code, retry_not_found=True) is False

    def test_404_depends_on_retry_not_found(self):
        assert is_retryable_http_status(404) is False
        assert is_retryable_http_status(404, retry_not_found=True) is True


class TestRetryPredicates:
    """should_retry_submit / should_retry_poll retry predicates for relay video backends.

    submit is a non-idempotent "create + bill": among transport errors only the subset where "the request definitely
    did not arrive" is retried; poll is an idempotent GET: all transport errors are retried.
    """

    def test_deterministic_4xx_fail_fast(self):
        for code in (400, 401, 403, 422):
            err = _http_status_error(code)
            assert should_retry_submit(err) is False
            assert should_retry_poll(err) is False

    def test_404_submit_fail_fast_poll_retries(self):
        err = _http_status_error(404)
        assert should_retry_submit(err) is False
        assert should_retry_poll(err) is True

    def test_transient_http_retries(self):
        for code in (408, 425, 429, 500, 503):
            err = _http_status_error(code)
            assert should_retry_submit(err) is True
            assert should_retry_poll(err) is True

    def test_ambiguous_gateway_statuses_fail_fast_on_submit_but_retry_on_poll(self):
        for code in (502, 504):
            err = _http_status_error(code)
            assert should_retry_submit(err) is False
            assert should_retry_submit(err, idempotent=True) is True
            assert should_retry_poll(err) is True

    def test_idempotent_submit_still_fails_fast_on_4xx_and_ambiguous_transport(self):
        for code in (400, 404, 422):
            assert should_retry_submit(_http_status_error(code), idempotent=True) is False
        assert should_retry_submit(httpx.ReadTimeout("read timed out"), idempotent=True) is False
        assert should_retry_submit(AmbiguousSubmitError(provider="v2"), idempotent=True) is False

    def test_submit_retries_only_not_sent_transport_errors(self):
        # Connection setup failed / never got a connection / proxy handshake failed -> request definitely not delivered -> submit retry is safe.
        for exc in (
            httpx.ConnectError("refused"),
            httpx.ConnectTimeout("connect timed out"),
            httpx.PoolTimeout("pool exhausted"),
            httpx.ProxyError("proxy handshake failed"),
        ):
            assert should_retry_submit(exc) is True

    def test_submit_does_not_retry_ambiguous_transport_errors(self):
        # The request may have reached the server (task created / billed) -> submit is not retried, to avoid double billing.
        # Note: on the real create path these raw exceptions are first wrapped by submit_post into AmbiguousSubmitError before
        # reaching the retry predicate, so should_retry_submit never receives them directly at runtime; here we separately assert
        # the predicate's defensive behavior on raw exceptions (a documented fallback), a double safeguard alongside submit_post's wrapping.
        for exc in (
            httpx.ReadTimeout("read timed out"),
            httpx.WriteTimeout("write timed out"),
            httpx.ReadError("conn reset mid-read"),
            httpx.WriteError("conn reset mid-write"),
            httpx.RemoteProtocolError("server disconnected"),
            ConnectionError(),
            TimeoutError(),
        ):
            assert should_retry_submit(exc) is False

    def test_poll_retries_all_transport_errors(self):
        for exc in (
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("read timed out"),
            httpx.RemoteProtocolError("server disconnected"),
            ConnectionError(),
            TimeoutError(),
        ):
            assert should_retry_poll(exc) is True

    def test_ambiguous_submit_error_never_retries(self):
        # AmbiguousSubmitError is terminal: once caught by the decorator the predicate must return False.
        assert should_retry_submit(AmbiguousSubmitError(provider="v2")) is False
        assert should_retry_poll(AmbiguousSubmitError(provider="v2")) is False

    def test_local_protocol_errors_fail_fast_both_paths(self):
        # UnsupportedProtocol / LocalProtocolError fail definitively before the request is sent (both RequestError
        # subclasses); both paths fail fast -- poll should not retry until max_wait, and submit has no double-billing risk.
        for exc in (
            httpx.UnsupportedProtocol("scheme not http(s)"),
            httpx.LocalProtocolError("bad local request"),
        ):
            assert should_retry_poll(exc) is False
            assert should_retry_submit(exc) is False

    def test_poll_still_retries_remote_protocol_error(self):
        # RemoteProtocolError is a ProtocolError subclass like LocalProtocolError, but it means "the server disconnected
        # midway", so retrying an idempotent GET is safe -- confirm that excluding local errors did not catch it too.
        assert should_retry_poll(httpx.RemoteProtocolError("server disconnected")) is True

    def test_business_exceptions_fail_fast(self):
        # ResumeExpiredError's job_id contains "503": a string fallback would misjudge it as retryable.
        resume_exc = ResumeExpiredError(job_id="job-503", provider="v2")
        assert should_retry_poll(resume_exc) is False
        assert should_retry_submit(resume_exc) is False
        # A plain exception is not retried even if its message contains a status-code substring (avoiding string misjudgment).
        assert should_retry_poll(ValueError("503 in message")) is False
        assert should_retry_submit(RuntimeError("got 500 somewhere")) is False


class TestShouldRetryDownload:
    """should_retry_download download-phase predicate: retry on 403/404 not-ready and on transient errors."""

    def test_download_retries_not_ready_403_and_404(self):
        for code in (400, 401, 413, 422):
            assert should_retry_download(_http_status_error(code)) is False
        for code in (403, 404):
            assert should_retry_download(_http_status_error(code)) is True

    def test_transient_http_retries(self):
        for code in (408, 425, 429, 500, 502, 503, 504):
            assert should_retry_download(_http_status_error(code)) is True

    def test_retries_all_transport_errors(self):
        # Idempotent GET download: connection setup failures and read-phase errors are all retried (same as poll, no double-billing risk).
        for exc in (
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("read timed out"),
            httpx.RemoteProtocolError("server disconnected"),
            ConnectionError(),
            TimeoutError(),
        ):
            assert should_retry_download(exc) is True

    def test_local_protocol_errors_and_business_exceptions_fail_fast(self):
        assert should_retry_download(httpx.UnsupportedProtocol("scheme")) is False
        assert should_retry_download(httpx.LocalProtocolError("bad")) is False
        # A plain exception is not retried even if its message contains a status-code substring (avoiding string misjudgment).
        assert should_retry_download(ValueError("503 in message")) is False


class TestShouldRetrySignedDownload:
    """should_retry_signed_download: any 4xx on a presigned URL is a definitive failure; transient codes are retried as usual."""

    def test_all_client_errors_fail_fast(self):
        for code in (400, 401, 403, 404, 413, 422):
            assert should_retry_signed_download(_http_status_error(code)) is False

    def test_transient_codes_still_retry(self):
        # 429/408/425 are rate limiting and transient, not a "definitive signed-URL failure"; retried just like 5xx.
        for code in (408, 425, 429, 500, 502, 503, 504):
            assert should_retry_signed_download(_http_status_error(code)) is True

    def test_transport_errors_retry_and_local_protocol_errors_fail_fast(self):
        assert should_retry_signed_download(httpx.ConnectError("refused")) is True
        assert should_retry_signed_download(httpx.UnsupportedProtocol("scheme")) is False


class TestSubmitPost:
    """submit_post: the create/submit phase routes failures by "whether the request definitely arrived"."""

    async def test_returns_response_on_success(self):
        resp = httpx.Response(200, request=httpx.Request("POST", "https://x/v2"), json={"id": "ok"})
        recorded: list[tuple[str, object]] = []

        async def _post() -> httpx.Response:
            return resp

        async def _record(stage: ProviderResponseStage, body: object) -> None:
            recorded.append((stage, body))

        request = VideoGenerationRequest(prompt="p", output_path=Path("out.mp4"), on_provider_response=_record)

        assert await submit_post(_post, provider="v2", request=request) is resp
        assert recorded == [("submit", {"id": "ok"})]

    async def test_recorded_response_is_sanitized_before_it_is_persisted(self):
        # The trace is stored in the DB and read back via the API: when upstream echoes credentials in fields, they must not be stored verbatim.
        request_obj = httpx.Request("POST", "https://x/v2")
        resp = httpx.Response(
            200,
            request=request_obj,
            json={
                "id": "ok",
                "api_key": "vda_live_SECRET",
                "note": "callback https://cb.test/x?auth=SUPERSECRET",
                "upload": "PUT https://BARETOKEN@cb.test/put",
            },
        )

        async def _post() -> httpx.Response:
            return resp

        recorded: list[tuple[ProviderResponseStage, object]] = []

        async def _record(stage: ProviderResponseStage, body: object) -> None:
            recorded.append((stage, body))

        request = VideoGenerationRequest(prompt="p", output_path=Path("out.mp4"), on_provider_response=_record)

        await submit_post(_post, provider="v2", request=request)

        # Vendor-specific query param names are not on the generic masker's list; only stripping the whole query string stops them.
        # The same goes for a bare-token userinfo part without a colon (https://TOKEN@host): the generic masker only knows user:password@
        assert recorded == [
            (
                "submit",
                {
                    "id": "ok",
                    "api_key": "••••",
                    "note": "callback https://cb.test/x",
                    "upload": "PUT https://cb.test/put",
                },
            )
        ]

    async def test_not_sent_error_propagates_for_retry(self):
        # Connection setup / proxy handshake failures are re-raised as is, left to should_retry_submit to retry (not wrapped as terminal).
        for exc in (httpx.ConnectError("refused"), httpx.ProxyError("proxy handshake failed")):

            async def _post(_exc: httpx.RequestError = exc) -> httpx.Response:
                raise _exc

            with pytest.raises(type(exc)) as excinfo:
                await submit_post(_post, provider="v2")
            assert excinfo.value is exc

    async def test_local_protocol_error_propagates_raw_not_ambiguous(self):
        # Local/protocol errors fail before the request is sent, with no billing risk -> re-raised as is, not wrapped in AmbiguousSubmitError
        # (otherwise ops would be misled into checking on the provider side for a task that was never created).
        for exc in (
            httpx.UnsupportedProtocol("scheme not http(s)"),
            httpx.LocalProtocolError("bad local request"),
        ):

            async def _post(_exc: httpx.RequestError = exc) -> httpx.Response:
                raise _exc

            with pytest.raises(type(exc)):
                await submit_post(_post, provider="v2")

    async def test_ambiguous_error_wrapped_with_manual_retry_hint(self):
        # ReadTimeout (the request may have arrived) is wrapped in AmbiguousSubmitError; the message includes a manual-retry hint.
        async def _post() -> httpx.Response:
            raise httpx.ReadTimeout("read timed out")

        with pytest.raises(AmbiguousSubmitError) as excinfo:
            await submit_post(_post, provider="newapi")
        msg = str(excinfo.value)
        assert "[create_ambiguous]" in msg
        assert "retry manually" in msg
        assert isinstance(excinfo.value.__cause__, httpx.ReadTimeout)

    async def test_http_status_error_propagates_for_status_gate(self):
        # A >=400 response raises HTTPStatusError via raise_for_status, left to should_retry_submit to route by status_code.
        request = httpx.Request("POST", "https://x/v2")
        resp = httpx.Response(503, request=request, text="upstream busy")

        async def _post() -> httpx.Response:
            return resp

        with pytest.raises(httpx.HTTPStatusError):
            await submit_post(_post, provider="v2")

    async def test_deterministic_4xx_carries_the_redacted_provider_reason(self):
        # A definitive 4xx raises ProviderRejectedError: the message still has no api_key from the query string; the rejection reason
        # is attached separately on provider_reason so the persistence side can encode it as its own field.
        request = httpx.Request("POST", "https://x/v2?api_key=SECRETKEY")
        resp = httpx.Response(
            400,
            request=request,
            json={"code": "InvalidParameter", "message": "prompt violates the content policy"},
        )

        async def _post() -> httpx.Response:
            return resp

        with pytest.raises(ProviderRejectedError) as excinfo:
            await submit_post(_post, provider="v2")

        assert excinfo.value.provider_reason == "InvalidParameter: prompt violates the content policy"
        assert "SECRETKEY" not in str(excinfo.value)
        assert should_retry_submit(excinfo.value) is False

    async def test_server_error_stays_a_plain_status_error(self):
        # 5xx means "upstream is unavailable right now"; the response body is not merged into the error message -- the exception type also stays as is.
        request = httpx.Request("POST", "https://x/v2")
        resp = httpx.Response(503, request=request, json={"message": "unavailable"})

        async def _post() -> httpx.Response:
            return resp

        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            await submit_post(_post, provider="v2")

        assert type(excinfo.value) is httpx.HTTPStatusError
        assert str(excinfo.value) == "503 response for https://x/v2"

    async def test_error_message_drops_url_userinfo(self):
        # base_url can be user-entered: written as https://user:pw@host the password sits in the userinfo part, which stripping the query
        # does not remove, and this message goes into task.error_message and is returned with the task list.
        request = httpx.Request("POST", "https://user:SECRETPW@x/v2?api_key=SECRETKEY")
        resp = httpx.Response(502, request=request, json={"message": "bad gateway"})

        async def _post() -> httpx.Response:
            return resp

        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            await submit_post(_post, provider="v2")

        assert str(excinfo.value) == "502 response for https://x/v2"

    @pytest.mark.parametrize(
        ("status", "body"),
        [(401, {"message": "Incorrect API key provided: vda_live_SECRET"}), (400, {}), (403, {"unknown": "shape"})],
    )
    async def test_deterministic_4xx_is_structured_even_without_a_reason(self, status: int, body: dict[str, str]):
        # When the summary is absent (auth errors not passed through, empty body, no recognized fields) the rejection itself must still be
        # structured, otherwise the read side gets no localized text and no "edit input" follow-up action, only a bare status line.
        request = httpx.Request("POST", "https://x/v2")
        resp = httpx.Response(status, request=request, json=body)

        async def _post() -> httpx.Response:
            return resp

        with pytest.raises(ProviderRejectedError) as excinfo:
            await submit_post(_post, provider="v2")

        assert excinfo.value.provider_reason is None
        assert excinfo.value.response.status_code == status

    async def test_failure_body_is_redacted_before_it_reaches_the_log(self, caplog):
        # The failure response body is still logged for diagnosability, but credentials do not go into the log file with it.
        request = httpx.Request("POST", "https://x/v2")
        resp = httpx.Response(
            401,
            request=request,
            json={
                "message": (
                    "Incorrect API key provided: vda_live_SECRET; "
                    "see https://oss.test/o.png?X-Vendor-Credential=AKIASECRET"
                )
            },
        )

        async def _post() -> httpx.Response:
            return resp

        with (
            caplog.at_level(logging.WARNING, logger="lib.backends.backend_runtime"),
            pytest.raises(httpx.HTTPStatusError),
        ):
            await submit_post(_post, provider="v2")

        logged = " ".join(record.getMessage() for record in caplog.records)
        assert "Incorrect API key provided" in logged
        assert "https://oss.test/o.png" in logged
        assert "vda_live_SECRET" not in logged
        assert "AKIASECRET" not in logged

    @pytest.mark.parametrize("status", [408, 425, 429])
    async def test_retryable_client_error_stays_a_plain_status_error(self, status: int):
        request = httpx.Request("POST", "https://x/v2")
        resp = httpx.Response(status, request=request, json={"message": "retry later"})

        async def _post() -> httpx.Response:
            return resp

        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            await submit_post(_post, provider="v2")

        assert type(excinfo.value) is httpx.HTTPStatusError

    @pytest.mark.parametrize("status", [502, 504])
    async def test_retry_wrapper_stops_immediately_on_ambiguous_gateway_status(self, status: int):
        attempts = 0
        request = httpx.Request("POST", "https://x/v2")

        @with_retry_async(max_attempts=3, backoff_seconds=(0, 0), retry_if=should_retry_submit)
        async def _submit() -> httpx.Response:
            nonlocal attempts
            attempts += 1

            async def _post() -> httpx.Response:
                return httpx.Response(status, request=request, text="gateway failure")

            return await submit_post(_post, provider="v2")

        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            await _submit()

        assert excinfo.value.response.status_code == status
        assert attempts == 1
        assert should_retry_submit(excinfo.value, idempotent=True)
        assert encode_task_failure_message(excinfo.value) == f'[submit_gateway_ambiguous] {{"status": {status}}}'
        if status == 504:
            assert classify_call_failure(excinfo.value).error_code == CallErrorCode.TIMEOUT

    @pytest.mark.parametrize("status", [429, 500, 503])
    async def test_retry_wrapper_retries_non_ambiguous_transient_statuses(self, status: int):
        attempts = 0
        request = httpx.Request("POST", "https://x/v2")

        @with_retry_async(max_attempts=3, backoff_seconds=(0, 0), retry_if=should_retry_submit)
        async def _submit() -> httpx.Response:
            nonlocal attempts
            attempts += 1

            async def _post() -> httpx.Response:
                if attempts == 1:
                    return httpx.Response(status, request=request, text="transient failure")
                return httpx.Response(200, request=request, json={"id": "ok"})

            return await submit_post(_post, provider="v2")

        resp = await _submit()
        assert resp.status_code == 200
        assert attempts == 2


class TestProviderReasonSummary:
    """provider_reason_summary: 4xx response body -> redacted, truncated rejection-reason summary."""

    @staticmethod
    def _response(status: int, **kwargs: object) -> httpx.Response:
        return httpx.Response(status, request=httpx.Request("POST", "https://x/v2"), **kwargs)

    def test_prefers_the_message_field_over_the_whole_body(self):
        # Error bodies often echo the request back; only the message field is taken, so the full prompt never enters the summary.
        summary = provider_reason_summary(
            self._response(
                400,
                json={
                    "message": "duration 12 is not supported",
                    "input": {"prompt": "一段很长的分镜提示词" * 30},
                },
            )
        )
        assert summary == "duration 12 is not supported"

    def test_digs_into_the_nested_error_object(self):
        summary = provider_reason_summary(
            self._response(422, json={"error": {"code": 1013, "message": "reference image unreadable"}})
        )
        assert summary == "1013: reference image unreadable"

    def test_reads_the_first_of_an_error_list(self):
        # Runware's 4xx body (YouReel 2026-11-28: the reason was lost and only "HTTP 400" reached the user)
        summary = provider_reason_summary(
            self._response(
                400,
                json={"errors": [{"code": "invalidPixels", "message": "Invalid image pixels. Total pixels (width x height) "
                                  "must be between 921600 and 4624220.", "parameter": "width", "taskType": "imageInference"}]},
            )
        )
        assert summary == ("invalidPixels: Invalid image pixels. Total pixels (width x height) must be between 921600 "
                           "and 4624220.")
        assert provider_reason_summary(self._response(400, json={"errors": []})) is None

    def test_does_not_fall_back_to_json_that_only_echoes_the_prompt(self):
        summary = provider_reason_summary(
            self._response(400, json={"error": {"code": "Rejected", "input": {"prompt": "FULL_PROMPT"}}})
        )
        assert summary is None

    def test_falls_back_to_the_raw_body_when_no_message_field(self):
        summary = provider_reason_summary(self._response(403, text="  Forbidden\n by  policy  "))
        assert summary == "Forbidden by policy"

    def test_strips_signed_urls_and_masks_credentials(self):
        summary = provider_reason_summary(
            self._response(
                400,
                json={
                    "message": (
                        "cannot fetch https://oss.test/o.png?X-Amz-Signature=deadbeef&X-Amz-Date=1 "
                        'with api_key="sk-proj-abcdefgh12345678"'
                    )
                },
            )
        )
        assert summary is not None
        assert "https://oss.test/o.png" in summary
        assert "X-Amz-Signature" not in summary
        assert "deadbeef" not in summary
        assert "sk-proj-abcdefgh12345678" not in summary

    @pytest.mark.parametrize("url", ["//oss.test/o.png", "oss.test/o.png"])
    def test_strips_query_from_signed_urls_without_a_scheme(self, url: str):
        summary = provider_reason_summary(
            self._response(
                400,
                json={"message": f"cannot fetch {url}?X-Amz-Credential=AKIASECRET&X-Amz-Signature=deadbeef"},
            )
        )
        assert summary == f"cannot fetch {url}"

    def test_truncates_at_the_summary_budget_with_a_marker(self):
        summary = provider_reason_summary(self._response(400, json={"message": "x" * 900}))
        assert summary is not None
        assert len(summary) == PROVIDER_REASON_MAX_CHARS
        assert summary.endswith("…")

    def test_returns_none_for_server_errors_and_empty_bodies(self):
        assert provider_reason_summary(self._response(500, json={"message": "boom"})) is None
        assert provider_reason_summary(self._response(400, text="   ")) is None

    @pytest.mark.parametrize("status", [401, 407])
    def test_returns_none_for_credential_errors(self, status: int):
        # An auth-failure body is about credentials, and upstream often echoes the whole key in the sentence; such reasons are not passed through.
        assert (
            provider_reason_summary(
                self._response(status, json={"message": "Incorrect API key provided: vda_live_SECRET"})
            )
            is None
        )

    def test_masks_a_credential_echoed_in_prose(self):
        summary = provider_reason_summary(
            self._response(400, json={"message": "Incorrect API key provided: vda_live_SECRET"})
        )
        assert summary is not None
        assert "vda_live_SECRET" not in summary


def _make_operational_error(msg: str) -> OperationalError:
    """Build a sqlalchemy OperationalError (params/orig/connection are only signature placeholders)."""
    return OperationalError(msg, params=None, orig=Exception(msg))


class TestPersistJobIdRetry:
    """persist_provider_job_id retries on transient DB errors + structured logging."""

    async def test_retries_on_sqlite_locked(self, caplog):
        """First 2 attempts OperationalError -> 3rd succeeds; retry actually runs 3 times."""
        attempts = 0

        async def _flaky_persist(_tid: str, _job: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise _make_operational_error("database is locked")

        class _FakeQueue:
            async def persist_provider_job_id(
                self, tid: str, job_id: str, *, endpoint: str | None = None, base_url: str | None = None
            ) -> None:
                await _flaky_persist(tid, job_id)

        fake_queue = _FakeQueue()

        with (
            patch("lib.generation.generation_queue.get_generation_queue", return_value=fake_queue),
            bounded_poll_clock(),
            caplog.at_level(logging.INFO, logger="lib.backends.backend_runtime"),
        ):
            await persist_provider_job_id("task-1", "job-1", provider="openai")

        assert attempts == 3
        assert any("provider_job_id persisted" in r.message for r in caplog.records)

    async def test_terminal_failure_logs_structured(self, caplog):
        """All retries fail -> logger.error records the three keys task_id / provider / job_id + re-raise."""

        async def _always_fail(_tid: str, _job: str) -> None:
            raise _make_operational_error("database is locked")

        class _FailingQueue:
            async def persist_provider_job_id(
                self, tid: str, job_id: str, *, endpoint: str | None = None, base_url: str | None = None
            ) -> None:
                await _always_fail(tid, job_id)

        fake_queue = _FailingQueue()

        with (
            patch("lib.generation.generation_queue.get_generation_queue", return_value=fake_queue),
            bounded_poll_clock(),
            caplog.at_level(logging.ERROR, logger="lib.backends.backend_runtime"),
            pytest.raises(OperationalError),
        ):
            await persist_provider_job_id("task-X", "job-X", provider="ark")

        terminal = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert terminal, "expected logger.error call"
        msg = terminal[-1].message
        assert "task_id=task-X" in msg
        assert "provider=ark" in msg
        assert "job_id=job-X" in msg

    async def test_no_retry_for_value_error(self):
        """ValueError is not in retryable_errors -> raised immediately, retry tries only once."""
        attempts = 0

        async def _bad(_tid: str, _job: str) -> None:
            nonlocal attempts
            attempts += 1
            raise ValueError("not retryable")

        class _BadQueue:
            async def persist_provider_job_id(
                self, tid: str, job_id: str, *, endpoint: str | None = None, base_url: str | None = None
            ) -> None:
                await _bad(tid, job_id)

        fake_queue = _BadQueue()

        with (
            patch("lib.generation.generation_queue.get_generation_queue", return_value=fake_queue),
            bounded_poll_clock(),
            pytest.raises(ValueError, match="not retryable"),
        ):
            await persist_provider_job_id("task-V", "job-V", provider="newapi")

        assert attempts == 1

    async def test_no_retry_for_value_error_with_transient_string(self):
        """A business exception must not be swallowed and retried by the string fallback, even if its message contains ``timed out`` / ``503``.

        `should_retry` falls back to RETRYABLE_STATUS_PATTERNS substring matching when isinstance does not match,
        so `retry_if=lambda e: isinstance(e, _PERSIST_RETRYABLE_ERRORS)` must be passed explicitly to judge strictly by type.
        """
        attempts = 0

        async def _bad(_tid: str, _job: str) -> None:
            nonlocal attempts
            attempts += 1
            raise ValueError("Connection timed out: rate limited at upstream")

        class _BadQueue:
            async def persist_provider_job_id(
                self, tid: str, job_id: str, *, endpoint: str | None = None, base_url: str | None = None
            ) -> None:
                await _bad(tid, job_id)

        fake_queue = _BadQueue()

        with (
            patch("lib.generation.generation_queue.get_generation_queue", return_value=fake_queue),
            bounded_poll_clock(),
            pytest.raises(ValueError, match="timed out"),
        ):
            await persist_provider_job_id("task-T", "job-T", provider="gemini")

        assert attempts == 1, "expects no string-fallback retry for ValueError"


class TestProviderJobIdPersistenceMixin:
    """Persistence funnel of submit-poll video backends: one unified call site handles the None check + write-back + fail-fast."""

    def _backend(self) -> ProviderJobIdPersistenceMixin:
        # A bare mixin instance is enough -- _persist_provider_job_id does not depend on any subclass state.
        return ProviderJobIdPersistenceMixin()

    def _request(self, *, task_id: str | None) -> VideoGenerationRequest:
        return VideoGenerationRequest(prompt="p", output_path=Path("/tmp/out.mp4"), task_id=task_id)

    async def test_worker_path_persists_via_module_helper(self):
        """The worker path (non-empty task_id) delegates via the unified point to the module-level persist_provider_job_id."""
        with captured_provider_job_ids() as persisted:
            await self._backend()._persist_provider_job_id(
                self._request(task_id="local-task-1"), "job-1", provider="ark"
            )
        assert persisted == [
            {
                "task_id": "local-task-1",
                "job_id": "job-1",
                "provider": "ark",
                "endpoint": None,
                "base_url": None,
            }
        ]

    async def test_worker_path_persists_execution_endpoint(self):
        """The endpoint injected by the custom-provider wrapper is stored with job_id, so resume can check whether the protocol was swapped."""
        request = self._request(task_id="local-task-1")
        request.execution_endpoint = "openai-video"
        with captured_provider_job_ids() as persisted:
            await self._backend()._persist_provider_job_id(request, "job-1", provider="ark")
        assert [(r["endpoint"], r["base_url"]) for r in persisted] == [("openai-video", None)]

    async def test_worker_path_persists_backend_domain_when_builtin(self):
        """Built-in providers: the backend passes the actual request domain -> stored in the domain column for resume replay; the protocol flag stays empty."""
        with captured_provider_job_ids() as persisted:
            await self._backend()._persist_provider_job_id(
                self._request(task_id="local-task-1"),
                "job-1",
                provider="dashscope",
                endpoint="https://maas.example.com/api/v1",
            )
        assert [(r["endpoint"], r["base_url"]) for r in persisted] == [(None, "https://maas.example.com/api/v1")]

    async def test_execution_endpoint_and_backend_domain_land_in_separate_columns(self):
        """Custom providers: the protocol flag goes in the endpoint slot for comparison, the domain in the base_url slot for replay; neither overwrites the other."""
        request = self._request(task_id="local-task-1")
        request.execution_endpoint = "dashscope-video"
        with captured_provider_job_ids() as persisted:
            await self._backend()._persist_provider_job_id(
                request, "job-1", provider="dashscope", endpoint="https://maas.example.com/api/v1"
            )
        assert [(r["endpoint"], r["base_url"]) for r in persisted] == [
            ("dashscope-video", "https://maas.example.com/api/v1")
        ]

    async def test_non_worker_path_skips_persist(self):
        """Non-worker paths (grid / direct generation / tests, task_id=None) skip persistence and do not touch the DB."""
        with captured_provider_job_ids() as persisted:
            await self._backend()._persist_provider_job_id(self._request(task_id=None), "job-1", provider="ark")
        assert persisted == []

    async def test_persist_failure_propagates_fail_fast(self):
        """A persistence failure raises the original exception; the worker's finally marks it failed (fail-fast, not swallowed)."""
        boom = _make_operational_error("database is locked")
        with (
            captured_provider_job_ids(fail=boom),
            pytest.raises(OperationalError),
        ):
            await self._backend()._persist_provider_job_id(
                self._request(task_id="local-task-1"), "job-1", provider="gemini"
            )


class TestRedirectMethodRewrite:
    """Method rewrite rules when following redirects, same as httpx / RFC 9110."""

    @pytest.mark.parametrize(
        ("status_code", "method", "expected"),
        [
            (303, "POST", True),
            (303, "PUT", True),
            (303, "HEAD", False),
            (301, "POST", True),
            (302, "POST", True),
            # PUT keeps its method and body on 301/302: rewriting would make the endpoint receive a request with a completely different meaning.
            (301, "PUT", False),
            (302, "PUT", False),
            (307, "POST", False),
            (308, "POST", False),
        ],
    )
    def test_rewrite_rule(self, status_code: int, method: str, expected: bool):
        assert _rewrites_to_get(status_code, method) is expected


class TestScopedCredentialRedirect:
    """Scope of the data carried along when ``request_with_scoped_credentials`` follows hop by hop."""

    @pytest.mark.parametrize("status", [307, 308])
    async def test_a_cross_origin_hop_forwards_neither_credentials_nor_the_body(self, status: int):
        """307 / 308 keep the method, but neither the body nor the credentials leave the credential scope."""
        with capture_http() as router:
            router.post("https://relay.test/submit").mock(
                return_value=httpx.Response(status, headers={"Location": "https://other.test/submit"})
            )
            target = router.post("https://other.test/submit").mock(return_value=httpx.Response(200, json={"ok": True}))
            async with httpx.AsyncClient() as client:
                response = await request_with_scoped_credentials(
                    client,
                    "POST",
                    "https://relay.test/submit",
                    headers={"X-API-Key": "secret"},
                    json={"prompt": "paper boat"},
                )

        assert response.status_code == 200
        request = only_request(target)
        assert request.method == "POST"
        assert request.content == b""
        assert "x-api-key" not in request.headers

    @pytest.mark.parametrize("status", [307, 308])
    async def test_a_same_origin_hop_keeps_the_method_body_and_credentials(self, status: int):
        with capture_http() as router:
            router.post("https://relay.test/submit").mock(
                return_value=httpx.Response(status, headers={"Location": "/submit/"})
            )
            target = router.post("https://relay.test/submit/").mock(return_value=httpx.Response(200, json={"ok": True}))
            async with httpx.AsyncClient() as client:
                response = await request_with_scoped_credentials(
                    client,
                    "POST",
                    "https://relay.test/submit",
                    headers={"X-API-Key": "secret"},
                    json={"prompt": "paper boat"},
                )

        assert response.status_code == 200
        request = only_request(target)
        assert request.method == "POST"
        assert request_json(request) == {"prompt": "paper boat"}
        assert request.headers["x-api-key"] == "secret"


class TestWithArtifactRetry:
    async def test_single_slow_attempt_is_cut_off_at_max_wait(self):
        """A fetch that takes forever to return must still be bound by the wall-clock limit -- poll_with_retry only checks the budget after a return.

        The check does not rely on real waiting: the budget is 0 and the fetch blocks on an event that is never set, so the deadline arrives at once.
        """
        never_ready = asyncio.Event()

        async def never_returns() -> None:
            await never_ready.wait()

        with pytest.raises(TimeoutError):
            await with_artifact_retry(never_returns, label="slow", max_wait=0)

        assert not never_ready.is_set()


_LIMIT = 64 * 1024 * 1024


class TestStreamToFile:
    async def test_writes_body_and_leaves_no_partial_file(self, tmp_path: Path):
        output = tmp_path / "nested" / "out.mp4"
        payload = b"x" * (9 * 1024 * 1024)

        with capture_http() as router:
            router.get("https://cdn.test/a.mp4").mock(return_value=httpx.Response(200, content=payload))
            async with httpx.AsyncClient() as client:
                await stream_to_file(client, "https://cdn.test/a.mp4", output, max_bytes=_LIMIT)

        assert output.read_bytes() == payload
        assert not (output.parent / f"{output.name}.part").exists()

    async def test_redirect_without_location_is_not_written_as_the_artifact(self, tmp_path: Path):
        """raise_for_status lets 3xx through: without Location there is nowhere to go, and a redirect body must not be saved as the final video."""
        output = tmp_path / "out.mp4"

        with capture_http() as router:
            router.get("https://relay.test/a.mp4").mock(return_value=httpx.Response(302, content=b"not a video"))
            async with httpx.AsyncClient() as client:
                with pytest.raises(RuntimeError, match="redirect without a Location header"):
                    await stream_to_file(
                        client,
                        "https://relay.test/a.mp4",
                        output,
                        max_bytes=_LIMIT,
                        headers={"X-API-Key": "secret"},
                        credential_origin=url_origin("https://relay.test"),
                    )

        assert not output.exists()

    async def test_failed_download_leaves_the_artifact_path_untouched(self, tmp_path: Path):
        output = tmp_path / "out.mp4"

        with capture_http() as router:
            router.get("https://cdn.test/a.mp4").mock(return_value=httpx.Response(404, text="gone"))
            async with httpx.AsyncClient() as client:
                with pytest.raises(httpx.HTTPStatusError):
                    await stream_to_file(client, "https://cdn.test/a.mp4", output, max_bytes=_LIMIT)

        assert not output.exists()
        assert not (tmp_path / f"{output.name}.part").exists()

    async def test_body_over_limit_is_aborted_without_leftovers(self, tmp_path: Path):
        output = tmp_path / "out.mp4"

        with capture_http() as router:
            router.get("https://cdn.test/a.mp4").mock(
                return_value=httpx.Response(200, headers={"Content-Length": "8"}, content=b"x" * 65)
            )
            async with httpx.AsyncClient() as client:
                with pytest.raises(ArtifactTooLargeError):
                    await stream_to_file(client, "https://cdn.test/a.mp4", output, max_bytes=64)

        assert not output.exists()
        assert not (tmp_path / f"{output.name}.part").exists()

    async def test_error_response_body_is_read_up_to_the_error_limit(self, tmp_path: Path):
        output = tmp_path / "out.mp4"

        with capture_http() as router:
            router.get("https://cdn.test/a.mp4").mock(
                return_value=httpx.Response(500, content=b"e" * (ERROR_BODY_MAX_BYTES * 4))
            )
            async with httpx.AsyncClient() as client:
                with pytest.raises(httpx.HTTPStatusError) as excinfo:
                    await stream_to_file(client, "https://cdn.test/a.mp4", output, max_bytes=_LIMIT)

        assert excinfo.value.response.status_code == 500
        assert len(excinfo.value.response.content) == ERROR_BODY_MAX_BYTES


class TestDownloadVideoDestination:
    async def test_redirect_to_link_local_is_rejected_without_retry(self, tmp_path: Path):
        output = tmp_path / "out.mp4"

        with capture_http() as router:
            first = router.get("http://203.0.113.7/a.mp4").mock(
                return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/"})
            )
            target = router.get("http://169.254.169.254/latest/").mock(return_value=httpx.Response(200))
            with pytest.raises(ArtifactDestinationRejectedError):
                await download_video("http://203.0.113.7/a.mp4", output, label="test")

        assert first.call_count == 1
        assert target.call_count == 0
        assert not output.exists()

    async def test_resumable_download_keeps_destination_rejection_terminal(self, tmp_path: Path):
        # A non-compliant destination does not change on a retried fetch, so no retryable-download ArtifactDownloadError is raised.
        with capture_http() as router:
            target = router.get("http://169.254.169.254/a.mp4").mock(return_value=httpx.Response(200))
            with pytest.raises(ArtifactDestinationRejectedError):
                await download_resumable_video("http://169.254.169.254/a.mp4", tmp_path / "out.mp4", label="test")

        assert target.call_count == 0

    async def test_resumable_download_keeps_size_limit_terminal(self, tmp_path: Path):
        with capture_http() as router:
            router.get("https://cdn.test/a.mp4").mock(
                return_value=httpx.Response(200, headers={"Content-Length": str(VIDEO_ARTIFACT_MAX_BYTES + 1)})
            )
            with pytest.raises(ArtifactTooLargeError):
                await download_resumable_video("https://cdn.test/a.mp4", tmp_path / "out.mp4", label="test")

        assert not (tmp_path / "out.mp4").exists()


class TestRecordingPoll:
    """Poll trace: written on every response received, before interpreting status and errors."""

    @staticmethod
    def _request(recorded: list[tuple[str, object]]) -> VideoGenerationRequest:
        async def _record(stage: ProviderResponseStage, body: object) -> None:
            recorded.append((stage, body))

        return VideoGenerationRequest(
            prompt="p",
            output_path=Path("out.mp4"),
            task_id="task-R",
            on_provider_response=_record,
        )

    async def test_terminal_failure_body_is_recorded_before_it_raises(self):
        """A terminal failure is raised by is_failed inside poll_with_retry; the trace must still get that response body."""
        recorded: list[tuple[str, object]] = []
        body = {"status": "failed", "error": "provider said no"}

        with pytest.raises(RuntimeError, match="provider said no"):
            await poll_with_retry(
                poll_fn=recording_poll(AsyncMock(return_value=body), self._request(recorded)),
                is_done=lambda r: r["status"] == "failed",
                is_failed=lambda r: r.get("error"),
                poll_interval=1,
                max_wait=60,
                clock=_FakeClock(),
            )

        assert recorded == [("poll", body)]

    async def test_http_error_response_body_is_recorded(self):
        """A 4xx/5xx response raised by poll_fn itself is likewise the call that needs diagnosing."""
        recorded: list[tuple[str, object]] = []
        response = httpx.Response(500, json={"detail": "boom"}, request=httpx.Request("GET", "https://x/t"))
        error = httpx.HTTPStatusError("500", request=response.request, response=response)

        with pytest.raises(httpx.HTTPStatusError):
            await recording_poll(AsyncMock(side_effect=error), self._request(recorded))()

        assert recorded == [("poll", {"detail": "boom"})]

    async def test_non_json_http_error_body_is_recorded_as_text(self):
        recorded: list[tuple[str, object]] = []
        response = httpx.Response(502, text="<html>gateway</html>", request=httpx.Request("GET", "https://x/t"))
        error = httpx.HTTPStatusError("502", request=response.request, response=response)

        with pytest.raises(httpx.HTTPStatusError):
            await recording_poll(AsyncMock(side_effect=error), self._request(recorded))()

        assert recorded == [("poll", "<html>gateway</html>")]

    async def test_result_response_uses_requested_stage(self):
        recorded: list[tuple[str, object]] = []

        await recording_poll(
            AsyncMock(return_value={"video_url": "https://cdn.test/video.mp4"}),
            self._request(recorded),
            stage="result",
        )()

        assert recorded == [("result", {"video_url": "https://cdn.test/video.mp4"})]

    async def test_diagnostic_write_failure_does_not_fail_the_generation(self):
        """When the trace column cannot be written the task proceeds as usual -- a generation the provider accepted does not fail over diagnostic data."""
        request = VideoGenerationRequest(
            prompt="p",
            output_path=Path("out.mp4"),
            task_id="task-R",
            on_provider_response=AsyncMock(side_effect=OperationalError("stmt", {}, Exception("locked"))),
        )

        assert await recording_poll(AsyncMock(return_value={"status": "ok"}), request)() == {"status": "ok"}


class TestResumeExpiryGate:
    """Resume polling gate: only a 404 during resume becomes ResumeExpiredError; other exceptions and the new-submit path pass through unchanged."""

    async def test_resume_404_becomes_resume_expired(self):
        gated = resume_expiry_gate(AsyncMock(side_effect=_http_status_error(404)), resume_job_id="job-1", provider="p")

        with pytest.raises(ResumeExpiredError) as ei:
            await gated()

        assert (ei.value.job_id, ei.value.provider) == ("job-1", "p")

    async def test_resume_non_404_propagates(self):
        gated = resume_expiry_gate(AsyncMock(side_effect=_http_status_error(503)), resume_job_id="job-1", provider="p")

        with pytest.raises(httpx.HTTPStatusError):
            await gated()

    async def test_submit_path_404_propagates_for_retry(self):
        gated = resume_expiry_gate(AsyncMock(side_effect=_http_status_error(404)), resume_job_id=None, provider="p")

        with pytest.raises(httpx.HTTPStatusError) as ei:
            await gated()

        assert should_retry_poll(ei.value) is True
