"""The HTTP surface of one ComfyUI server: upload assets, submit workflows, query history, fetch outputs.

Credentials are rendered once from the ``auth`` section of the endpoint definition and shared by all routes —
ComfyUI natively has no auth; credentials are only needed behind a reverse proxy, and the proxy accepts the same set
of headers / query parameters, so rendering per route would only let one of them slip.

This module only handles protocol shape (what is sent, what the raw response looks like) and does not judge business
terminal states: whether an execution succeeded, failed or is still queued can only be known by reading the node
bound to ``output``, which is the backend's job. So failure codes are only raised here when "even the protocol does
not hold" — an upload did not succeed, a submit was rejected.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from arcreel_market_core.auth_section import render_auth
from arcreel_market_core.video_backend_contract import IMAGE_MIME_TYPES, ProviderResponseStage
from lib.backends.backend_runtime import (
    ReferenceImageData,
    faststart_video_artifact,
    request_with_scoped_credentials,
    should_retry_submit,
    stream_to_file,
    submit_post,
    url_origin,
    with_artifact_retry,
)
from lib.backends.http_status_errors import redacted_status_error
from lib.custom_provider.comfyui.failures import NODE_ERRORS, UPLOAD_FAILED, ComfyuiError
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import retry_async

logger = logging.getLogger(__name__)

#: Uploaded assets all land in this subdirectory of the server's ``input`` area, not mixed with images the user uploaded themselves.
UPLOAD_SUBFOLDER = "arcreel"

#: Client identifier prefix sent with submissions, to recognize who sent them in ComfyUI's queue UI.
CLIENT_ID_PREFIX = "arcreel-"

#: ComfyUI's ``type`` dimension: ``input`` is the input area that image-loading nodes can reference.
_INPUT_TYPE = "input"

#: Trace callback: same shape as the declarative runtime (stage + raw text), hooked by the backend to the task's diagnostics column.
RecordResponse = Callable[[ProviderResponseStage, object], Awaitable[None]]


def normalize_comfyui_base_url(base_url: str) -> str:
    """Add the scheme + strip trailing slashes.

    Version segments are not stripped: ComfyUI's routes are all at the root (``/prompt`` / ``/history``), without the
    declarative definition's form where ``base_url`` and the definition each carry a version prefix and build ``/v1/v2``.

    Bare domains without a scheme get ``https://`` — httpx rejects relative URLs without a scheme, and a custom
    provider's ``base_url`` is an unconstrained string.
    """
    stripped = base_url.strip().rstrip("/")
    if stripped and "://" not in stripped:
        stripped = f"https://{stripped}"
    return stripped


def media_reference(subfolder: str, name: str) -> str:
    """Join the ``subfolder`` / ``name`` of the server's upload response into the reference value image-loading nodes accept."""
    return f"{subfolder}/{name}" if subfolder else name


def upload_filename(task_id: str, key: str, path: Path, index: int | None = None) -> str:
    """一次上传用的文件名：``<task_id>-<key>[-<序号>].<ext>``。

    带上任务 id 是为了让同一台 ComfyUI 上并行的几笔任务互不覆盖——``overwrite=true`` 按文件名
    覆盖，两笔任务的首帧重名就会互相踩掉对方的输入。
    """
    suffix = path.suffix.lower() or ".png"
    serial = "" if index is None else f"-{index + 1}"
    return f"{task_id}-{key}{serial}{suffix}"


def _mime_of(path: Path) -> str:
    """Give the real value by extension.

    The ComfyUI server decides whether to accept the upload by the multipart content type, and
    ``application/octet-stream`` is rejected outright by some deployments.
    """
    return IMAGE_MIME_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "image/png"


class ComfyuiClient:
    """Connect to a ComfyUI server from an endpoint definition and a provider config."""

    def __init__(self, *, base_url: str, api_key: str, definition: Mapping[str, Any]) -> None:
        self._base_url = normalize_comfyui_base_url(base_url)
        self._headers, self._query = render_auth(definition.get("auth") or {}, api_key=api_key)

    @property
    def base_url(self) -> str:
        return self._base_url

    def _url(self, path: str) -> str:
        return f"{self._base_url}{path}"

    def _authed_url(self, path: str) -> str:
        """The address of a route, with credentials passed by query appended to it.

        ``request_with_scoped_credentials`` requires the caller to put the first hop's auth query into the URL (it only adds
        it back on same-origin follow-up hops), and it does not take ``params`` — that would replace the whole query string
        appended here. ``/view``, which has its own query parameters, therefore does not take this path; credentials and
        parameters go together into the first hop's ``params`` of ``stream_to_file``.
        """
        url = httpx.URL(self._url(path))
        return str(url.copy_merge_params(self._query) if self._query else url)

    @property
    def _credential_origin(self) -> tuple[str, str, int | None]:
        """Credentials may only be sent to this ComfyUI's own origin.

        Reverse proxies 302-ing routes like ``/view`` to object storage / CDN is a common deployment, and httpx only strips
        ``Authorization`` cross-origin — the auth section allows arbitrary header names, so leaving it to
        ``follow_redirects`` would send ``X-API-Key`` as is to a third party.
        """
        return url_origin(self._base_url)

    async def upload_media(
        self, http: httpx.AsyncClient, path: Path, *, filename: str, image: ReferenceImageData | None = None
    ) -> str:
        """把一份素材传进服务端 ``input`` 区，返回读图节点认的引用值。

        引用值以**响应**里的 ``subfolder`` / ``name`` 拼成而不是以请求里的：服务端会为重名改名、
        也可能把子目录规整掉，按请求值填进 workflow 会指向一个并不存在的文件。
        """
        try:
            payload = image.content if image else await asyncio.to_thread(path.read_bytes)
            mime_type = image.mime if image else await asyncio.to_thread(_mime_of, path)
        except OSError as exc:
            raise ComfyuiError(UPLOAD_FAILED, detail=str(exc)) from exc
        try:
            response = await request_with_scoped_credentials(
                http,
                "POST",
                self._authed_url("/upload/image"),
                headers=self._headers,
                json=None,
                auth_query=self._query,
                files={"image": (filename, payload, mime_type)},
                data={"subfolder": UPLOAD_SUBFOLDER, "overwrite": "true", "type": _INPUT_TYPE},
            )
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            raise ComfyuiError(UPLOAD_FAILED, detail=str(redacted_status_error(exc))) from None
        except (httpx.HTTPError, ValueError) as exc:
            raise ComfyuiError(UPLOAD_FAILED, detail=str(exc)) from exc
        if not isinstance(body, Mapping) or not body.get("name"):
            raise ComfyuiError(UPLOAD_FAILED, detail="upload response did not name the stored file")
        return media_reference(str(body.get("subfolder") or ""), str(body["name"]))

    async def submit_prompt(
        self,
        http: httpx.AsyncClient,
        workflow: Mapping[str, Any],
        *,
        client_id: str,
        record: RecordResponse | None = None,
    ) -> str:
        """Submit an actual workflow and return the ``prompt_id`` the server assigned.

        ``node_errors`` returned with 200 count as failure just like 400: these are the two shapes ComfyUI returns for "the
        graph can be submitted but some node's inputs fail validation"; letting it through means the task enters polling
        and never gets an output.

        ``record`` may be omitted: the image channel has no trace channel (``ImageGenerationRequest`` carries no diagnostics
        callback), and passing a do-nothing callback would only make it look like there is one.
        """

        async def note(stage: ProviderResponseStage, body: object) -> None:
            if record is not None:
                await record(stage, body)

        async def post() -> httpx.Response:
            response = await request_with_scoped_credentials(
                http,
                "POST",
                self._authed_url("/prompt"),
                headers=self._headers,
                json={"prompt": dict(workflow), "client_id": client_id},
                auth_query=self._query,
            )
            if response.status_code >= 400:
                body = _body_or_text(response)
                await note("submit", body)
                if response.status_code == 400:
                    # 400 is ComfyUI's fixed shape for rejecting this graph, the same cause as 200 with node_errors; leaving it to
                    # submit_post's status code branching would describe it as a generic upstream rejection.
                    raise _node_errors_error(body, workflow)
            return response

        response = await retry_async(lambda: submit_post(post, provider="comfyui"), retry_if=should_retry_submit)
        body = _body_or_text(response)
        await note("submit", body)
        if isinstance(body, Mapping) and body.get("node_errors"):
            raise _node_errors_error(body, workflow)
        prompt_id = str(body.get("prompt_id") or "").strip() if isinstance(body, Mapping) else ""
        if not prompt_id:
            raise ComfyuiError(NODE_ERRORS, nodes=0, summary="submit response did not contain a prompt_id")
        logger.info("ComfyUI submitted: %s", format_kwargs_for_log({"prompt_id": prompt_id, "client_id": client_id}))
        return prompt_id

    async def fetch_history(self, http: httpx.AsyncClient, prompt_id: str) -> Mapping[str, Any] | None:
        """Fetch an execution record once; ``None`` when there is no record yet.

        Both shapes are accepted: wrapped in ``{prompt_id: {...}}`` and with the root being the entry. Different versions and
        proxies each use one; hard-coding one would make the other half of deployments never reach a terminal state when polling.

        2xx but no readable record (non-JSON proxy error pages, ``{"error": ...}`` etc.) is not absorbed here: this cell
        follows the same rule as the declarative channel and is judged a deterministic failure rather than continuing to poll.
        """
        response = await request_with_scoped_credentials(
            http,
            "GET",
            self._authed_url(f"/history/{prompt_id}"),
            headers=self._headers,
            json=None,
            auth_query=self._query,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise redacted_status_error(exc) from None
        body = response.json()
        if not isinstance(body, Mapping) or not body:
            return None
        wrapped = body.get(prompt_id)
        entry = wrapped if isinstance(wrapped, Mapping) else body
        return entry or None

    async def queue_snapshot(self, http: httpx.AsyncClient) -> tuple[list[str], list[str]] | None:
        """The two lists of ``GET /queue``, taking the ``prompt_id`` from each (running first, pending after).

        extra data) with the id at index 1; entries in ``{"prompt_id": ...}`` form are recognized too, which is what reverse
        proxies give when they rewrite this table.

        When the table cannot be read, give ``None`` instead of two empty lists: callers judge a task lost by "not in the
        queue", and counting an unreadable response as an empty queue would declare a still-running execution dead just
        because the proxy returned an HTML page. Missing either list or a list that is not an array also counts as
        unreadable — a 200 response like ``{"error": "restarting"}`` decodes as JSON but has no queue content to read either.
        ``None`` only covers an unreadable response body; HTTP failures are raised as usual, and callers handle them by
        whether their own cell should declare death from them.
        """
        response = await request_with_scoped_credentials(
            http,
            "GET",
            self._authed_url("/queue"),
            headers=self._headers,
            json=None,
            auth_query=self._query,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise redacted_status_error(exc) from None
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, Mapping):
            return None
        running, pending = body.get("queue_running"), body.get("queue_pending")
        if not isinstance(running, list) or not isinstance(pending, list):
            return None
        return _queue_ids(running), _queue_ids(pending)

    async def server_version(self, http: httpx.AsyncClient) -> str | None:
        """``system.comfyui_version`` returned by ``GET /system_stats``; ``None`` when unreadable.

        The same field the connectivity check reads. Old versions and some proxies do not return this field, so "unreadable"
        is not an error; callers handle it via the low-version path.
        """
        response = await request_with_scoped_credentials(
            http,
            "GET",
            self._authed_url("/system_stats"),
            headers=self._headers,
            json=None,
            auth_query=self._query,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # The address carries credentials passed by query, and a bare HTTPStatusError's message would write it as is into logs.
            raise redacted_status_error(exc) from None
        body = response.json()
        system = body.get("system") if isinstance(body, Mapping) else None
        version = system.get("comfyui_version") if isinstance(system, Mapping) else None
        # Non-strings all count as unreadable: callers take the low-version path accordingly, which works on new versions too.
        return version.strip() or None if isinstance(version, str) else None

    async def cancel_job(self, http: httpx.AsyncClient, prompt_id: str) -> None:
        """``POST /api/jobs/{id}/cancel``: on new versions one action covers both queued and running."""
        await self._post_and_raise(http, f"/api/jobs/{prompt_id}/cancel", body=None)

    async def drop_from_queue(self, http: httpx.AsyncClient, prompt_id: str) -> None:
        """``POST /queue {"delete": [id]}``: on low versions, cancel an execution still in the queue."""
        await self._post_and_raise(http, "/queue", body={"delete": [prompt_id]})

    async def interrupt(self, http: httpx.AsyncClient) -> None:
        """``POST /interrupt``: on low versions, interrupts the **currently executing** one, ignoring ids.

        So the caller must first confirm that the running one is its own, otherwise it interrupts someone else's job.
        """
        await self._post_and_raise(http, "/interrupt", body=None)

    async def _post_and_raise(self, http: httpx.AsyncClient, path: str, *, body: object | None) -> None:
        response = await request_with_scoped_credentials(
            http,
            "POST",
            self._authed_url(path),
            headers=self._headers,
            json=body,
            auth_query=self._query,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise redacted_status_error(exc) from None

    async def download_output(
        self,
        http: httpx.AsyncClient,
        artifact: Mapping[str, Any],
        output_path: Path,
        *,
        max_wait: float,
        max_bytes: int,
    ) -> None:
        """Fetch the file of one output entry into ``output_path``, aborting when the response body exceeds ``max_bytes``.

        ``/view`` shares the origin with the other routes, so the same credentials are sent; VHS's ``fullpath`` is not used —
        it is an absolute path on the server machine, only readable by coincidence when deployed on the same machine as ComfyUI.
        """

        async def once() -> None:
            await stream_to_file(
                http,
                self._url("/view"),
                output_path,
                max_bytes=max_bytes,
                headers=self._headers,
                # Credentials and output parameters both go in the first hop's params: ``stream_to_file``'s ``params`` replaces the whole
                # query string, washing out anything put into the URL. On same-origin follow-up hops ``auth_query`` adds it back.
                params={
                    **self._query,
                    "filename": str(artifact.get("filename") or ""),
                    "subfolder": str(artifact.get("subfolder") or ""),
                    "type": str(artifact.get("type") or "output"),
                },
                credential_origin=self._credential_origin,
                auth_query=self._query,
            )

        await with_artifact_retry(once, label="comfyui artifact download", max_wait=max_wait)
        # Remuxing happens outside the download budget, so its time does not turn an already downloaded output into a download timeout
        await faststart_video_artifact(output_path)


def _queue_ids(entries: object) -> list[str]:
    if not isinstance(entries, list):
        return []
    found: list[str] = []
    for entry in entries:
        if isinstance(entry, Mapping):
            candidate = entry.get("prompt_id")
        elif isinstance(entry, list) and len(entry) > 1:
            candidate = entry[1]
        else:
            continue
        if isinstance(candidate, str) and candidate:
            found.append(candidate)
    return found


def _body_or_text(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return response.text


def _node_errors_error(body: object, workflow: Mapping[str, Any]) -> ComfyuiError:
    """Encode a rejection as a failure: params only carry the node count and first summary; the full structure is traced in the diagnostics column.

    the title; giving only the node number in the report would make them count it out on the graph themselves.
    """
    node_errors = body.get("node_errors") if isinstance(body, Mapping) else None
    if isinstance(node_errors, Mapping) and node_errors:
        node_id, first = next(iter(node_errors.items()))
        summary = _node_error_summary(str(node_id), first, workflow)
        return ComfyuiError(NODE_ERRORS, nodes=len(node_errors), summary=summary)
    return ComfyuiError(NODE_ERRORS, nodes=0, summary=_rejection_summary(body))


def _node_error_summary(node_id: str, detail: object, workflow: Mapping[str, Any]) -> str:
    """Node title takes precedence over class_type: what the user sees on the ComfyUI canvas is the title they gave it.

    Titles only live in the workflow's ``_meta``, ``node_errors`` itself does not carry them; when the template changed a
    title but the error keeps class_type, the user would have to count node numbers on the graph one by one to recognize which one it is.
    """
    if not isinstance(detail, Mapping):
        return node_id
    node = workflow.get(node_id)
    meta = node.get("_meta") if isinstance(node, Mapping) else None
    title = str(meta.get("title") or "").strip() if isinstance(meta, Mapping) else ""
    label = title or str(detail.get("class_type") or "").strip() or node_id
    errors = detail.get("errors")
    message = ""
    if isinstance(errors, list) and errors and isinstance(errors[0], Mapping):
        message = str(errors[0].get("message") or "").strip()
    return f"{label}: {message}" if message else label


def _rejection_summary(body: object) -> str:
    """For rejections without ``node_errors`` (graph-level errors, or a 400 returned by the proxy itself), take its message."""
    error = body.get("error") if isinstance(body, Mapping) else None
    if isinstance(error, Mapping):
        return str(error.get("message") or error.get("type") or "").strip() or "prompt was refused"
    return "prompt was refused"


def client_id_for(job_label: str) -> str:
    """一次提交带上的客户端标识：``arcreel-<任务标识>``。

    ComfyUI 的队列界面按 ``client_id`` 分组显示，带上前缀才能让用户在自己手动跑的队列里认出
    哪几笔是 ArcReel 发的。提交与端点测试的预览请求共用这一份——预览给出的必须是真发的那个形状。
    """
    return f"{CLIENT_ID_PREFIX}{job_label}"
