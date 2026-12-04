"""Shared exceptions for provider HTTP failures: redacted status errors, artifact fetch failures and submit ambiguous state.

Independent of the backend layer: shared modules below the backends such as ``lib.backends.vidu_shared`` also raise
redacted status errors, and placing them in some backend package would make those modules downstream of the backend
layer; likewise ``lib.billing.call_failure`` (the ledger layer's failure classification) -- it recognizes "download
failure" by exception type, and the ledger layer is below the backend layer.
"""

from __future__ import annotations

import httpx

from lib.infra.retry import NonRetryableError


class TextWaitTimeout(NonRetryableError):
    code = "text_wait_timeout"

    def __init__(self):
        self.params: dict[str, str] = {}
        super().__init__("Local waiting has ended, but the provider may still complete the request and charge for it. Check the result before retrying")


class ProviderRejectedError(httpx.HTTPStatusError):
    """Upstream deterministic 4xx rejection, optionally carrying a redacted, truncated rejection reason summary.

    Still an ``httpx.HTTPStatusError``: retry predicates and existing ``except httpx.HTTPStatusError`` branches judge by
    status_code as usual; it only adds a ``provider_reason`` for the persisting side to pick up separately -- the summary
    is upstream original text, stored separately from localized copy, so the read side can show it verbatim rather than
    stuffing it into a translation template.

    The summary may be absent (empty response body, auth status codes not passed through, no fields recognized); then
    ``provider_reason`` is ``None``: the rejection itself must still be persisted in structured form, otherwise the read
    side doesn't get the status code and the follow-up action "fix the input".
    """

    def __init__(
        self,
        message: str,
        *,
        request: httpx.Request,
        response: httpx.Response,
        provider_reason: str | None = None,
    ) -> None:
        super().__init__(message, request=request, response=response)
        self.provider_reason = provider_reason


class AmbiguousGatewaySubmitError(httpx.HTTPStatusError):
    code = "submit_gateway_ambiguous"

    def __init__(self, exc: httpx.HTTPStatusError) -> None:
        self.params = {"status": exc.response.status_code}
        super().__init__(_redacted_message(exc), request=exc.request, response=exc.response)


class ArtifactDownloadError(RuntimeError):
    """The provider task succeeded and only the artifact download was exhausted; fetching can be retried by continuing the original task."""

    code = "artifact_download_failed"

    def __init__(self, *, detail: str) -> None:
        self.params = {"detail": detail}
        super().__init__(detail)


class AmbiguousSubmitError(RuntimeError):
    """Ambiguous-state failure during create/submit (non-idempotent "create + bill").

    The request may already have reached the server and been persisted + billed, but the response was lost in transit
    (ReadTimeout, write timeout, connection dropped midway, RemoteProtocolError, etc.). Retrying automatically would create
    duplicate tasks + duplicate billing, so it is not retried and fails terminally; error_message carries a
    ``[create_ambiguous]`` prefix prompting ops to confirm the task status on the provider side before retrying manually
    (consistent with the ``[restart_lost]`` / ``[resume_unsupported]`` precedent of "rather retry manually than bill twice";
    agent-facing, exempt from i18n).
    """

    def __init__(self, *, provider: str, message: str = "") -> None:
        self.provider = provider
        super().__init__(
            message
            or f"[create_ambiguous] {provider}: the create request may have reached the server but the response was lost"
            " (read timeout / connection dropped); not retried automatically to avoid a duplicate task and duplicate billing. "
            "Check the task status with the provider, then retry manually"
        )


def redacted_status_error(exc: httpx.HTTPStatusError, *, provider_reason: str | None = None) -> httpx.HTTPStatusError:
    """The same response with a message that contains no query string or userinfo.

    ``raise_for_status`` writes the whole request URL into the exception message, and backends that pass credentials in the
    query would render the api_key in that URL; a Basic-auth-style base_url also leaves the password in the userinfo part;
    that message ends up via ``str(exc)`` in ``task.error_message``, logs and API responses.
    Type and ``response`` are kept as is, so retry predicates judge by status_code as usual.

    A non-empty ``provider_reason`` turns it into :class:`ProviderRejectedError`; when the summary is absent but it really is
    a rejected submit, construct that subclass directly with :func:`provider_rejected_error`.
    """
    if provider_reason:
        return provider_rejected_error(exc, provider_reason=provider_reason)
    return httpx.HTTPStatusError(_redacted_message(exc), request=exc.request, response=exc.response)


def provider_rejected_error(exc: httpx.HTTPStatusError, *, provider_reason: str | None) -> ProviderRejectedError:
    """Deterministic 4xx submit rejection: the same response with a message containing no query string or userinfo; the summary may be absent.

    Used whether or not there is a summary: the read side recognizes "rejected" by exception type and renders localized
    copy plus FIX_INPUT accordingly; routing only by whether a summary exists would make empty response bodies and
    non-passed-through auth failures fall back to a bare status line.
    """
    return ProviderRejectedError(
        _redacted_message(exc), request=exc.request, response=exc.response, provider_reason=provider_reason
    )


def _redacted_message(exc: httpx.HTTPStatusError) -> str:
    # Strip userinfo along with the query string: base_url can be entered by the user, and when written as https://user:pw@host the password is
    # in the authority part; httpx keeps it as is, and this message would end up in task.error_message and be returned with the task list.
    return f"{exc.response.status_code} response for {exc.request.url.copy_with(query=None, userinfo=b'')}"


def raise_for_status_redacted(response: httpx.Response) -> None:
    """Validate the response status; on failure raise an ``HTTPStatusError`` without query string or userinfo."""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise redacted_status_error(exc) from None
