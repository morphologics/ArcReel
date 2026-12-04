"""Shared fake / stub objects for tests.

Only objects used across multiple test files belong here.
Single-file fakes stay in their respective test modules.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import sqlite3
import sys
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Generator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import portalocker

if TYPE_CHECKING:
    import pytest

    from lib.artifacts.version_manager import PaidVersionCommit
    from lib.generation.media_generator import MediaGenerator


_NO_SDK_MESSAGES: tuple[dict[str, Any], ...] = ()
# Stream end marker injected by close_stream: after reading it the raw frame stream ends, and further reads end at once
_STREAM_EOF = object()

#: Artifact stand-in bytes with a real file header. The fetch path decides the container by file header (see
#: ``lib.custom_provider.comfyui.artifacts.container_matches``); bare placeholder bytes would be judged a container
#: mismatch.
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00mp4-bytes"
PNG_BYTES = b"\x89PNG\r\n\x1a\npng-bytes"


def intercept_sqlite_connect(monkeypatch: pytest.MonkeyPatch, replacement: Callable[..., sqlite3.Connection]) -> None:
    monkeypatch.setattr(sqlite3, "connect", replacement)


@contextmanager
def captured_vertex_credentials() -> Generator[MagicMock]:
    """Replace service-account private key parsing, keeping the credential path and scopes for assembly tests to assert."""
    with patch("google.oauth2.service_account.Credentials.from_service_account_file", autospec=True) as load:
        yield load


@contextmanager
def failing_manifest_replace(error: BaseException) -> Generator[None]:
    """Make the manifest's conditional replace (the commit point where migration rewrites the registry) raise *error*: it
    simulates a write failure, or the process being killed at the commit point.
    """

    from lib.artifacts.artifact_manifest import ProjectArtifactManifestAdapter

    with patch.object(ProjectArtifactManifestAdapter, "replace_entries_if_matches_atomically", side_effect=error):
        yield


async def write_backend_output(path: Path, data: bytes) -> None:
    """Backend double writes its output: production backends write artifact files on a worker thread, and the double puts
    it on a thread under the same contract, keeping the event loop free.
    """

    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    await asyncio.to_thread(_write)


async def empty_sdk_response_stream() -> AsyncIterator[dict[str, Any]]:
    """An SDK response stream that ends without yielding any message.

    Return this function's result when a fake client needs an "empty response stream"; writing ``if False: yield``
    directly would leave a statically unreachable branch.
    """
    for message in _NO_SDK_MESSAGES:
        yield message


class FakeProjectAssetMutationMixin:
    """Share production-shaped asset mutation contracts across router fakes."""

    expected_delete_asset_table: str | None = None

    def load_project(self, project_name: str) -> dict[str, Any]:
        raise NotImplementedError

    def update_project(self, project_name: str, mutate_fn: Callable[[dict], None]) -> Any:
        raise NotImplementedError

    def get_project_path(self, project_name: str) -> Path:
        # By default the double has no project directory: give it a nonexistent location, so looking up the project trash when
        # creating an asset finds nothing.
        return Path("/nonexistent-arcreel-fake-projects") / project_name

    def update_asset_entry(
        self,
        asset_type: str,
        project_name: str,
        name: str,
        mutate_fn: Callable[[dict], None],
        *,
        on_commit: Callable[[Path], None] | None = None,
        formal_paths: Sequence[Path] = (),
    ) -> dict[str, Any]:
        from lib.project.asset_types import ASSET_SPECS, resolve_asset_key

        spec = ASSET_SPECS[asset_type]
        result: dict[str, Any] = {}

        def _mutate(project: dict) -> None:
            bucket = project.get(spec.bucket_key) or {}
            key = resolve_asset_key(bucket, name)
            if key is None:
                raise KeyError(name)
            entry = bucket[key]
            mutate_fn(entry)
            result.update(entry)

        self.update_project(project_name, _mutate)
        if on_commit is not None:
            # The production contract passes the path of project.json, not the project name: the double passes the same shape,
            # otherwise an on_commit that uses this argument would get a relative name in tests.
            on_commit(self.get_project_path(project_name) / "project.json")
        return result

    def rename_asset_derivative(
        self,
        asset_type: str,
        project_name: str,
        entry_name: str,
        old_name: str,
        new_name: str,
    ) -> dict[str, Any]:
        """Project-side result of a derivative rename; the cascading rewrite of script references is covered by the
        ProjectManager tests.
        """
        from lib.project.asset_derivatives import find_derivative_name
        from lib.project.asset_rename import AssetRenameConflictError, AssetRenameNotFoundError
        from lib.project.asset_types import (
            DERIVATIVES_FIELD,
            rekey_equivalent_entries,
            resolve_asset_key,
            validate_asset_name,
        )

        clean = validate_asset_name(new_name)

        def _mutate(entry: dict) -> None:
            table = entry.get(DERIVATIVES_FIELD)
            if not isinstance(table, dict):
                raise AssetRenameNotFoundError(old_name)
            key = resolve_asset_key(table, old_name)
            if key is None:
                raise AssetRenameNotFoundError(old_name)
            taken = find_derivative_name(table, clean, exclude=key)
            if taken is not None:
                raise AssetRenameConflictError(taken)
            rekey_equivalent_entries(table, key, clean)

        return self.update_asset_entry(asset_type, project_name, entry_name, _mutate)

    def delete_asset(self, project_name: str, table: str, name: str) -> dict[str, Any]:
        from lib.project.asset_types import resolve_asset_key

        if self.expected_delete_asset_table is not None:
            assert table == self.expected_delete_asset_table
        project = self.load_project(project_name)
        bucket = project.get(table) or {}
        key = resolve_asset_key(bucket, name)
        if key is None:
            raise KeyError(name)
        del bucket[key]
        return project


def persist_fake_script(project_path: Path, script_file: object, script: object) -> None:
    """Mirror an in-memory fake script through the production scripts directory."""

    normalized = str(script_file).replace("\\", "/").removeprefix("scripts/")
    target = project_path / "scripts" / normalized
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")


def write_generation_targets(
    project_path: Path, *, segments: tuple[str, ...] = (), video_units: tuple[str, ...] = ()
) -> None:
    """Write minimal project data so that the episode 1 script contains these shot entries and video units.

    Before a queued task commits its output, it rechecks that the target resource is still in the project; when the
    target is gone the output goes to the project trash.
    """
    (project_path / "project.json").write_text(
        json.dumps({"episodes": [{"episode": 1, "script_file": "scripts/episode_1.json"}]}), encoding="utf-8"
    )
    script = {
        "segments": [{"segment_id": item_id} for item_id in segments],
        "video_units": [{"unit_id": item_id} for item_id in video_units],
    }
    persist_fake_script(project_path, "episode_1.json", script)


def select_formal_video(
    generator: MediaGenerator,
    *,
    resource_type: str = "reference_videos",
    resource_id: str = "E1U1",
    prompt: str = "",
) -> Callable[[Path, Path, int, Mapping[str, Any]], PaidVersionCommit]:
    """Build the minimal paid-video formal commit callback used by generator tests."""

    def _commit(
        staged_file: Path,
        current_file: Path,
        duration_seconds: int,
        version_metadata: Mapping[str, Any],
    ) -> PaidVersionCommit:
        return generator.versions.commit_staged_paid_version(
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            staged_file=staged_file,
            current_file=current_file,
            select_current=True,
            duration_seconds=duration_seconds,
            **version_metadata,
        )

    return _commit


class FakeTextGenerator:
    """Text model double: replays preset reply texts in order and records each request it receives.

    Hook it in with ``use_text_generator(monkeypatch, fake.create)``; when a reply is an exception instance it is raised
    in ``generate``, simulating a failed provider call.
    """

    planning_output_budget = 64000
    #: Same name as ``TextGenerator.model``: the model name the caller writes into metadata.
    model = "fake-text"

    def __init__(self, *responses: str | BaseException):
        self._responses = list(responses)
        self.requests: list[Any] = []
        #: The ``require_complete`` passed on each call, one-to-one with ``requests``.
        self.require_complete: list[bool] = []

    async def create(self, _task_type: object, _project_name: str | None = None, **_kwargs: Any) -> FakeTextGenerator:
        return self

    async def generate(self, request: Any, project_name: str | None = None, *, require_complete: bool = False) -> Any:
        from lib.backends.text_backends.base import TextGenerationResult

        self.requests.append(request)
        self.require_complete.append(require_complete)
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return TextGenerationResult(text=response, provider="fake", model="fake-text")


def assistant_frame(
    *content: dict[str, Any],
    uuid: str | None = None,
    parent_tool_use_id: str | None = None,
    session_id: str = "default",
    model: str = "fake-model",
    message_id: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Raw assistant frame from the CLI output; ``content`` is a list of content blocks."""
    message: dict[str, Any] = {"role": "assistant", "content": list(content), "model": model}
    if message_id is not None:
        message["id"] = message_id
    if usage is not None:
        message["usage"] = usage
    return {
        "type": "assistant",
        "message": message,
        "parent_tool_use_id": parent_tool_use_id,
        "session_id": session_id,
        "uuid": uuid,
    }


def system_frame(subtype: str, **fields: Any) -> dict[str, Any]:
    """Raw system frame from the CLI output, with fields flat at the top level (after SDK parsing the whole frame goes into
    ``SystemMessage.data``).
    """
    return {"type": "system", "subtype": subtype, **fields}


def session_state_message(state: str) -> dict[str, Any]:
    """The shape of the CLI's ``session_state_changed`` frame after SDK parsing and serialization, as handed to the session
    layer (the state is in ``data``).

    Feed it directly to the read callback returned by ``SessionManager._make_actor_message_callback``; to send the frame
    through the double use ``system_frame("session_state_changed", state=...)``.
    """
    return {
        "type": "system",
        "subtype": "session_state_changed",
        "data": system_frame("session_state_changed", state=state),
    }


def stream_event_frame(
    event: dict[str, Any],
    *,
    uuid: str = "stream-event",
    session_id: str = "default",
    parent_tool_use_id: str | None = None,
) -> dict[str, Any]:
    return {
        "type": "stream_event",
        "uuid": uuid,
        "session_id": session_id,
        "event": event,
        "parent_tool_use_id": parent_tool_use_id,
    }


def result_frame(
    subtype: str = "success",
    *,
    is_error: bool = False,
    session_id: str = "default",
    uuid: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Raw result frame from the CLI output; ``fields`` adds fields such as ``stop_reason``, ``terminal_reason`` and
    ``usage``.
    """
    return {
        "type": "result",
        "subtype": subtype,
        "duration_ms": 0,
        "duration_api_ms": 0,
        "is_error": is_error,
        "num_turns": 1,
        "session_id": session_id,
        "uuid": uuid,
        **fields,
    }


def command_lifecycle_frame(command_uuid: str, state: str, *, session_id: str = "default") -> dict[str, Any]:
    """The CLI reports what happened to a user message sent with a uuid (``queued`` / ``started`` / ``completed`` /
    ``cancelled`` etc.).
    """
    return {
        "type": "command_lifecycle",
        "command_uuid": command_uuid,
        "state": state,
        "uuid": f"lifecycle-{command_uuid}-{state}",
        "session_id": session_id,
    }


ScriptedFrame = dict[str, Any] | Callable[["FakeSDKClient"], dict[str, Any]]
"""替身发出的帧，或在发出时按替身状态生成帧的函数（用来引用 ArcReel 送入的消息 uuid）。"""


def replay_frame(index: int = -1, *, session_id: str = "default") -> Callable[[FakeSDKClient], dict[str, Any]]:
    """The CLI replays the ``index``-th user message sent, keeping the uuid it was sent with."""

    def _build(client: FakeSDKClient) -> dict[str, Any]:
        sent = client.sent_messages[index]
        return {
            "type": "user",
            "message": {"role": "user", "content": sent["message"]["content"]},
            "parent_tool_use_id": None,
            "session_id": session_id,
            "uuid": sent["uuid"],
            "isReplay": True,
        }

    return _build


_ControlResponse = dict[str, Any] | BaseException | Callable[[dict[str, Any]], dict[str, Any]]


class _FakeQuery:
    """Double for ``ClaudeSDKClient._query``: the raw frame stream and the control request entry."""

    def __init__(self, client: FakeSDKClient):
        self._client = client

    async def receive_messages(self) -> AsyncIterator[dict[str, Any]]:
        client = self._client
        client._record("receive_messages")
        while not client._stream_closed:
            frame = await client._frames.get()
            if frame is _STREAM_EOF:
                client._stream_closed = True
                return
            yield frame

    async def _send_control_request(self, request: dict[str, Any]) -> dict[str, Any]:
        client = self._client
        client._record("control_request")
        client.control_requests.append(request)
        subtype = request.get("subtype")
        if subtype not in client._control_responses:
            raise AssertionError(f"测试没有为控制请求 {subtype!r} 指定应答")
        response = client._control_responses[subtype]
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            return response(request)
        return response


class FakeSDKClient:
    """Fake Claude Agent SDK client for SessionActor / SessionManager tests.

    替身发出的是 CLI 写到 stdout 的原始帧（用 ``assistant_frame`` 等构造），经
    ``_query.receive_messages()`` 交给 actor，由真实的 SDK 解析器解析；替身不模拟 CLI 的队列逻辑。

    - `async with`：`__aenter__` 记录 connect 的 current_task，`__aexit__` 记录 disconnect
    - `method_tasks`: dict[str, list[asyncio.Task]] 记录每个方法被调用时的 task
    - `frames`：首次 `query()` 后依次发出的首轮原始帧；之后用 `push_frame` 按脚本发帧。帧可以是
      ``replay_frame()`` 这类在发出时按替身状态生成帧的函数
    - `sent_messages`：ArcReel 送入的用户消息帧（带 uuid）；`sent_queries` 是其中的消息内容
    - 一轮在 result 帧处结束；不发 result 帧，这一轮就一直在途
    - `interrupt_frame`：`interrupt()` 被调用时发出的帧（通常是该轮的 result）
    - `control_responses`：按控制请求 subtype 指定应答——应答 dict、要抛出的异常，
      或接收请求返回应答的函数（可在其中 `push_frame`）；发出的请求记录在 `control_requests`
    - `connect_error`：`__aenter__` 时抛出的异常，用于模拟连接失败
    """

    def __init__(
        self,
        frames: list[ScriptedFrame] | None = None,
        *,
        interrupt_frame: dict[str, Any] | None = None,
        control_responses: Mapping[str, _ControlResponse] | None = None,
        connect_error: Exception | None = None,
        set_model_error: Exception | None = None,
        context_usage: dict[str, Any] | Exception | Callable[[], dict[str, Any] | None] | None = None,
    ):
        self._initial_frames = list(frames) if frames else []
        self._interrupt_frame = interrupt_frame
        self._control_responses: dict[str, _ControlResponse] = dict(control_responses or {})
        self._connect_error = connect_error
        self._set_model_error = set_model_error
        self._context_usage = context_usage
        self._frames: asyncio.Queue[Any] = asyncio.Queue()
        self._query = _FakeQuery(self)
        self.method_tasks: dict[str, list[asyncio.Task]] = {}
        self.sent_queries: list = []
        self.sent_messages: list[dict[str, Any]] = []
        self.control_requests: list[dict[str, Any]] = []
        self.set_model_calls: list[str | None] = []
        self.context_usage_calls: int = 0
        self.interrupted = False
        self.disconnected = False
        self._stream_closed = False

    def _record(self, method: str) -> None:
        self.method_tasks.setdefault(method, []).append(asyncio.current_task())

    async def __aenter__(self):
        self._record("connect")
        if self._connect_error is not None:
            raise self._connect_error
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._record("disconnect")
        self.disconnected = True
        return False

    async def query(self, prompt, session_id: str = "default") -> None:
        self._record("query")
        if isinstance(prompt, str):
            self.sent_queries.append(prompt)
        else:
            async for message in prompt:
                self.sent_messages.append(message)
                self.sent_queries.append(message["message"]["content"])
        # As with the real CLI: the first-turn reply is produced only after the prompt is received
        for frame in self._initial_frames:
            await self._frames.put(frame(self) if callable(frame) else frame)
        self._initial_frames.clear()

    async def interrupt(self) -> None:
        self._record("interrupt")
        self.interrupted = True
        if self._interrupt_frame is not None:
            await self._frames.put(self._interrupt_frame)

    async def set_model(self, model: str | None = None) -> None:
        self._record("set_model")
        self.set_model_calls.append(model)
        if self._set_model_error is not None:
            raise self._set_model_error

    async def get_context_usage(self) -> dict[str, Any] | None:
        self._record("get_context_usage")
        self.context_usage_calls += 1
        source = self._context_usage
        if isinstance(source, Exception):
            raise source
        if callable(source):
            result = source()
            if inspect.isawaitable(result):
                return await result
            return result
        return source

    def push_frame(self, frame: ScriptedFrame) -> None:
        """Test helper: make the CLI emit one raw frame while running."""
        self._frames.put_nowait(frame(self) if callable(frame) else frame)

    def respond_control(self, subtype: str, response: _ControlResponse) -> None:
        """Test helper: set the reply for later control requests of this subtype."""
        self._control_responses[subtype] = response

    def close_stream(self) -> None:
        """Test helper: simulate the CLI exiting; the raw frame stream ends after the emitted frames are read."""
        self._frames.put_nowait(_STREAM_EOF)

    # Backward compatibility: keep the original method signatures (old tests still use `await client.connect()` / `await client.disconnect()`)
    async def connect(self) -> None:
        self._record("connect")
        if self._connect_error is not None:
            raise self._connect_error

    async def disconnect(self) -> None:
        self._record("disconnect")
        self.disconnected = True


async def build_managed_with_actor(
    *,
    session_id: str = "s1",
    project_name: str = "demo",
    status: str = "idle",
    frames: list[dict] | None = None,
    on_message_hook=None,
):
    """Test helper: create SessionActor + ManagedSession around FakeSDKClient and start the actor.

    Returns (managed, actor, client). After the test, call `await managed.send_disconnect()` to clean up, or let the
    caller manage the lifecycle.
    """
    from contextlib import asynccontextmanager

    from server.agent_runtime.message_serialization import message_to_dict
    from server.agent_runtime.session_actor import SessionActor
    from server.agent_runtime.session_manager import ManagedSession

    client = FakeSDKClient(frames=frames)

    @asynccontextmanager
    async def _factory_cm():
        async with client as c:
            yield c

    managed_ref: list = [None]

    def _on_message(raw_msg):
        m = managed_ref[0]
        if m is None:
            return
        # As with the production callback: the actor hands over SDK messages, and the session layer handles their serialized dict
        msg = message_to_dict(raw_msg)
        if on_message_hook is not None:
            on_message_hook(m, msg)
        else:
            m._on_actor_message(msg)

    actor = SessionActor(client_factory=_factory_cm, on_message=_on_message)
    managed = ManagedSession(
        session_id=session_id,
        actor=actor,
        status=status,
        project_name=project_name,
    )
    managed_ref[0] = managed
    await actor.start()
    return managed, actor, client


def fake_reference_request_facts(
    *,
    durations: tuple[int, ...] = (),
    failures: Mapping[str, Any] | None = None,
    **overrides: Any,
):
    """Video request facts lookup for the reference-route request projection: returns prebuilt result objects per bucket.

    ``failures`` gives a ``VideoRequestFactsFailure`` per bucket, returned as-is for matching buckets; other buckets get
    successful facts built from ``durations`` and ``overrides`` (``tests.factories.make_video_request_facts``).
    """

    from tests.factories import make_video_request_facts

    async def lookup(generation_type):
        if failures is not None and generation_type in failures:
            return failures[generation_type]
        fields: dict[str, Any] = {
            "route": "reference_video",
            "generation_type": generation_type,
            "provider_id": "fake",
            "model_id": "fake-model",
            "resolution": "1080p",
            "supported_durations": durations,
            "allowed_durations": durations,
            "max_reference_images": 9,
            "audio_switch_controllable": True,
        }
        fields.update(overrides)
        return make_video_request_facts(**fields)

    return lookup


def fake_reference_request_projector(
    *,
    durations: tuple[int, ...] | None = None,
    provider_id: str = "fake",
    model_id: str = "fake-model",
    max_reference_images: int | None = 9,
    text_to_video: bool = True,
    request_facts=None,
):
    """Build an async test entry that uses the real asset hydration and projection rules and only replaces the video request
    facts.

    When ``request_facts`` is given it is used as-is as the per-bucket lookup (see
    :func:`fake_reference_request_facts`), otherwise it is built from the other arguments.
    """

    from lib.script.reference_video.request_projection import (
        FilesystemReferenceAssets,
        ReferenceRequestOptions,
        ReferenceUnitRequestProjection,
        ReferenceUnitRequestProjector,
        resolve_reference_assets,
    )

    if request_facts is not None:
        if (
            durations is not None
            or provider_id != "fake"
            or model_id != "fake-model"
            or max_reference_images != 9
            or text_to_video is not True
        ):
            raise ValueError("request_facts cannot be combined with facts construction fields")
        facts_lookup = request_facts
    else:
        if durations is None:
            raise ValueError("durations are required when request_facts are not supplied")
        facts_lookup = fake_reference_request_facts(
            durations=durations,
            provider_id=provider_id,
            model_id=model_id,
            max_reference_images=max_reference_images,
            text_to_video=text_to_video,
        )

    async def _project(
        *,
        project: dict,
        script: dict,
        unit: dict,
        project_path: Path,
        options: ReferenceRequestOptions | None = None,
        **_kwargs: object,
    ) -> ReferenceUnitRequestProjection:
        return await ReferenceUnitRequestProjector(
            facts_lookup,
            FilesystemReferenceAssets(project_path),
        ).project_current(
            project=project,
            script=script,
            unit=unit,
            resolved_assets=resolve_reference_assets(project, project_path, unit),
            options=options,
        )

    return _project


class FakeConfigResolver:
    """Hand-written double for the capability resolver seam: answers video capabilities per bucket without touching the
    config DB.

    Agent tool tests assembling ``ToolHarness`` and any production entry that takes a ``config_resolver`` keyword
    (``MediaGenerator``, capability-dict getters like ``project_video_caps``) can inject this class, instead of replacing
    those getters wholesale: the replaced getters contain the soft fallbacks and audio-tier derivation, which are exactly
    the behavior tests must protect. This class does not implement execution model resolution or per-model capability
    synthesis; consumer tests of video request facts use ``set_video_request_facts`` from ``tests/conftest.py`` to supply
    fact results directly.

    ``by_generation_type`` is for paths that branch per bucket (reference-to-video units without references go to the
    i2v bucket): keys are ``VideoGenerationType`` literals, values are fields overlaid on the base capabilities.
    ``error`` / ``generate_audio_error`` trigger the soft-fallback branches without further patching.
    ``image_resolution`` is the image resolution tier, which the grid tier gate reads.
    """

    def __init__(
        self,
        *,
        supported_durations: tuple[int, ...] | list[int] = (4, 6, 8),
        default_duration: int | None = 4,
        provider_id: str = "fake",
        model: str = "fake-video",
        max_reference_images: int | None = 3,
        max_reference_audio_count: int = 0,
        reference_audio_per_image: bool = False,
        generate_audio: bool = True,
        requested_generate_audio: bool = True,
        voice_consistency: str = "soft",
        by_generation_type: Mapping[str, Mapping[str, Any]] | None = None,
        generation_type_errors: Mapping[str, BaseException] | None = None,
        error: BaseException | None = None,
        generate_audio_error: BaseException | None = None,
        image_backend: tuple[str, str] = ("gemini-aistudio", "gemini-3-pro-image"),
        image_backend_error: BaseException | None = None,
        reference_payload_limits: tuple[int, int] | None = None,
        image_resolution: str = "1080p",
        **extra: Any,
    ) -> None:
        self._base: dict[str, Any] = {
            "provider_id": provider_id,
            "model": model,
            "supported_durations": list(supported_durations),
            "max_duration": max(supported_durations) if supported_durations else 0,
            "max_reference_images": max_reference_images,
            "max_reference_audio_count": max_reference_audio_count,
            "reference_audio_per_image": reference_audio_per_image,
            "generate_audio": generate_audio,
            "requested_generate_audio": requested_generate_audio,
            "voice_consistency": voice_consistency,
            "source": "registry",
            "default_duration": default_duration,
            **extra,
        }
        self._by_generation_type = {key: dict(value) for key, value in (by_generation_type or {}).items()}
        self._generation_type_errors = dict(generation_type_errors or {})
        self._error = error
        self._generate_audio_error = generate_audio_error
        self._image_backend = image_backend
        self._image_backend_error = image_backend_error
        self._reference_payload_limits = reference_payload_limits
        self._image_resolution = image_resolution
        self.generation_type_calls: list[str | None] = []
        self.project_payloads: list[dict[str, Any]] = []
        self.image_generation_type_calls: list[str | None] = []
        self.generate_audio_calls: list[dict[str, Any] | None] = []
        self.generate_audio_project_names: list[str | None] = []
        self.reference_limits_calls: list[str | None] = []

    @asynccontextmanager
    async def session(self, *, snapshot_settings: bool = False):
        del snapshot_settings
        yield self

    def caps_for(self, generation_type: str | None = None) -> dict[str, Any]:
        """That bucket's capability dict (same shape as production returns), for tests to compare against expectations
        directly.
        """
        caps = dict(self._base)
        caps.update(self._by_generation_type.get(generation_type or "", {}))
        durations = caps.get("supported_durations") or []
        caps["max_duration"] = max(durations) if durations else 0
        return caps

    async def video_capabilities_for_project(
        self,
        project: dict[str, Any],
        *,
        generation_type: str | None = None,
    ) -> dict[str, Any]:
        self.project_payloads.append(project)
        return self._resolve(generation_type)

    def fake_video_read_snapshot(self, project: dict[str, Any] | None, generation_type: str | None = None) -> Any:
        from lib.capabilities.kernel import AudioProtocol, Endpoint, resolve
        from lib.video_runtime.resolution import VideoReadSnapshot

        if project is not None:
            self.project_payloads.append(project)
        caps = self._resolve(generation_type)
        durations = tuple(caps.get("supported_durations") or ())
        endpoint = Endpoint(
            "video",
            slots=frozenset({"text_to_video", "first_frame", "last_frame", "reference_images"}),
            audio=AudioProtocol.SWITCH,
            defaults={"durations": durations},
        )
        snapshot = resolve(
            endpoint,
            facts={"durations": durations},
            provider_id=str(caps.get("provider_id", "fake")),
            model_id=str(caps.get("model", "fake-video")),
        )
        return VideoReadSnapshot(snapshot=snapshot, requested_audio=bool(caps.get("requested_generate_audio", True)))

    async def resolve_resolution(self, project: dict[str, Any], provider_id: str, model_id: str) -> str:
        del project, provider_id, model_id
        return self._image_resolution

    async def configured_image_identity(
        self,
        project: dict[str, Any] | None,
        payload: dict[str, Any] | None,
        generation_type: str,
    ) -> Any:
        """解析图像供应商；``image_backend_error`` 给「项目槽位解析不出可用供应商」那条路径。"""
        from lib.config.resolver import ProviderModel

        del project, payload
        self.image_generation_type_calls.append(generation_type)
        if self._image_backend_error is not None:
            raise self._image_backend_error
        return ProviderModel(*self._image_backend)

    async def video_generate_audio_for_project(self, project: dict[str, Any] | None) -> bool:
        self.generate_audio_calls.append(project)
        if self._generate_audio_error is not None:
            raise self._generate_audio_error
        return bool(self._base["requested_generate_audio"])

    async def video_generate_audio(self, project_name: str | None = None) -> bool:
        """Production read point of the same name (by project name): shares one config value with
        ``video_generate_audio_for_project``.

        The two read points each record their own arguments (this one takes the project name, the per-project one takes the
        project dict); the record lists are not merged, so a test's equality assertions are not polluted by calls from the
        other path.
        """
        self.generate_audio_project_names.append(project_name)
        if self._generate_audio_error is not None:
            raise self._generate_audio_error
        return bool(self._base["requested_generate_audio"])

    async def reference_payload_limits(self, provider_id: str | None = None) -> tuple[int, int]:
        """Reference image payload limits (total, per image); when not configured explicitly, the same conservative service-layer
        defaults as production.
        """
        self.reference_limits_calls.append(provider_id)
        if self._reference_payload_limits is not None:
            return self._reference_payload_limits
        from lib.config.service import (
            DEFAULT_REFERENCE_SINGLE_MAX_BYTES,
            DEFAULT_REFERENCE_TOTAL_MAX_BYTES,
        )

        return DEFAULT_REFERENCE_TOTAL_MAX_BYTES, DEFAULT_REFERENCE_SINGLE_MAX_BYTES

    def _resolve(self, generation_type: str | None) -> dict[str, Any]:
        self.generation_type_calls.append(generation_type)
        if self._error is not None:
            raise self._error
        bucket_error = self._generation_type_errors.get(generation_type or "")
        if bucket_error is not None:
            raise bucket_error
        return self.caps_for(generation_type)


class _SteppingClock:
    """``AsyncClock`` double: each read of ``monotonic`` advances ``step`` seconds, and ``sleep`` only yields the event loop."""

    def __init__(self, step: float) -> None:
        self._ticks = itertools.count(0.0, step)

    def monotonic(self) -> float:
        return next(self._ticks)

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(0)


@contextmanager
def bounded_poll_clock(step: float = 30.0) -> Generator[None]:
    """The single double entry for polling and retry waits: sleep does not really wait, and each clock read advances step
    seconds.

    It binds the stepping fake clock to the current context via ``lib.infra.retry.bind_clock``, so the backoff of
    ``retry_async`` and the poll interval of ``poll_with_retry`` both use it; the binding only affects this context and
    its derived tasks, leaving waits and event-loop timing of other tests in the same process alone.

    When terminal-state detection breaks (treating a ready task as "still running"), a poll that does not really wait
    would spin forever with near-zero real time, so the test hangs instead of failing. The fake clock makes such bugs hit
    ``max_wait`` and raise ``TimeoutError`` within a few dozen polls: red fast and readable.
    """
    from lib.infra.retry import bind_clock

    with bind_clock(_SteppingClock(step)):
        yield


@contextmanager
def captured_provider_job_ids(fail: Exception | None = None) -> Generator[list[dict[str, Any]]]:
    """Hand-written double for the provider_job_id write-back: takes the write-back arguments without touching the DB.

    ``persist_provider_job_id`` is the backend's DB boundary, and tests of each submit-poll backend only care about "what
    was written back". It yields a list of records filed by argument name, so assertions are on record contents rather
    than the double's call object; when a non-worker path (``task_id=None``) skips the write-back the list stays empty.
    With ``fail`` given, the write-back raises it instead, to simulate a DB write failure.
    """
    records: list[dict[str, Any]] = []

    async def _record(
        task_id: str,
        job_id: str,
        *,
        provider: str,
        endpoint: str | None = None,
        base_url: str | None = None,
    ) -> None:
        if fail is not None:
            raise fail
        records.append(
            {
                "task_id": task_id,
                "job_id": job_id,
                "provider": provider,
                "endpoint": endpoint,
                "base_url": base_url,
            }
        )

    with patch("lib.backends.backend_runtime.persist_provider_job_id", _record):
        yield records


@contextmanager
def captured_ark_clients(module: str, client: Any = None) -> Generator[list[dict[str, Any]]]:
    """Recorder for create_ark_client: takes the client construction arguments and returns the given (or an empty) client
    double.

    The three Ark backends (text / image / video) each reference this factory from their own module, whose path the
    caller provides. Assertions on base_url normalization and auth pass-through are on the recorded construction
    arguments, not on the double's call object.
    """
    from unittest.mock import MagicMock

    created: list[dict[str, Any]] = []
    instance = MagicMock() if client is None else client

    def _create(**kwargs: Any) -> Any:
        created.append(kwargs)
        return instance

    with patch(f"{module}.create_ark_client", _create):
        yield created


@contextmanager
def captured_openai_clients(client: Any = None) -> Generator[list[dict[str, Any]]]:
    """Recorder for AsyncOpenAI construction: takes the client construction arguments and returns the given (or an empty)
    client double.

    The OpenAI-compatible family (openai / agnes text, openai image and video, openai TTS, dashscope and minimax video)
    all get this SDK entry via ``lib.backends.openai_shared``, and the construction arguments are the contract at that
    boundary: auth, base_url normalization, timeout. Assertions are on the recorded construction arguments, not on the
    double's call object.
    """
    from unittest.mock import AsyncMock

    created: list[dict[str, Any]] = []
    instance = AsyncMock() if client is None else client

    def _create(**kwargs: Any) -> Any:
        created.append(kwargs)
        return instance

    with patch("lib.backends.openai_shared.AsyncOpenAI", _create):
        yield created


@contextmanager
def patched_genai_client(client: Any = None, *, error: Exception | None = None) -> Generator[Any]:
    """替换 Google SDK 客户端构造；可返回给定客户端或模拟构造失败。"""
    with patch("google.genai.Client", side_effect=error) as factory:
        if client is not None:
            factory.return_value = client
        yield factory


class _BlockingFileReadGate:
    """Hold the sync read of a given path behind a gate, to observe whether the async production path offloads that read to
    a thread.

    If the read still runs on the event-loop thread, the loop stops inside the gate, the test coroutine cannot advance to
    ``release()``, and after waiting for release times out the gate records ``event_loop_blocked`` and finishes the read
    as usual (no exception; see ``enter_read`` for why). Once the read is offloaded to a thread the loop advances
    normally and the read finishes on release. The verdict comes from ``assert_read_was_offloaded()``, asserting that the
    loop can advance, not looking at call records.
    """

    TIMEOUT_SECONDS = 5.0

    def __init__(self, path: Path, method: str) -> None:
        self.path = path
        self.method = method
        self.event_loop_blocked = False
        self._started = threading.Event()
        self._release = threading.Event()

    def enter_read(self) -> None:
        """Called inside the gate: register that the read has started and wait for the test to release it.

        If release never comes, only record ``event_loop_blocked`` and finish the read as usual without raising: the path
        under test often has a retry decorator, and a raise would be swallowed by the retry, pass through the already
        released gate the second time, and turn a red test green.
        """
        self._started.set()
        if not self._release.wait(self.TIMEOUT_SECONDS):
            self.event_loop_blocked = True

    async def wait_until_read_started(self) -> None:
        """Wait until the read inside the gate starts. If the read is not offloaded the event loop is blocked and this await
        cannot return.
        """
        started = await asyncio.to_thread(self._started.wait, self.TIMEOUT_SECONDS)
        assert started, f"{self.path.name} 的 {self.method} 未在 {self.TIMEOUT_SECONDS} 秒内开始"

    def release(self) -> None:
        self._release.set()

    def assert_read_was_offloaded(self) -> None:
        assert not self.event_loop_blocked, f"{self.path.name} 的 {self.method} 卡在事件循环线程上：该读未卸载到线程"


@contextmanager
def blocking_file_read_gate(
    monkeypatch: Any,
    path: Path,
    *,
    method: str = "read_bytes",
) -> Generator[_BlockingFileReadGate]:
    """Install a gate on the ``Path.<method>`` read of *path* at the file-system boundary."""
    gate = _BlockingFileReadGate(path, method)
    original = getattr(Path, method)
    target = path.resolve()

    def gated(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.resolve() == target:
            gate.enter_read()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, gated)
    try:
        yield gate
    finally:
        gate.release()


def hook_claim_recheck(monkeypatch, *, before=None, after_first_pass=None) -> None:
    """Insert an artifact change at the claim recheck before a canonical image task is submitted, then let the real recheck
    run.

    ``before`` runs before every recheck (a change after reference images are frozen and before sending to the provider);
    ``after_first_pass`` runs only once after the first recheck passes, to verify the second checkpoint before the
    provider call.
    """

    from server.services.tasks import generation_tasks

    real_recheck = generation_tasks.assert_current_artifact_input_claims_usable
    fired = False

    def _recheck(*args, **kwargs):
        nonlocal fired
        if before is not None:
            before()
        result = real_recheck(*args, **kwargs)
        if after_first_pass is not None and not fired:
            fired = True
            after_first_pass()
        return result

    monkeypatch.setattr(generation_tasks, "assert_current_artifact_input_claims_usable", _recheck)


async def refuse_resume_execution(task: dict[str, Any], *, job_id: str) -> dict[str, Any]:
    """Double for the generation worker's resume executor: tests should never reach resume; reaching it fails the test."""
    raise AssertionError(f"unexpected resume execution: {task.get('task_id')}")


def bind_safe_session_factory(monkeypatch, factory) -> None:
    """Point the ``safe_session_factory`` the generation worker uses to open its own sessions at the given session factory.

    The worker's ``_requeue_single_task`` and ``CapacityTable.from_db`` open their own sessions through this name, imported
    at module level, bypassing the injected queue; at dispatch, ``lib.config.service.read_video_poll_timeout_seconds``,
    which reads the global poll timeout, imports the global name on ``lib.db`` late inside the function, so both are
    replaced together. The factory is given by the caller: a real-DB ``async_sessionmaker``, or a context manager that
    yields only a fake session.
    """
    monkeypatch.setattr("lib.db.safe_session_factory", factory)
    monkeypatch.setattr("lib.generation.generation_worker.safe_session_factory", factory)


class HangingProcess:
    """Subprocess double that never exits on its own (asyncio Process shape); whether it responds to terminate is
    configurable.
    """

    def __init__(self, *, honors_terminate: bool) -> None:
        self._honors_terminate = honors_terminate
        self._exited = asyncio.Event()
        self.waiting = asyncio.Event()
        self.terminate_requested = asyncio.Event()
        self.returncode: int | None = None
        self.signals: list[str] = []

    def terminate(self) -> None:
        self.signals.append("terminate")
        self.terminate_requested.set()
        if self._honors_terminate:
            self._exit(-15)

    def kill(self) -> None:
        self.signals.append("kill")
        self._exit(-9)

    def _exit(self, code: int) -> None:
        self.returncode = code
        self._exited.set()

    async def wait(self) -> int:
        self.waiting.set()
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode

    async def communicate(self) -> tuple[bytes, None]:
        await self.wait()
        return b"", None


def use_private_tempdir(monkeypatch, root: Path) -> Path:
    """让 ``tempfile`` 的默认临时根指向用例私有目录 *root* 并返回它。

    进程共享的系统 tempdir 会被并行用例或其他 worktree 写入；断言「临时产物已清理」的用例要在私有目录里观察。
    """
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def observe_file_lock_contention(monkeypatch) -> asyncio.Event:
    contended = asyncio.Event()
    lock = portalocker.lock

    def observe_lock_attempt(handle, flags):
        try:
            lock(handle, flags)
        except portalocker.AlreadyLocked:
            contended.set()
            raise

    monkeypatch.setattr(portalocker, "lock", observe_lock_attempt)
    return contended


def use_project_manager(monkeypatch, pm: Any) -> None:
    """Make the project entries, routes and task execution modules that read ``get_project_manager()`` all get *pm*.

    In production these modules share one process-level singleton; tests install the double into all callers in the same
    shape, rather than only replacing the one in the module under test. Both a real ``ProjectManager`` and a double that
    only implements the methods used can be passed.
    """
    for_pm = lambda: pm  # noqa: E731 -- 同一个工厂装到下列每个调用方
    monkeypatch.setattr("lib.asset_library.ingest.get_project_manager", for_pm)
    monkeypatch.setattr("lib.project.project_manager.get_project_manager", for_pm)
    monkeypatch.setattr("lib.video_runtime.text.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.project.model_references.get_project_manager", for_pm)
    monkeypatch.setattr("lib.generation.asset_admission.get_project_manager", for_pm)
    monkeypatch.setattr("lib.project.project_migration_guard.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.asset_sheets.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.assets.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.characters.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.derivative_uploads.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.file_view.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.files.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.generate.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.grids.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.object_storage.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.products.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.projects.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.provider_asset_links.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.project_migration.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.project_trash.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.reference_videos.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.shot_uploads.get_project_manager", for_pm)
    monkeypatch.setattr("server.routers.versions.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.currency.upload_finalize.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.grid.grid_split.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.project.end_frame.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.project.provider_asset_import.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.tasks.generation_context.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.tasks.generation_tasks.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.tasks.image_edit_tasks.get_project_manager", for_pm)
    monkeypatch.setattr("server.services.tasks.reference_video_tasks.get_project_manager", for_pm)


def use_generation_context(monkeypatch, resolve: Callable[..., Any]) -> None:
    """生成任务执行链各入口的 ``resolve_generation_context`` 都换成 *resolve*（返回固定上下文的 async 函数）。

    生成任务、正式图提交与参考视频任务各自在模块顶部导入这个解析函数，一处换掉就有一条链拿到真实解析。

    ``MagicMock`` 替身生成器没有显式给出 ``choose_reference_image_assets`` 时，按「没有适用的供应商素材关联」
    补上：每张参考图都照常发送图片内容。选用规则本身由 ``tests/integration/lib/asset_library`` 覆盖。
    """

    async def _resolve(*args, **kwargs):
        ctx = await resolve(*args, **kwargs)
        generator = getattr(ctx, "generator", None)
        if isinstance(generator, MagicMock) and not isinstance(generator.choose_reference_image_assets, AsyncMock):
            generator.choose_reference_image_assets = AsyncMock(side_effect=lambda sources: (None,) * len(sources))
        return ctx

    monkeypatch.setattr("server.services.tasks.formal_image_commit.resolve_generation_context", _resolve)
    monkeypatch.setattr("server.services.tasks.generation_tasks.resolve_generation_context", _resolve)
    monkeypatch.setattr("server.services.tasks.reference_video_tasks.resolve_generation_context", _resolve)


def use_image_admission_context(monkeypatch, resolve: Callable[..., Any]) -> None:
    """图片预览和入队预检解析图片 lane 时，用同一个 *resolve* 替身。"""
    monkeypatch.setattr("server.services.admission.image_references.resolve_generation_context", resolve)


def use_video_thumbnail_extractor(monkeypatch, extract: Callable[..., Any]) -> None:
    """Replace thumbnail frame extraction of video tasks and reference video tasks with *extract*, so tests do not call real
    ffmpeg.
    """
    monkeypatch.setattr("server.services.tasks.generation_tasks.extract_video_thumbnail", extract)
    monkeypatch.setattr("server.services.tasks.reference_video_tasks.extract_video_thumbnail", extract)


def use_text_generator(monkeypatch, create: Callable[..., Any]) -> None:
    """Replace ``TextGenerator.create`` with *create*: every caller that gets a text model through it gets the double
    generator.
    """
    monkeypatch.setattr("lib.backends.text_generator.TextGenerator.create", create)


def use_text_backend_sessions(monkeypatch, factory) -> None:
    """文本运行时经 *factory* 解析真实模型配置，不替换模型解析器。"""
    monkeypatch.setattr("lib.db.async_session_factory", factory)


def bind_session_factory(monkeypatch, factory) -> None:
    """Bind the runtime database to *factory* (usually conftest's ``db_factory``) everywhere the code reads it.

    YouReel fork: a test-side stand-in for upstream's ``set_runtime_database`` (test-infrastructure rework ba6a32387,
    not taken; it changed ``lib.db.engine``). Three layers, all restored by *monkeypatch* on teardown:

    1. ``lib.db.engine.async_session_factory``: ``safe_session_factory`` and ``get_async_session`` look this module
       global up at call time, so they (and every module that imported them, e.g. ``GenerationQueue`` via
       ``safe_session_factory``) follow without being replaced themselves;
    2. ``lib.db.async_session_factory``: late ``from lib.db import async_session_factory`` inside functions;
    3. every already-imported module attribute still holding the original factory object (modules that bound
       ``from lib.db import async_session_factory`` at module top: routers, services, the generation worker ...).

    Modules imported only after this call bind the test factory directly (they read ``lib.db`` at import time).
    A module a test already pointed at another double (``use_projects_session_factory`` etc.) holds that double, not
    the original, and is left alone.
    """
    import lib.db
    import lib.db.engine

    originals = {id(lib.db.engine.async_session_factory), id(lib.db.async_session_factory)}
    for module_name, module in list(sys.modules.items()):
        if module is None or module_name == "lib.db.engine":
            continue
        try:
            namespace = vars(module)
        except TypeError:
            continue
        for attr, value in list(namespace.items()):
            if id(value) in originals and value is not factory:
                monkeypatch.setattr(module, attr, factory)
    monkeypatch.setattr(lib.db.engine, "async_session_factory", factory)


def use_projects_session_factory(monkeypatch, factory) -> None:
    """项目路由开数据库会话改用 *factory*。

    ``server.routers.projects`` 在模块顶部绑定了 ``async_session_factory``（归档导入的收尾与正式提交、配置解析都经它），
    :func:`bind_session_factory` 替换不到。
    """
    monkeypatch.setattr("server.routers.projects.async_session_factory", factory)


def use_assets_router_sessions(monkeypatch, factory) -> None:
    """全局资产库路由经 *factory* 开数据库会话：它在模块顶部绑定了 ``async_session_factory``。"""
    monkeypatch.setattr("server.routers.assets.async_session_factory", factory)


def use_system_config_router_sessions(monkeypatch, factory) -> None:
    """系统配置路由经 *factory* 开数据库会话：它在模块顶部绑定了 ``async_session_factory``。"""
    monkeypatch.setattr("server.routers.system_config.async_session_factory", factory)


def use_generation_worker_sessions(monkeypatch, factory) -> None:
    """The generation worker opens DB sessions through *factory*: it binds ``async_session_factory`` at module top."""
    monkeypatch.setattr("lib.generation.generation_worker.async_session_factory", factory)


def use_object_storage_sdk(monkeypatch, factory: Callable[..., Any]) -> None:
    """对象存储的网络边界：``create_sdk_client`` 改调 *factory*（收 ``ObjectStorageConfig``，返回 TOS SDK 客户端替身）。

    TOS SDK 基于 requests，不经 httpx，respx 拦不到；所有对象存取都经这一处构造客户端。
    """
    monkeypatch.setattr("lib.object_storage.client.create_sdk_client", factory)


def use_sdk_client(monkeypatch, factory: Callable[..., Any]) -> None:
    """Make ``SessionManager`` call *factory* when building the SDK client (takes ``options``, usually returns
    :class:`FakeSDKClient`).
    """
    monkeypatch.setattr("server.agent_runtime.session_manager.ClaudeSDKClient", factory)


def use_artifact_registration(monkeypatch, register: Callable[..., Any]) -> None:
    """Make canonical artifact registration call *register* (takes ``project_path, key``), to record what was registered or
    inject a registration failure.

    The disk-write exit imports ``register_current_artifact_if_provable`` late inside the function, so replacing the name
    on ``artifact_activation`` takes effect.
    """
    monkeypatch.setattr("lib.artifacts.artifact_activation.register_current_artifact_if_provable", register)


def use_upload_claim_registration(monkeypatch, register: Callable[..., Any]) -> None:
    """用户上传成品的产物登记（``register_current_resource_artifact``）改调 *register*，用来注入登记失败。

    上传与导入的正式写入在 ``server.services.currency.upload_finalize`` 里登记，提交钩子失败时整次写入回滚。
    """
    monkeypatch.setattr("server.services.currency.upload_finalize.register_current_resource_artifact", register)


def use_provider_env(monkeypatch, load: Callable[..., Any]) -> None:
    """Make Agent session option assembly call *load* (async, returns the env vars to inject) for provider env vars instead
    of reading the DB.
    """
    monkeypatch.setattr("server.agent_runtime.options_assembler.load_provider_env_overrides", load)


def use_reference_projection(monkeypatch, project: Callable[..., Any]) -> None:
    """Replace the unit request projection of the reference video route and video batch admission with *project* (same
    signature as ``project_reference_unit_request``).
    """
    monkeypatch.setattr("server.routers.reference_videos.project_reference_unit_request", project)
    monkeypatch.setattr("server.services.admission.video_batch_admission.project_reference_unit_request", project)


def use_active_tasks_lookup(monkeypatch, lookup: Callable[..., Any]) -> None:
    """Make video batch admission call *lookup* (async, returns the in-flight task list) for in-flight tasks instead of
    going through the generation queue.
    """
    monkeypatch.setattr("server.services.admission.video_batch_admission.get_active_tasks_for_resources", lookup)


def fail_project_json_write(monkeypatch, project_file: Path, *, after_write: bool = False) -> None:
    """Make ``ProjectManager`` raise ``OSError("injected project write failure")`` when writing *project_file*; other files
    are written as usual.

    Failure injection at the file-system boundary: verifies that the manifest and disk files stay consistent when the
    project.json write fails.
    """
    import lib.project.project_manager as project_manager_module

    real_write = project_manager_module.atomic_write_json

    def _fail_project_write(path, data):
        if path == project_file:
            if after_write:
                real_write(path, data)
            raise OSError("injected project write failure")
        return real_write(path, data)

    monkeypatch.setattr(project_manager_module, "atomic_write_json", _fail_project_write)


def use_generation_queue(monkeypatch, queue: Any) -> None:
    """生成、资产图批量与参考视频路由的 ``get_generation_queue()`` 都返回 *queue*（入队替身）。"""
    monkeypatch.setattr("server.routers.asset_sheets.get_generation_queue", lambda: queue)
    monkeypatch.setattr("server.routers.generate.get_generation_queue", lambda: queue)
    monkeypatch.setattr("server.routers.reference_videos.get_generation_queue", lambda: queue)


def use_video_read_bucket(monkeypatch, handler: Callable[..., Any]) -> None:
    """将 ``VideoRuntime.read_bucket`` 替换为 *handler*。"""
    from lib.video_runtime.resolution import VideoRuntime

    monkeypatch.setattr(VideoRuntime, "read_bucket", handler)


def use_image_read_bucket(monkeypatch, handler: Callable[..., Any]) -> None:
    """Replace ``ImageRuntime.read_bucket`` with *handler*."""
    from lib.video_runtime.image_resolution import ImageRuntime

    monkeypatch.setattr(ImageRuntime, "read_bucket", handler)


def use_image_read_identity(monkeypatch, handler: Callable[..., Any]) -> None:
    """将 ``ImageRuntime.read_identity`` 替换为 *handler*。"""
    from lib.video_runtime.image_resolution import ImageRuntime

    monkeypatch.setattr(ImageRuntime, "read_identity", handler)


def use_audio_read_identity(monkeypatch, handler: Callable[..., Any]) -> None:
    """将 ``AudioRuntime.read_identity`` 替换为 *handler*。"""
    from lib.video_runtime.audio import AudioRuntime

    monkeypatch.setattr(AudioRuntime, "read_identity", handler)


def use_image_assembler(monkeypatch, assemble: Callable[..., Any]) -> None:
    """生成上下文解析时图片装配改调 *assemble*：配置、快照与预检走真实实现，只换掉图片后端构造。"""
    monkeypatch.setattr("server.services.tasks.generation_context.assemble_image", assemble)


async def stage_and_commit(commit_formal_output, staged: Path, current: Path, content: bytes, metadata: dict) -> int:
    """The double generator writes its output and commits the canonical version.

    Like MediaGenerator, it writes staging output and calls the canonical commit callback on a worker thread: the backend
    writes on the thread, and the commit callback runs via ``run_noninterruptible_sync``.
    """

    def _run() -> int:
        staged.write_bytes(content)
        return commit_formal_output(staged, current, metadata)

    return await asyncio.to_thread(_run)
