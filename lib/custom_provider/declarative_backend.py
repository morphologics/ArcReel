"""Declarative JSON submit/poll call channel: a media-agnostic runtime engine, and the video backend assembled on top of it.

Lives in ``lib.custom_provider`` rather than ``lib.backends.video_backends``: this backend's input is the custom call
endpoint definition format, and reading definitions needs the template engine and response extraction, while the layering
contract (``pyproject.toml`` ``[tool.importlinter]``) does not allow the backend layer to depend back on
``lib.custom_provider``. The direction matches ``endpoints.py`` assembling the vendors' backends: upper layers consume lower
layers, and lower layers do not know declarative definitions exist.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable, Collection, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from arcreel_catalog_core import CatalogEntry
from arcreel_market_core.endpoint_definition import (
    AssetData,
    JsonPathEvaluationError,
    RenderedRequest,
    TemplateRenderError,
    build_context,
    definition_media_type,
    encode_inputs,
    extract_value,
    map_status,
    normalize_extract_spec,
    render_request,
)
from arcreel_market_core.validation_messages import ValidationMessage
from arcreel_market_core.video_backend_contract import (
    ProviderJobStatus,
    ProviderResponseStage,
    ResumeExpiredError,
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
    VideoGenerationResult,
)
from lib.backends.artifact_download_guard import VIDEO_ARTIFACT_MAX_BYTES, artifact_http_client
from lib.backends.backend_runtime import (
    ProviderJobIdPersistenceMixin,
    faststart_video_artifact,
    notify_provider_response_to,
    poll_with_retry,
    read_reference_images,
    read_video_image_slots,
    request_with_scoped_credentials,
    should_retry_poll,
    should_retry_submit,
    stream_to_file,
    submit_post,
    url_origin,
    with_artifact_retry,
)
from lib.backends.http_status_errors import redacted_status_error
from lib.backends.image_errors import ImageCapabilityError
from lib.backends.video_backends.metering import video_usage
from lib.billing.metering import Usage
from lib.config.url_utils import strip_base_url_version
from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES, PathOverrides, raw_base_url
from lib.db.repositories.usage_repo import MAX_BILLED_DURATION_SECONDS
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import NonRetryableError, retry_async
from lib.infra.validation_messages import default_translate

_HTTP_TIMEOUT_SECONDS = 60
logger = logging.getLogger(__name__)


def _url_without_auth_query(rendered: RenderedRequest) -> str:
    """URL for logs: credentials in ``auth.query`` are plaintext parameters, removed entirely before writing to logs.

    ``format_kwargs_for_log`` masks by key name; a URL is a single string, so the credentials inside it cannot be masked. The
    render result lists ``auth_query`` separately, and these parameters are removed from the query string by it before logging.
    """
    if not rendered.auth_query:
        return rendered.url
    head, separator, query = rendered.url.partition("?")
    if not separator:
        return rendered.url
    secrets = {quote(name, safe="") for name in rendered.auth_query}
    kept = [item for item in query.split("&") if item.partition("=")[0] not in secrets]
    return f"{head}?{'&'.join(kept)}" if kept else head


#: Strings longer than this and made up entirely of base64 characters are treated as asset digests. Real prompts contain spaces and punctuation and won't match.
_BASE64_LOG_THRESHOLD = 256
_BASE64_PATTERN = re.compile(r"[A-Za-z0-9+/=\r\n]+")


def _asset_payloads(context: Mapping[str, object]) -> frozenset[str]:
    """Asset values encoded by one render. Logs use them to strip assets by source rather than guessing by size: a 1×1 PNG
    encodes shorter than any threshold, and judging by length would write the whole string into the log.
    """
    inputs = context.get("inputs")
    if not isinstance(inputs, Mapping):
        return frozenset()
    payloads: set[str] = set()
    for value in inputs.values():
        candidates = value if isinstance(value, list) else [value]
        payloads.update(item for item in candidates if isinstance(item, str) and item)
    return frozenset(payloads)


def _body_for_log(value: object, assets: frozenset[str]) -> object:
    """Request body for logs: assets with ``encoding: "base64"`` render as bare base64 strings, which the generic formatter cannot
    recognize (data URIs have a recognizable prefix, bare strings don't); even truncated, a recoverable prefix of user media would still be logged.

    Stripping by source comes first: ``assets`` are the asset values encoded by the same render; wherever one appears in a string
    that whole span is replaced, regardless of length, and the whole string need not be equal: definitions may splice assets into
    mixed text like ``"prefix{{ inputs.first_frame }}"`, a shape that is neither equal nor passes the pure-base64 fallback.
    Longer values are replaced first, so shorter values don't eat part of a longer one first.

    The shape fallback is left for strings that match no asset value (e.g. the definition concatenated after rendering); real
    prompts contain spaces and punctuation and won't match.
    """
    if isinstance(value, str):
        redacted = value
        for payload in sorted(assets, key=len, reverse=True):
            redacted = redacted.replace(payload, f"<asset:{len(payload)} chars>")
        if redacted != value:
            return redacted
        if len(value) >= _BASE64_LOG_THRESHOLD and _BASE64_PATTERN.fullmatch(value):
            return f"<base64:{len(value)} chars>"
        return value
    if isinstance(value, list):
        return [_body_for_log(item, assets) for item in value]
    if isinstance(value, dict):
        return {key: _body_for_log(item, assets) for key, item in value.items()}
    return value


def _headers_with_auth_masked(headers: Mapping[str, str], auth: Mapping[str, Any] | None) -> dict[str, str]:
    """Headers for logs: ``auth.headers`` allows any name (e.g. ``Ocp-Apim-Subscription-Key``), which
    ``format_kwargs_for_log``'s generic sensitive words cannot mask, so the key names declared by the definition are masked entirely.
    """
    auth_names = {name.lower() for name in (auth or {}).get("headers", {})}
    return {name: "***" if name.lower() in auth_names else value for name, value in headers.items()}


REQUEST_SECTIONS = ("submit", "poll", "result")
_VERSIONED_BASE_URL = re.compile(r"^\s*\{\{\s*base_url\s*\}\}/v\d")


def request_urls(definition: Mapping[str, Any]) -> list[str]:
    """URL templates of the definition's three request sections; absent sections are skipped.

    Checks related to base_url (whether it is required, whether to strip the version segment) are computed over the whole
    definition: a definition whose submit hard-codes an absolute address while only poll references base_url is valid, and
    looking only at submit would disconnect the check from the URLs actually sent.
    """
    urls: list[str] = []
    for section in REQUEST_SECTIONS:
        node = definition.get(section)
        if isinstance(node, Mapping):
            urls.append(str(node.get("url", "")))
    return urls


def strips_base_url_version(definition: Mapping[str, Any]) -> bool:
    """When a request in the definition starts with ``{{ base_url }}`` plus an explicit version segment, the configured trailing version segment must be stripped."""
    return any(_VERSIONED_BASE_URL.match(url) for url in request_urls(definition))


def normalize_declarative_base_url(base_url: str, definition: Mapping[str, Any]) -> str:
    """Add a scheme + remove the trailing slash; when the definition has an explicit version path, strip the configured trailing version segment to avoid producing ``/v1/v2``.

    A bare domain without a scheme (e.g. ``api.aimlapi.com``) gets ``https://``: httpx rejects relative URLs without a scheme,
    and existing custom providers' ``base_url`` is an unconstrained string. Preview and real sending share this one
    normalization: diverging would make the URL shown in preview differ from the one actually submitted.
    """
    stripped = base_url.strip().rstrip("/")
    if stripped and "://" not in stripped:
        stripped = f"https://{stripped}"
    if strips_base_url_version(definition):
        return strip_base_url_version(stripped)
    return stripped


#: Domain variable that overridden sections reference in the template: the provider's base_url as entered.
OVERRIDE_BASE_URL = "override_base_url"


def apply_path_overrides(definition: Mapping[str, Any], path_overrides: PathOverrides) -> Mapping[str, Any]:
    """Replace the URL of overridden request sections with "base_url as entered + override path", keeping everything else as is."""
    if not path_overrides:
        return definition
    rewritten = dict(definition)
    for section, path in path_overrides.items():
        node = definition.get(section)
        if isinstance(node, Mapping):
            rewritten[section] = {**node, "url": f"{{{{ {OVERRIDE_BASE_URL} }}}}{path}"}
    return rewritten


class DeclarativeRuntimeError(RuntimeError):
    """Declarative definition execution failed; carries a persistable, localized stable error code."""

    def __init__(self, code: str, *, detail: str | ValidationMessage) -> None:
        self.code = code
        self.params = {
            "detail": {"key": detail.key, "params": dict(detail.params)}
            if isinstance(detail, ValidationMessage)
            else detail
        }
        super().__init__(detail.render(default_translate) if isinstance(detail, ValidationMessage) else detail)


@dataclass(frozen=True)
class JobState:
    """The media-agnostic part read from one provider response per the definition: status, error and second-fetch id."""

    body: object
    status: ProviderJobStatus
    #: Status string as reported by the provider. ``None`` when the status was decided by ``failure`` or given by the caller.
    provider_status: str | None
    error: str | None
    result_id: str | None


def _failure_reason(state: JobState) -> str:
    """Reason shown to the user when the provider reports failure: prefer the error message read by the definition; otherwise report the provider's raw status.

    The status mapping folds ``failed`` / ``cancelled`` and the like into the same ``failed`` level; reporting only "provider
    reported failure" can't tell whether the provider rejected it or the task was cancelled.
    """
    if state.error:
        return state.error
    if state.provider_status:
        return f"provider reported failure (status: {state.provider_status})"
    return "provider reported failure"


@dataclass(frozen=True)
class ProviderState(JobState):
    """Read result of a video definition: adds the artifact URL and billed duration on top of :class:`JobState`."""

    video_url: str | None
    duration_seconds: int | None
    #: What the provider says the call cost, in US dollars (``extract.cost_usd``); ``None`` when not reported.
    cost_usd: float | None = None


@contextmanager
def response_extract_guard() -> Generator[None]:
    """Turn evaluation failures while reading responses per ``extract`` into stable error codes, shared by the read functions of each media type."""
    try:
        yield
    except JsonPathEvaluationError as exc:
        raise DeclarativeRuntimeError("declarative_response_extract_failed", detail=exc.message) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise DeclarativeRuntimeError("declarative_response_extract_failed", detail=str(exc)) from exc


def extract_job_status(
    body: object,
    extract: Mapping[str, Any],
    *,
    status_map: Mapping[str, str] | None = None,
    status: ProviderJobStatus | None = None,
) -> tuple[ProviderJobStatus, str | None]:
    """Read task status per ``extract``'s ``status`` / ``failure``: any ``failure`` match is judged failed.

    Returns the status level and the provider's raw status string; the raw string is given only when the level was mapped from
    it. When ``status`` is given (the second-fetch section can only be sent after poll judged success), the status path is not read.
    """
    failure = extract_value(extract["failure"], body) if "failure" in extract else None
    if status is not None:
        return (ProviderJobStatus.FAILED if failure is not None else status), None
    raw = extract_value(extract.get("status"), body)
    mapped = map_status(raw, status_map)
    if failure is not None:
        return ProviderJobStatus.FAILED, None
    return mapped, text_or_none(raw)


def extract_provider_state(
    body: object,
    extract: Mapping[str, Any],
    *,
    status_map: Mapping[str, str] | None = None,
    status: ProviderJobStatus | None = None,
) -> ProviderState:
    """Read one response body per one ``extract`` section of a video definition. The single read implementation shared by runtime and response validation.

    Response validation can stand in for a real paid call only because its verdict matches the runtime word for word; if two
    places each read ``extract`` and either handled ``failure`` or status fallback slightly differently, validation would give
    the opposite conclusion exactly where the user trusts it most.
    """
    with response_extract_guard():
        job_status, provider_status = extract_job_status(body, extract, status_map=status_map, status=status)
        return ProviderState(
            body=body,
            status=job_status,
            provider_status=provider_status,
            video_url=extract_text(extract.get("video_url"), body),
            error=extract_text(extract.get("error"), body),
            result_id=extract_text(extract.get("result_id"), body),
            duration_seconds=extract_duration((extract.get("usage") or {}).get("duration_seconds"), body),
            cost_usd=extract_cost_usd(extract.get("cost_usd"), body),
        )


def text_or_none(value: object | None) -> str | None:
    """Turn the fetched value into text: blank and absent are both ``None``."""
    if value is None:
        return None
    return str(value).strip() or None


def extract_text(spec: object | None, body: object) -> str | None:
    """Fetch a string per one extraction rule; no match or blank is ``None``."""
    if spec is None:
        return None
    return text_or_none(extract_value(spec, body))


def extract_cost_usd(spec: object | None, body: object) -> float | None:
    """Fetch the provider's reported cost per ``cost_usd``: numbers count (unlike text fields); negative or unreadable is ``None``."""
    if spec is None:
        return None
    paths, _accept = normalize_extract_spec(spec)
    raw = extract_value({"paths": paths, "accept": "scalar"}, body)
    try:
        value = float(Decimal(str(raw)))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if 0 <= value < float("inf") else None


def extract_duration(spec: object | None, body: object) -> int | None:
    """Fetch the billed duration per ``usage.duration_seconds``: out of range after half-up rounding counts as not reported."""
    if spec is None:
        return None
    raw = extract_value(spec, body)
    try:
        value = int(Decimal(str(raw)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except JsonPathEvaluationError:
        raise
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if 0 < value <= MAX_BILLED_DURATION_SECONDS else None


class StateReader[StateT: JobState](Protocol):
    """Read function that reads a response body per one ``extract`` section; same signature as :func:`extract_provider_state`."""

    def __call__(
        self,
        body: object,
        extract: Mapping[str, Any],
        *,
        status_map: Mapping[str, str] | None = None,
        status: ProviderJobStatus | None = None,
    ) -> StateT: ...


Origin = tuple[str, str, int | None]
AssetPaths = Path | list[Path] | None


@dataclass(frozen=True)
class JobCall:
    """The media-agnostic part a generation call hands to the engine: poll budget and response tracing."""

    poll_timeout_seconds: float
    on_provider_response: Callable[[ProviderResponseStage, object], Awaitable[None]] | None
    label: str | None


@dataclass(frozen=True)
class JobOutcome[StateT: JobState]:
    """Readings after the provider judged success.

    ``result_state`` is the read of the second-fetch section, ``None`` when the definition has no ``result`` section;
    ``trusted_origins`` are the request origins this call visited with credentials, and artifact download uses them to decide whether to attach credentials.
    """

    poll_state: StateT
    result_state: StateT | None
    trusted_origins: frozenset[Origin]


class DeclarativeJobEngine[StateT: JobState]:
    """Submit, poll, status mapping, second fetch and artifact download of declarative definitions, independent of media type.

    Media-specific parts are given by the assembler: template variables and assets, ``read_state`` that reads responses
    (artifact fields), artifact size limit and result object. Errors are all turned into stable error codes of :class:`DeclarativeRuntimeError`.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        definition: Mapping[str, Any],
        provider: str,
        read_state: StateReader[StateT],
        log_label: str,
        path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    ) -> None:
        self._api_key = api_key
        self._raw_base_url = raw_base_url(base_url)
        self._base_url = normalize_declarative_base_url(base_url, definition)
        self._source_definition = definition
        self._model = model
        # Overridden sections are rewritten to addresses relative to the base_url as entered, without normalization (docs/adr/0101);
        # whether to strip the version segment is still judged by the original definition; sections without overrides behave as before.
        self._definition = apply_path_overrides(definition, path_overrides)
        self._provider = provider
        self._read_state = read_state
        self._log_label = log_label

    @property
    def base_url(self) -> str:
        """Provider-configured domain (scheme added, trailing slash removed, not normalized); stored with the task after submit for resume replay."""
        return self._raw_base_url

    def request_context(
        self,
        variables: Mapping[str, object],
        assets: Mapping[str, AssetPaths],
        *,
        submitted_base_url: str | None = None,
        require_declared_inputs: bool = False,
    ) -> dict[str, object]:
        """Build the template context: variables and assets other than credentials, domain and model are given by the assembler per media type.

        ``require_declared_inputs`` is true only on the submit path: assets are submit inputs, and resumed requests carry no assets
        anyway (the validator also forbids poll / result templates from referencing inputs); checking required items on resume would
        kill every already paid task of "required image input" endpoints before the first poll.
        """
        declarations = self._definition.get("inputs") or {}
        if require_declared_inputs:
            declared_sources = {declaration["source"] for declaration in declarations.values()}
            if assets.get("reference_images") and "reference_images" not in declared_sources:
                if definition_media_type(self._definition) == "image":
                    raise ImageCapabilityError(
                        "image_capability_missing_i2i", provider=self._provider, model=self._model
                    )
                raise VideoCapabilityError("video_reference_images_unsupported", model=self._model)
            if assets.get("start_image") is not None and "start_image" not in declared_sources:
                raise VideoCapabilityError("video_first_frame_unsupported", provider=self._provider, model=self._model)
            if assets.get("end_image") is not None and "end_image" not in declared_sources:
                raise VideoCapabilityError("video_last_frame_unsupported", provider=self._provider, model=self._model)
            if assets.get("input_video") is not None and "input_video" not in declared_sources:
                # a video edit sent to a definition with no clip field would come back as a fresh text-to-video clip
                raise DeclarativeRuntimeError(
                    "declarative_template_render_failed",
                    detail="the endpoint definition takes no input video (no input with source input_video)",
                )
        try:
            references = assets.get("reference_images")
            paths = references if isinstance(references, list) else []
            if definition_media_type(self._definition) == "image":
                images = {image.path: image for image in read_reference_images(paths, self._model)}
            else:
                start = assets.get("start_image")
                end = assets.get("end_image")
                images = read_video_image_slots(
                    Path(start) if isinstance(start, (str, Path)) else None,
                    Path(end) if isinstance(end, (str, Path)) else None,
                    paths,
                    self._model,
                )
            loaded = {}
            for name, value in assets.items():
                if name == "input_video":
                    # a provider-side media reference, not a file: passed on as is (encoding "raw")
                    loaded[name] = value if isinstance(value, str) and value else None
                elif name == "reference_audio_files":
                    loaded[name] = self._audio_assets(value if isinstance(value, list) else [])
                elif isinstance(value, list):
                    loaded[name] = [
                        AssetData(images[Path(path)].mime, images[Path(path)].content) for path in value
                    ] or None
                elif value is not None:
                    loaded[name] = AssetData(images[Path(value)].mime, images[Path(value)].content)
                else:
                    loaded[name] = None
            encoded = encode_inputs(declarations, loaded)
            # Fail on the spot when an asset declared required is absent: the template would just delete keys whose whole value is a
            # placeholder, the request would still go out, and the provider would receive an incomplete request, create the task and bill as usual.
            missing = (
                [name for name, value in encoded.items() if declarations[name].get("required") and not value]
                if require_declared_inputs
                else []
            )
            if missing:
                raise DeclarativeRuntimeError(
                    "declarative_template_render_failed",
                    detail=f"required inputs are missing: {', '.join(sorted(missing))}",
                )
            return build_context(
                {
                    "api_key": self._api_key,
                    # Resume replays the domain from submit time (always None on the submit path): the domain is a connection dimension, not a protocol dimension.
                    "base_url": (
                        normalize_declarative_base_url(submitted_base_url, self._source_definition)
                        if submitted_base_url
                        else self._base_url
                    ),
                    OVERRIDE_BASE_URL: raw_base_url(submitted_base_url) if submitted_base_url else self._raw_base_url,
                    "model": self._model,
                    **variables,
                },
                encoded,
                self._definition.get("defaults"),
                media_type=definition_media_type(self._definition),
            )
        except TemplateRenderError as exc:
            raise DeclarativeRuntimeError("declarative_template_render_failed", detail=exc.message) from exc
        except OSError as exc:
            raise DeclarativeRuntimeError("declarative_template_render_failed", detail=str(exc)) from exc

    @staticmethod
    def _audio_assets(paths: list[Path]) -> list[AssetData] | None:
        return [
            AssetData(mimetypes.guess_type(path.name)[0] or "application/octet-stream", path.read_bytes())
            for path in paths
        ] or None

    def _render(self, section: Mapping[str, Any], context: Mapping[str, object]):
        try:
            return render_request(
                section,
                context,
                enum_maps=self._definition.get("enum_maps"),
                auth=self._definition.get("auth"),
            )
        except TemplateRenderError as exc:
            raise DeclarativeRuntimeError("declarative_template_render_failed", detail=exc.message) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise DeclarativeRuntimeError("declarative_template_render_failed", detail=str(exc)) from exc

    def _endpoint_origin(self, section: Mapping[str, Any], context: Mapping[str, object]) -> Origin:
        """Origin of the request URL this section renders: the one credentials are actually sent to.

        Uses the render result rather than the URL on the response: the latter is the endpoint after following redirects; on a
        cross-origin jump credentials were already dropped, and treating it as a trusted origin would mean sending credentials to a
        third-party host that was never verified.
        """
        return url_origin(self._render(section, context).url)

    async def _send(
        self,
        client: httpx.AsyncClient,
        section: Mapping[str, Any],
        context: Mapping[str, object],
    ) -> httpx.Response:
        response = await self._send_without_status(client, section, context)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise redacted_status_error(exc) from None
        return response

    async def submit(self, client: httpx.AsyncClient, context: Mapping[str, object], call: JobCall) -> str:
        """Send the submit request and get the provider task id."""
        section = self._definition["submit"]

        async def operation() -> httpx.Response:
            async def post() -> httpx.Response:
                response = await self._send_without_status(client, section, context)
                if response.status_code >= 400:
                    await self._record_response(response, call, "submit")
                return response

            return await submit_post(
                post,
                provider=self._provider,
            )

        response = await retry_async(operation, retry_if=should_retry_submit)
        body = await self._response_body(response, call, "submit")
        try:
            job_id = extract_value(section["extract"]["task_id"], body)
            error = extract_text(section["extract"].get("error"), body)
        except JsonPathEvaluationError as exc:
            raise DeclarativeRuntimeError("declarative_response_extract_failed", detail=exc.message) from exc
        except (TypeError, ValueError) as exc:
            raise DeclarativeRuntimeError("declarative_response_extract_failed", detail=str(exc)) from exc
        # Definitions with accept="scalar" can match numbers or booleans; the format spec says "stringified for downstream";
        # here it is taken as str, consistent with how artifact URLs and result_id are taken.
        task_id = str(job_id).strip() if job_id is not None and not isinstance(job_id, (list, dict)) else ""
        if not task_id:
            raise DeclarativeRuntimeError(
                "declarative_response_extract_failed",
                detail=error or "submit response did not contain a provider task id",
            )
        return task_id

    async def _send_without_status(
        self,
        client: httpx.AsyncClient,
        section: Mapping[str, Any],
        context: Mapping[str, object],
    ) -> httpx.Response:
        rendered = self._render(section, context)
        logger.info(
            "%s: %s",
            self._log_label,
            format_kwargs_for_log(
                {
                    "method": rendered.method,
                    "url": _url_without_auth_query(rendered),
                    "headers": _headers_with_auth_masked(rendered.headers, self._definition.get("auth")),
                    "body": _body_for_log(rendered.body, _asset_payloads(context)),
                }
            ),
        )
        # Submit / poll / second fetch all carry the rendered auth section: redirects must be followed hop by hop by ourselves, dropping credentials across origins.
        return await request_with_scoped_credentials(
            client,
            rendered.method,
            rendered.url,
            headers=rendered.headers,
            json=rendered.body if rendered.body is not None else None,
            auth_query=rendered.auth_query,
        )

    async def poll(
        self,
        client: httpx.AsyncClient,
        job_id: str,
        call: JobCall,
        *,
        context: Mapping[str, object],
        is_resume: bool,
    ) -> JobOutcome[StateT]:
        """Poll until the provider judges success, then do a second fetch if the definition has a ``result`` section.

        Provider-judged failure raises ``poll_with_retry``'s terminal error; a 404 from the poll endpoint during resume raises
        :class:`ResumeExpiredError`. Whether artifact fields are complete is decided by the assembler.
        """
        poll_context = {**context, "task_id": job_id}
        # A definition can put endpoints on hosts other than base_url, and artifact URLs often come from those hosts. The trust set only
        # takes request origins actually visited with credentials: the submit origin was visited with credentials before polling (on
        # resume it is likewise the provider origin hosting the task); poll and second-fetch origins are added after each successful
        # fetch (see fetch). With all-absolute-URL definitions the configured base_url may never be requested, and trusting it by
        # config would send credentials to an origin never verified; everything else (object storage / CDN) is requested bare.
        trusted_origins = {
            url_origin(self._render({"method": "GET", "url": self._definition["submit"]["url"]}, context).url)
        }

        async def fetch(
            section: Mapping[str, Any],
            section_context: Mapping[str, object],
            *,
            stage: ProviderResponseStage,
            expire_on_404: bool,
        ) -> object:
            """Fetch once; failed responses are always traced.

            Only a 404 from the poll endpoint means "the remote task is gone": that is the task's own address. A 404 from the result
            endpoint means the artifact is not ready yet; judging it expired during resume would permanently lose a paid task that
            already succeeded, and it should be left to the fetch budget to retry.
            """
            try:
                response = await self._send(client, section, section_context)
            except httpx.HTTPStatusError as exc:
                await self._record_response(exc.response, call, stage)
                if expire_on_404 and is_resume and exc.response.status_code == 404:
                    raise ResumeExpiredError(job_id=job_id, provider=self._provider) from exc
                raise
            trusted_origins.add(self._endpoint_origin(section, section_context))
            return await self._response_body(response, call, stage)

        async def poll_once() -> StateT:
            return self._extract_state(
                # Default true (404 = task no longer exists, resume judges it expired at once); definitions for providers that may briefly 404
                # on running tasks set false, retried as a transient error until the budget runs out.
                await fetch(
                    self._definition["poll"],
                    poll_context,
                    stage="poll",
                    expire_on_404=bool(self._definition["poll"].get("expire_on_404", True)),
                ),
                self._definition["poll"]["extract"],
            )

        final = await poll_with_retry(
            poll_fn=poll_once,
            is_done=lambda state: state.status is ProviderJobStatus.SUCCEEDED,
            # A terminal failure must give a non-empty reason: returning None would make poll_with_retry think the task is still running,
            # polling all the way to max_wait before timing out, while the provider already judged failure.
            is_failed=lambda state: _failure_reason(state) if state.status is ProviderJobStatus.FAILED else None,
            max_wait=call.poll_timeout_seconds,
            retry_if=should_retry_poll,
            label=self._provider,
        )
        if "result" not in self._definition:
            return JobOutcome(poll_state=final, result_state=None, trusted_origins=frozenset(trusted_origins))
        result_context = {**poll_context, "result_id": final.result_id}

        async def fetch_result() -> object:
            return await fetch(self._definition["result"], result_context, stage="result", expire_on_404=False)

        # Reaching here, the provider task has succeeded and the money is spent; second fetch and artifact download are both
        # "idempotent fetches after the task was created": they share one budget, so a single 429 / 5xx / not-yet-converged 404
        # doesn't throw away the finished result. Running out of budget also lands as artifact_download_failed: "retry download" goes
        # through resume, re-running poll and second fetch; the recovery path is identical to download failure, no resubmit needed.
        try:
            result_body = await with_artifact_retry(
                fetch_result,
                label=f"{self._provider} result",
                retry_if=should_retry_poll,
                max_wait=call.poll_timeout_seconds,
            )
        except (ResumeExpiredError, DeclarativeRuntimeError, NonRetryableError):
            raise
        except Exception as exc:
            raise DeclarativeRuntimeError("artifact_download_failed", detail=str(exc)) from exc
        result_state = self._extract_state(
            result_body,
            self._definition["result"]["extract"],
            status=ProviderJobStatus.SUCCEEDED,
        )
        return JobOutcome(poll_state=final, result_state=result_state, trusted_origins=frozenset(trusted_origins))

    def _extract_state(
        self,
        body: object,
        extract: Mapping[str, Any],
        *,
        status: ProviderJobStatus | None = None,
    ) -> StateT:
        return self._read_state(body, extract, status_map=self._definition.get("status_map"), status=status)

    @staticmethod
    async def _response_body(response: httpx.Response, call: JobCall, stage: ProviderResponseStage) -> object:
        try:
            body = response.json()
        except ValueError as exc:
            # 2xx but not JSON (a gateway HTML error page, a truncated response): trace the raw text before raising. If the diagnostic
            # fields stayed on the previous poll's response, they would mislead exactly when this response is most needed.
            await _notify(call, stage, response.text)
            raise DeclarativeRuntimeError(
                "declarative_response_extract_failed", detail="provider response was not valid JSON"
            ) from exc
        await _notify(call, stage, body)
        return body

    @staticmethod
    async def _record_response(response: httpx.Response, call: JobCall, stage: ProviderResponseStage) -> None:
        """Trace a failed response; non-JSON bodies store truncated raw text, without adding another way for the task to fail."""
        try:
            body: object = response.json()
        except ValueError:
            body = response.text
        await _notify(call, stage, body)

    async def download(
        self,
        client: httpx.AsyncClient,
        url: str,
        output_path: Path,
        context: Mapping[str, object],
        *,
        max_bytes: int,
        max_wait: float,
        trusted_origins: Collection[Origin],
    ) -> None:
        """Download the artifact URL to ``output_path``, aborting once the size exceeds ``max_bytes``."""
        # Credentials from the auth section are rendered only when same-origin with an origin already visited with credentials; others
        # (signed URLs of object storage / CDN) are requested bare: attaching credentials breaks signatures and writes query credentials
        # into third-party access logs. The credential scope is the artifact URL's own origin, carried through redirect following, dropped on origin change.
        credential_origin = url_origin(url)
        rendered = (
            self._render({"method": "GET", "url": url}, context) if credential_origin in trusted_origins else None
        )

        async def download_once() -> None:
            await stream_to_file(
                client,
                rendered.url if rendered is not None else url,
                output_path,
                max_bytes=max_bytes,
                headers=rendered.headers if rendered is not None else None,
                credential_origin=credential_origin if rendered is not None else None,
                auth_query=rendered.auth_query if rendered is not None else None,
            )

        try:
            await with_artifact_retry(
                download_once,
                label=f"{self._provider} artifact download",
                max_wait=max_wait,
            )
        except NonRetryableError:
            # Non-compliant destination, size limit exceeded: re-fetching won't change the result, so no retryable download is recorded
            raise
        except Exception as exc:
            raise DeclarativeRuntimeError("artifact_download_failed", detail=str(exc)) from exc
        # Remuxing happens outside the download budget, so its time doesn't turn an artifact already downloaded successfully into a download timeout
        await faststart_video_artifact(output_path)


async def _notify(call: JobCall, stage: ProviderResponseStage, body: object) -> None:
    await notify_provider_response_to(call.on_provider_response, stage, body, label=call.label)


class DeclarativeVideoBackend(ProviderJobIdPersistenceMixin):
    """Call channel for declarative video definitions: assembles video request and artifact semantics on top of :class:`DeclarativeJobEngine`."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        definition: Mapping[str, Any],
        provider: str,
        path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    ) -> None:
        self._engine = DeclarativeJobEngine(
            api_key=api_key,
            base_url=base_url,
            model=model,
            definition=definition,
            provider=provider,
            read_state=extract_provider_state,
            log_label="declarative video request",
            path_overrides=path_overrides,
        )
        self._model = model
        self._definition = definition
        self._provider = provider
        # a model that accepts only a fixed list of sizes ([(w, h), ...]): the template engine sends the one nearest
        # to the size derived from ratio and resolution (YouReel: set by director mode from the call's params.sizes)
        self.fixed_sizes: tuple[tuple[int, int], ...] | None = None

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def video_capabilities(self) -> VideoCapabilities:
        # Lazy import: the capability synthesis module depends back on this module via endpoints.py; a module-level import would form a cycle.
        from lib.custom_provider.capabilities import video_capabilities_from_definition

        return video_capabilities_from_definition(self._definition)

    def metered_usage(
        self,
        model: str,
        request: VideoGenerationRequest,
        result: VideoGenerationResult | None = None,
        *,
        entry: CatalogEntry | None = None,
    ) -> Usage:
        """这次请求的计量，见 :func:`declarative_video_usage`；按定义计量，与模型和条目无关。"""
        del model, entry
        return declarative_video_usage(self._definition, request, result)

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        context = await asyncio.to_thread(self._request_context, request, require_declared_inputs=True)
        async with artifact_http_client(timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
            job_id = await self._engine.submit(client, context, _job_call(request))
            # Store the submit domain for resume replay: if the user changed the provider base_url meanwhile, polling the old job on the
            # new domain would find nothing and wrongly judge a paid task expired and discard it.
            await self._persist_provider_job_id(
                request, job_id, provider=self._provider, endpoint=self._engine.base_url
            )
            return await self._poll_download(client, job_id, request, context=context, is_resume=False)

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        context = await asyncio.to_thread(self._request_context, request)
        async with artifact_http_client(timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
            return await self._poll_download(client, job_id, request, context=context, is_resume=True)

    def _request_context(
        self, request: VideoGenerationRequest, *, require_declared_inputs: bool = False
    ) -> dict[str, object]:
        return self._engine.request_context(
            {
                "prompt": request.prompt,
                "duration": request.duration_seconds,
                "duration_seconds": request.duration_seconds,
                "aspect_ratio": request.aspect_ratio,
                "resolution": request.resolution,
                "generate_audio": request.generate_audio,
                "seed": request.seed,
                **({"sizes": [list(size) for size in self.fixed_sizes]} if self.fixed_sizes else {}),
            },
            {
                "start_image": request.start_image,
                "end_image": request.end_image,
                "reference_images": request.reference_images,
                "reference_audio_files": request.reference_audio_files,
                "input_video": request.input_video,
            },
            submitted_base_url=request.submitted_base_url,
            require_declared_inputs=require_declared_inputs,
        )

    async def _poll_download(
        self,
        client: httpx.AsyncClient,
        job_id: str,
        request: VideoGenerationRequest,
        *,
        context: Mapping[str, object],
        is_resume: bool,
    ) -> VideoGenerationResult:
        outcome = await self._engine.poll(client, job_id, _job_call(request), context=context, is_resume=is_resume)
        final = outcome.poll_state
        video_url = final.video_url
        duration = final.duration_seconds
        cost_usd = final.cost_usd
        if outcome.result_state is not None:
            video_url = outcome.result_state.video_url
            duration = outcome.result_state.duration_seconds or duration
            cost_usd = outcome.result_state.cost_usd if outcome.result_state.cost_usd is not None else cost_usd
            final = outcome.result_state
        if not video_url:
            raise DeclarativeRuntimeError(
                "declarative_response_extract_failed",
                detail=final.error or "provider reported success but no video URL matched the definition",
            )
        await self._engine.download(
            client,
            video_url,
            request.output_path,
            context,
            max_bytes=VIDEO_ARTIFACT_MAX_BYTES,
            max_wait=request.poll_timeout_seconds,
            trusted_origins=outcome.trusted_origins,
        )
        return VideoGenerationResult(
            video_path=request.output_path,
            provider=self._provider,
            model=self._model,
            duration_seconds=duration or request.duration_seconds,
            video_uri=video_url,
            task_id=job_id,
            generate_audio=(request.video_capabilities or self.video_capabilities)
            .audio_track_for_route("r2v" if request.reference_images else "i2v")
            .output_audio(request.generate_audio),
            # kept in the version record next to the seed (see _merge_result_provenance)
            provenance={"provider_cost_usd": cost_usd} if cost_usd is not None else None,
        )


def declarative_video_usage(
    definition: Mapping[str, Any], request: VideoGenerationRequest, result: VideoGenerationResult | None = None
) -> Usage:
    """Metering of one request of a declarative video definition (see :mod:`lib.backends.video_backends.metering`).

    Resolution takes the requested tier, or the definition's ``defaults.resolution`` when the request gives none (same fill rule
    as the template context); whether there is audio is judged by the audio track form the definition declares, taking the
    request value when switchable.
    """
    from lib.custom_provider.capabilities import video_capabilities_from_definition

    defaults = definition.get("defaults")
    default_resolution = defaults.get("resolution") if isinstance(defaults, Mapping) else None
    resolution = request.resolution or (default_resolution if isinstance(default_resolution, str) else None)
    caps = request.video_capabilities or video_capabilities_from_definition(definition)
    audio = caps.audio_track_for_route("r2v" if request.reference_images else "i2v").output_audio(
        request.generate_audio
    )
    return video_usage(request, result, seconds=request.duration_seconds, resolution=resolution, audio=audio)


def _job_call(request: VideoGenerationRequest) -> JobCall:
    return JobCall(
        poll_timeout_seconds=request.poll_timeout_seconds,
        on_provider_response=request.on_provider_response,
        label=request.task_id,
    )
