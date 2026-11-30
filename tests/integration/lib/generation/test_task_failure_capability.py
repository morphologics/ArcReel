"""能力类失败原因的落库编码与多语言渲染。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from arcreel_market_core.video_backend_contract import VideoCapabilityError
from lib.backends.http_status_errors import ArtifactDownloadError, ProviderRejectedError
from lib.backends.image_backends.base import ImageCapabilityError
from lib.config.resolver import ImageBucketCapabilityError, VideoBucketCapabilityError, VideoGenerationType
from lib.custom_provider.comfyui.failures import ComfyuiError
from lib.db.repositories.task_repo import _encode_bounded_cascade_failure
from lib.generation import task_failure
from lib.generation.task_failure import (
    CAPABILITY_FAILURE_CODES,
    FAILURE_CODE_KEYS,
    REFERENCE_PROJECTION_FAILURE_CODES,
    VIDEO_REQUEST_FACTS_FAILURE_CODES,
    bound_reason,
    collapse_cascade_reason,
    encode_failure,
    render_failure,
)
from lib.generation.task_failure_encoding import encode_task_failure_message
from lib.generation.video_request_facts import VideoRequestFactsError, VideoRequestFactsFailure
from lib.i18n import MESSAGES
from lib.i18n import _ as i18n_translate
from lib.infra import error_params
from lib.references.reference_compression import ReferencePayloadFloorError
from lib.script.reference_video.request_projection import ProjectionProblem, ReferenceProjectionBlockedError
from tests.factories import make_display_names


@pytest.mark.parametrize("code", sorted(CAPABILITY_FAILURE_CODES))
def test_capability_code_has_all_three_locales(code):
    """Each code is the key in the errors catalog (identity mapping); all three languages must have a template."""
    assert FAILURE_CODE_KEYS[code] == code
    for locale in ("zh", "en", "vi"):
        assert code in MESSAGES[locale], f"{locale} 缺少 {code}"


def _translator(locale: str):
    """Same shape as ``lib.i18n.get_translator``: binds the locale, which is how the read side calls it."""

    def translate(key: str, **params) -> str:
        return i18n_translate(key, locale=locale, **params)

    return translate


def test_stored_reason_renders_per_locale():
    """The same stored error_message renders as three different texts in the three languages."""
    stored = encode_task_failure_message(
        VideoCapabilityError("video_duration_not_supported", duration=7, supported="5, 10")
    )
    assert stored == '[video_duration_not_supported] {"duration": 7, "supported": "5, 10"}'

    for locale in ("zh", "en", "vi"):
        # Expected values come independently from each locale's template catalog rather than comparing render results
        # with each other -- asserting only "all three differ" would still pass if the zh/en/vi templates or the locale
        # mapping were swapped.
        expected = MESSAGES[locale]["video_duration_not_supported"].format(duration=7, supported="5, 10")
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == expected


def test_artifact_download_failure_is_eligible_for_retry_download():
    stored = encode_task_failure_message(ArtifactDownloadError(detail="cdn unavailable"))

    assert stored == '[artifact_download_failed] {"detail": "cdn unavailable"}'
    for locale in ("zh", "en", "vi"):
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == MESSAGES[locale][
            "task_fail_artifact_download_failed"
        ].format(detail="cdn unavailable")


def test_an_endpoint_whose_media_runtime_is_missing_fails_in_the_reader_s_language():
    """Building the backend fails when the media type is not one of the two a ComfyUI endpoint knows (outside the
    schema; only appears after a manual DB edit).

    That failure must be stored as a structured failure: if stored as bare text, non-Chinese users would see a
    Chinese sentence in the task list.
    """
    stored = encode_task_failure_message(
        ComfyuiError("provider_unsupported_media", provider_id="custom-1", media_type="audio")
    )

    assert stored.startswith("[provider_unsupported_media]")
    for locale in ("zh", "en", "vi"):
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == MESSAGES[locale][
            "task_fail_provider_unsupported_media"
        ].format(**make_display_names(locale).apply({"provider_id": "custom-1", "media_type": "audio"}))


def test_encode_covers_every_capability_exception_type():
    """All three kinds of capability exception use structured encoding instead of being stored as baked-in text."""
    cases = [
        ImageCapabilityError("image_endpoint_mismatch_no_t2i", model="gpt-image-1"),
        VideoCapabilityError("video_start_image_unreadable", model="kling-v1", name="a.png"),
        ReferencePayloadFloorError(),
    ]
    for exc in cases:
        stored = encode_task_failure_message(exc)
        assert stored.startswith(f"[{exc.code}]")
        assert render_failure(stored, _translator("en"), make_display_names("en")) != stored


@pytest.mark.parametrize("code", sorted(REFERENCE_PROJECTION_FAILURE_CODES))
def test_projection_failure_codes_are_machine_encodable_in_all_locales(code: str):
    assert FAILURE_CODE_KEYS[code] == code
    for locale in ("zh", "en", "vi"):
        assert code in MESSAGES[locale], f"{locale} 缺少 {code}"


@pytest.mark.parametrize(
    ("problem", "expected_params"),
    [
        (
            ProjectionProblem(
                code="reference_supported_durations_invalid",
                blocking=True,
                params=(("provider", "fake"), ("model", "bad-model")),
            ),
            {"provider": "fake", "model": "bad-model"},
        ),
        (
            ProjectionProblem(
                code="reference_asset_missing",
                blocking=True,
                params=(
                    ("missing", (("character", "张三"),)),
                    ("missing_text", "character: 张三"),
                ),
            ),
            {
                "missing": (("character", "张三"),),
                "missing_text": "character: 张三",
            },
        ),
    ],
)
def test_projection_failure_preserves_canonical_code_and_params_for_localized_tasks(
    problem: ProjectionProblem, expected_params: dict[str, object]
):
    stored = encode_task_failure_message(ReferenceProjectionBlockedError(problem))
    assert json.loads(stored.split("] ", 1)[1]) == json.loads(json.dumps(expected_params, ensure_ascii=False))
    for locale in ("zh", "en", "vi"):
        expected = MESSAGES[locale][problem.code].format(**make_display_names(locale).apply(expected_params))
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == expected


@pytest.mark.parametrize("code", sorted(VIDEO_REQUEST_FACTS_FAILURE_CODES))
def test_video_request_facts_failure_codes_are_machine_encodable_in_all_locales(code: str) -> None:
    assert FAILURE_CODE_KEYS[code] == code
    for locale in ("zh", "en", "vi"):
        assert code in MESSAGES[locale], f"{locale} 缺少 {code}"


def test_video_request_facts_rejection_keeps_code_and_params_for_localized_tasks() -> None:
    params = {"provider": "gemini-aistudio", "model": "veo", "resolution": "1080p", "capability": "i2v"}
    failure = VideoRequestFactsFailure("video_supported_durations_incompatible", tuple(params.items()))

    stored = encode_task_failure_message(VideoRequestFactsError(failure))

    assert stored.startswith("[video_supported_durations_incompatible]")
    assert json.loads(stored.split("] ", 1)[1]) == params
    for locale in ("zh", "en", "vi"):
        expected = MESSAGES[locale]["video_supported_durations_incompatible"].format(
            **make_display_names(locale).apply(params)
        )
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == expected


#: Video generation no longer reads the failure codes and retry markers removed after the narration delivery;
#: the original text on historical task rows passes through unchanged.
_RETIRED_NARRATED_VIDEO_CODES = (
    "tts_duration_endpoint_fixed",
    "video_shorter_than_tts",
    "video_duration_unavailable",
    "video_request_cost_unavailable",
    "tts_conflicts_with_active_narrated_video",
    "tts_missing",
    "tts_generating",
    "tts_stale",
    "tts_state_unavailable",
    "tts_duration_unavailable",
    "tts_not_configured",
)


@pytest.mark.parametrize("code", _RETIRED_NARRATED_VIDEO_CODES)
def test_retired_narrated_video_codes_are_gone_and_historic_rows_pass_through(code: str) -> None:
    assert code not in FAILURE_CODE_KEYS
    for locale in ("zh", "en", "vi"):
        assert code not in MESSAGES[locale]
    stored = f'[{code}] {{"resource_id": "E1U01"}}'
    assert render_failure(stored, _translator("zh"), make_display_names("zh")) == stored


@pytest.mark.parametrize(
    ("code", "generation_type"),
    [
        ("video_capability_missing_i2v", "i2v"),
        ("video_capability_missing_r2v", "r2v"),
        ("video_capability_reference_unavailable", "r2v"),
    ],
)
def test_encode_video_bucket_capability_error_renders_per_locale(code: str, generation_type: VideoGenerationType):
    """Video parsing-gate exceptions (VideoBucketCapabilityError) also use structured encoding and render in three
    languages on the read side.

    The render result is asserted for each of the three codes: covering only one of them would still pass if the
    other two templates had misspelled placeholders or missing params -- key completeness is guaranteed separately
    by ``test_video_bucket_codes_registered_with_all_three_locales``.
    """
    exc = VideoBucketCapabilityError(
        code=code,
        generation_type=generation_type,
        provider_id="minimax",
        model_id="MiniMax-Hailuo-2.3",
        message=f"lacks {generation_type}",
    )
    stored = encode_task_failure_message(exc)
    assert stored.startswith(f"[{code}]")
    for locale in ("zh", "en", "vi"):
        expected = MESSAGES[locale][code].format(
            **make_display_names(locale).apply({"provider": "minimax", "model": "MiniMax-Hailuo-2.3"})
        )
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == expected


@pytest.mark.parametrize("generation_type", ["t2i", "i2i"])
def test_encode_image_bucket_capability_error_renders_per_locale(generation_type: str):
    """Image parsing-gate exceptions (ImageBucketCapabilityError) share codes with the execution-layer
    ImageCapabilityError and use the same structured encoding.
    """
    exc = ImageBucketCapabilityError(generation_type=generation_type, provider_id="custom-3", model_id="relay-img")
    stored = encode_task_failure_message(exc)
    code = f"image_capability_missing_{generation_type}"
    assert stored.startswith(f"[{code}]")
    for locale in ("zh", "en", "vi"):
        expected = MESSAGES[locale][code].format(
            **make_display_names(locale).apply({"provider": "custom-3", "model": "relay-img"})
        )
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == expected


@pytest.mark.parametrize(
    "code",
    [
        "video_capability_missing_i2v",
        "video_capability_missing_r2v",
        "video_capability_reference_unavailable",
    ],
)
def test_video_bucket_codes_registered_with_all_three_locales(code):
    """Parsing-gate codes are an identity mapping of errors catalog keys; templates exist in all three languages."""
    assert FAILURE_CODE_KEYS[code] == code
    for locale in ("zh", "en", "vi"):
        assert code in MESSAGES[locale], f"{locale} 缺少 {code}"


def test_encode_stringifies_non_json_params():
    """Params values that are not native JSON types degrade to strings; encoding must not raise on the failure path.

    ``video_duration_invalid`` echoes the raw value the caller rejected, whose type is not controlled.
    """
    stored = encode_task_failure_message(VideoCapabilityError("video_duration_invalid", duration=Path("weird")))
    assert json.loads(stored.split("] ", 1)[1]) == {"duration": "weird"}


def test_bound_reason_preserves_scalar_param_types():
    """Trimming must not change the types of other params in the same failure.

    Trimming passes over the whole params at once: as soon as any param is too long and triggers trimming, every
    scalar carried by the same failure gets normalized too. Turning native JSON scalars into text makes them stored
    back with quotes on re-encoding (``42`` becomes ``"42"``, ``True`` becomes ``"true"``, ``None`` becomes
    ``"null"``), changing the param types of the stored envelope; if a template uses a placeholder with a type
    specifier (e.g. ``{n:d}``), the exception raised by ``str.format`` is swallowed by
    ``lib/i18n/__init__.py::_`` and the bare placeholder is finally shown to the user.
    """
    stored = encode_failure("resume_expired_detail", detail="x" * 3000, retries=3, ratio=1.5, expired=True, note=None)

    bounded = bound_reason(stored, 2000)

    assert len(bounded) <= 2000
    params = json.loads(bounded.split("] ", 1)[1])
    assert params["retries"] == 3
    assert isinstance(params["retries"], int)
    assert params["ratio"] == 1.5
    assert isinstance(params["ratio"], float)
    assert params["expired"] is True
    assert params["note"] is None
    # The overlong one is still narrowed.
    assert len(params["detail"]) < 3000


def test_unregistered_capability_code_degrades_to_passthrough_text():
    """An unregistered code falls back to unstructured text and the read side passes it through unchanged -- the
    failure reason is not lost and the task does not get stuck in running.
    """
    exc = VideoCapabilityError("video_totally_new_code", model="x")
    stored = encode_task_failure_message(exc)
    assert stored == "video_totally_new_code"
    assert render_failure(stored, _translator("zh"), make_display_names("zh")) == stored


def test_non_capability_exception_still_passes_through():
    stored = encode_task_failure_message(RuntimeError("provider socket closed"))
    assert stored == "provider socket closed"
    assert render_failure(stored, _translator("en"), make_display_names("en")) == stored


def test_provider_rejection_stores_status_and_reason_as_separate_params():
    """Deterministic upstream 4xx: the status code goes into the translated text, and the rejection-reason summary
    stays unchanged in the envelope as a separate param.
    """
    request = httpx.Request("POST", "https://x/v2?api_key=SECRETKEY")
    exc = ProviderRejectedError(
        "400 response for https://x/v2",
        request=request,
        response=httpx.Response(400, request=request),
        provider_reason="InvalidParameter: prompt violates the content policy",
    )

    stored = encode_task_failure_message(exc)

    assert json.loads(stored.split("] ", 1)[1]) == {
        "provider_reason": "InvalidParameter: prompt violates the content policy",
        "status": 400,
    }
    assert "SECRETKEY" not in stored
    for locale in ("zh", "en", "vi"):
        rendered = render_failure(stored, _translator(locale), make_display_names(locale))
        assert rendered == MESSAGES[locale]["task_fail_provider_rejected"].format(status=400)
        # The summary is upstream's original text and does not go into the translation -- the read side shows it as a
        # separate field.
        assert "InvalidParameter" not in rendered


def test_provider_rejection_without_a_reason_still_stores_the_status():
    """Without a summary (auth errors are not passed through, empty response body) the structured envelope is still
    used and the read side still gets localized text.
    """
    request = httpx.Request("POST", "https://x/v2?api_key=SECRETKEY")
    exc = ProviderRejectedError(
        "401 response for https://x/v2",
        request=request,
        response=httpx.Response(401, request=request),
    )

    stored = encode_task_failure_message(exc)

    assert json.loads(stored.split("] ", 1)[1]) == {"status": 401}
    assert "SECRETKEY" not in stored
    for locale in ("zh", "en", "vi"):
        assert render_failure(stored, _translator(locale), make_display_names(locale)) == MESSAGES[locale][
            "task_fail_provider_rejected"
        ].format(status=401)


@pytest.mark.parametrize(
    "legacy",
    [
        None,
        "",
        "<AioRpcError of RPC that terminated with:\n\tstatus = StatusCode.OUT_OF_RANGE>",
        "不支持的资源类型: reference_videos",
        "[video_duration_not_supported] not-json",
        "[some_retired_code] {}",
    ],
)
def test_legacy_rows_render_without_error(legacy):
    """Existing rows (empty / plain text / unparseable pseudo-structured) are read without crashing and always
    returned unchanged.
    """
    assert render_failure(legacy, _translator("en"), make_display_names("en")) == legacy


def _encode_cascade(dependency_task_id: str, reason: str) -> str:
    return encode_failure("cascade_blocked_dependency", dependency_task_id=dependency_task_id, reason=reason)


def test_cascade_reason_renders_upstream_reason_per_locale():
    """A task failed by an upstream cascade must not degrade to a bare [code]: both the cascade wrapper and its inner
    reason render in the reader's language.
    """
    upstream = encode_task_failure_message(
        VideoCapabilityError("video_duration_not_supported", duration=7, supported="5, 10")
    )
    stored = _encode_cascade("5a38f38e", upstream)

    rendered = {
        locale: render_failure(stored, _translator(locale), make_display_names(locale)) for locale in ("zh", "en", "vi")
    }
    assert len({*rendered.values()}) == 3, rendered
    for locale, text in rendered.items():
        assert "video_duration_not_supported" not in text
        assert "5a38f38e" in text
        inner = MESSAGES[locale]["video_duration_not_supported"].format(duration=7, supported="5, 10")
        assert inner in text


def test_deep_cascade_chain_keeps_root_cause_renderable():
    """Every layer of a long dependency chain must render as localized text, not embed a chopped inner envelope.

    Layer-by-layer wrapping grows almost exponentially: each layer re-encodes the whole previous envelope into
    JSON, escaping doubles the length, and around seven layers break the storage budget; trimming can only cut
    characters from the tail, cutting the inner layer mid-JSON -- the outer layer still parses, but the read side
    embeds the broken inner layer as plain text in the localized text. With middle layers collapsed before encoding,
    the string length is independent of chain depth.
    """
    upstream = encode_task_failure_message(
        VideoCapabilityError("video_duration_not_supported", duration=7, supported="5, 10")
    )
    inner = MESSAGES["zh"]["video_duration_not_supported"].format(duration=7, supported="5, 10")

    stored = upstream
    lengths = set()
    for depth in range(1, 21):
        stored = _encode_bounded_cascade_failure(dependency_task_id=f"{depth:032d}", reason=stored)
        lengths.add(len(stored))
        rendered = render_failure(stored, _translator("zh"), make_display_names("zh"))
        assert rendered is not None
        # Both the direct dependency and the root cause are present, and no machine-code fragment leaks out.
        assert f"{depth:032d}" in rendered
        assert inner in rendered
        assert "[cascade_blocked_dependency]" not in rendered
        assert "video_duration_not_supported" not in rendered

    assert len(lengths) == 1, f"折叠后串长应与链深无关，实际出现多种长度: {sorted(lengths)}"


def test_collapse_cascade_reason_leaves_non_cascade_reason_untouched():
    """Non-cascade reasons (including raw provider text) must not be touched by collapsing."""
    upstream = encode_task_failure_message(VideoCapabilityError("video_duration_invalid", duration="x"))
    assert collapse_cascade_reason(upstream) == upstream
    assert collapse_cascade_reason("provider rejected") == "provider rejected"


def test_cascade_reason_with_unstructured_upstream_still_renders():
    """When the upstream reason is raw provider exception text, the wrapper layer is still localized and the inner
    layer passes through unchanged.
    """
    stored = _encode_cascade("5a38f38e", "provider rejected")
    rendered = render_failure(stored, _translator("zh"), make_display_names("zh"))
    assert rendered != stored
    assert "provider rejected" in (rendered or "")


def test_render_degrades_when_json_hits_recursion_limit(monkeypatch):
    """When params are short but deep, ``json.loads`` itself hits the recursion limit.

    Rendering happens inside the HTTP request, so an escaping exception means a 500; it is therefore handled like
    malformed JSON: passed through unchanged, the reason is not lost.
    """
    stored = '[video_reference_images_unreadable] {"names": [[[1]]]}'

    def _boom(*_args, **_kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(task_failure.json, "loads", _boom)

    assert render_failure(stored, _translator("en"), make_display_names("en")) == stored


def test_bound_reason_shrinks_oversized_non_string_params():
    """When non-string params blow the budget, a parseable envelope must still remain.

    ``video_duration_invalid`` echoes the raw config value the caller rejected; an imported or hand-edited
    project.json can make it a large array. Native JSON types do not go through ``default=str``, so with no string
    param to narrow, the old path fell back to a raw slice, cutting the envelope mid-JSON; the read side then failed
    to parse it and spat out the whole machine-code string unchanged.
    """
    stored = encode_task_failure_message(VideoCapabilityError("video_duration_invalid", duration=list(range(2000))))
    assert len(stored) > 2000

    bounded = bound_reason(stored, 2000)

    assert len(bounded) <= 2000
    # Still a valid envelope: the read side can parse it and renders localized text instead of a bare machine code.
    rendered = render_failure(bounded, _translator("en"), make_display_names("en"))
    assert rendered is not None
    assert rendered != bounded
    assert "video_duration_invalid" not in rendered


def test_bound_reason_shrinks_escape_heavy_params():
    """Params that double in size after escaping must also be narrowed into a valid envelope, not judged "cannot be
    cut" and sent back to a raw slice.

    The excess length is counted in encoded characters, while ``"`` / ``\\`` take two columns after JSON escaping:
    comparing it directly as the raw character count to cut would misjudge a param whose raw length is smaller than
    the excess, but that actually fits once narrowed, as impossible to narrow.
    """
    names = "\\" * 900
    stored = encode_failure("image_reference_images_unreadable", names=names)
    # Escaping makes the encoded length about twice the raw length -- exactly the precondition for the misjudgement.
    assert len(stored) > 2 * len(names)

    bounded = bound_reason(stored, 900)

    assert len(bounded) <= 900
    rendered = render_failure(bounded, _translator("en"), make_display_names("en"))
    assert rendered is not None
    assert "image_reference_images_unreadable" not in rendered
    # When the budget can hold a good part of the param, it must not be emptied -- the diagnostic content is the whole
    # value of this reason.
    assert len(json.loads(bounded.split(" ", 1)[1])["names"]) > 100


def _oversized_envelope() -> str:
    """An envelope beyond the 2000-character budget that is still a valid ``[code] {params}`` as a whole.

    The overlong part must sit inside the JSON: a tail appended after ``}`` would make ``_STRUCTURED_RE`` not
    match, and trimming would return before reaching ``json``, missing the degradation path this section tests.
    """
    stored = encode_failure("video_duration_invalid", duration="x" * 3000)
    assert len(stored) > 2000
    return stored


def test_as_shrinkable_degrades_when_param_json_hits_recursion_limit(monkeypatch):
    """嵌套过深的参数量不出长度时降级为省略号，而不是把异常抛进落库路径。

    只断言 ``as_shrinkable`` 本身：经它归一后 ``params`` 全是扁平字符串，``encode_failure``
    的 ``dumps`` 已无从撞上限，再去断言 ``bound_reason`` 只能靠全局打桩造出不可达的场景。
    """

    def _boom(*_args, **_kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(error_params.json, "dumps", _boom)

    assert error_params.as_shrinkable([[[1]]]) == "…"


def test_bound_reason_degrades_when_params_json_load_hits_recursion_limit(monkeypatch):
    """When params are so deep that ``json.loads`` itself hits the recursion limit, fall back to character trimming
    instead of throwing into the storage path.
    """
    stored = _oversized_envelope()

    def _boom(*_args, **_kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(task_failure.json, "loads", _boom)

    assert bound_reason(stored, 2000) == stored[:2000]
