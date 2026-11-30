"""Request-time capability validation (``gate_video_request``) and frame slot assembly (``plan_frame_slots``) for video generation.

Pure functions extracted from ``MediaGenerator.generate_video_async``; they don't touch accounting, versioning or the
provider call, and can be imported independently to unit-test each capability combination branch directly.

The slot order is a contract with ``lib.references.reference_compression``: the compressor returns the list of
compressed paths by index unchanged, and the caller uses the three indices on ``FrameSlotPlan`` to map them back to the
``start_image`` / ``end_image`` / ``reference_images`` fields of ``VideoGenerationRequest``. Array reference images
always come after the first/last frames, so a single start index is enough to slice out all array items.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from arcreel_market_core.video_backend_contract import VideoCapabilities, VideoCapabilityError
from lib.backends.input_limits import InputLimit, excess_image_names
from lib.backends.video_capabilities import (
    projected_video_capabilities,
    reference_audio_count_limit,
    reference_image_limit,
)
from lib.capabilities.kernel import CapabilitySnapshot, IncompatibleInputsError, RequestConditions

if TYPE_CHECKING:
    from PIL import Image

    from lib.references.reference_compression import ReferenceSpec

__all__ = [
    "FIRST_FRAME_ADAPTIVE_RATIO",
    "FrameSlotPlan",
    "VideoCapabilityProbe",
    "gate_video_request",
    "plan_frame_slots",
    "resolve_first_frame_aspect_ratio",
    "resolve_video_capabilities",
    "snapshot_request_capabilities",
    "video_request_conditions",
]

# Provider-side literal meaning "follow the first frame image's own ratio" rather than a fixed ratio specified by the user. Only meaningful for
# backends declaring ``first_frame_ratio_adaptive_only``; the generic ratio parser doesn't recognize it.
FIRST_FRAME_ADAPTIVE_RATIO = "adaptive"


class VideoCapabilityProbe(Protocol):
    """The minimal backend interface capability queries actually need: read-only capability declaration, not touching generate / resume.

    Narrower than ``VideoBackend`` on purpose -- narrowed to the one member actually used, so neither callers nor test
    doubles need to implement the whole generation protocol for one capability query. The tier-aware
    ``video_capabilities_for_tier`` isn't included; it is an optional member probed by ``resolve_video_capabilities``.
    """

    @property
    def video_capabilities(self) -> VideoCapabilities: ...


def resolve_video_capabilities(
    backend: VideoCapabilityProbe,
    *,
    service_tier: str = "default",
    resolution: str | None = None,
    bucket: str | None = None,
    inputs: frozenset[str] | None = None,
) -> VideoCapabilities:
    """Resolve the backend's video capabilities under this request's tier.

    Prefer ``video_capabilities_for_tier`` (if the backend implements it): for some backends (e.g. Kling) ``last_frame``
    only takes effect under a specific ``service_tier``, and the ``video_capabilities`` property without request context can
    only declare conservatively, which would make requests on valid tiers be misjudged as unsupported.
    """
    tier_aware = getattr(backend, "video_capabilities_for_tier", None)
    if tier_aware is not None:
        if bucket is not None or inputs is not None:
            try:
                return tier_aware(
                    service_tier,
                    resolution=resolution,
                    bucket=bucket or "i2v",
                    inputs=inputs or frozenset(),
                )
            except TypeError:
                pass
        return tier_aware(service_tier, resolution=resolution)
    return backend.video_capabilities


def video_request_conditions(
    *,
    resolution: str | None = None,
    service_tier: str = "default",
    has_first_frame: bool = False,
    has_last_frame: bool = False,
    has_reference_images: bool = False,
    has_reference_audio: bool = False,
) -> RequestConditions:
    inputs = frozenset(
        name
        for name, present in (
            ("first_frame", has_first_frame),
            ("last_frame", has_last_frame),
            ("reference_images", has_reference_images),
            ("reference_audio", has_reference_audio),
        )
        if present
    )
    return RequestConditions("r2v" if has_reference_images else "i2v", resolution, service_tier, inputs)


def snapshot_request_capabilities(
    snapshot: CapabilitySnapshot,
    conditions: RequestConditions,
    *,
    model: str,
) -> VideoCapabilities:
    try:
        return projected_video_capabilities(snapshot.for_request(conditions))
    except IncompatibleInputsError as exc:
        raise VideoCapabilityError("video_reference_images_with_frames_unsupported", model=model) from exc


def resolve_first_frame_aspect_ratio(
    *,
    caps: VideoCapabilities | None,
    aspect_ratio: str,
    has_first_frame: bool,
) -> str:
    """Apply the ratio override for first-frame tasks per ``caps.first_frame_ratio_adaptive_only``.

    Backends declaring this constraint only accept :data:`FIRST_FRAME_ADAPTIVE_RATIO` on requests with a first frame
    (image-to-video) -- the ``aspect_ratio`` originally held by the caller (the user's ratio intent, still fully applied to
    storyboard image generation) is unaffected; this function only decides the value actually sent with this video request.
    When ``caps`` is None or doesn't declare the constraint, or the request actually sent has no first frame (pure text /
    reference images only), ``aspect_ratio`` is returned as is.

    ``has_first_frame`` is passed by the caller according to "whether the request actually sent carries a first frame",
    not whether the input is non-empty -- :func:`plan_frame_slots` only puts ``str`` / ``Path`` file sources into slots,
    so the decision must match the ``VideoGenerationRequest.start_image`` actually sent, or the constraint would drift from
    the real request.
    """
    if caps is not None and caps.first_frame_ratio_adaptive_only and has_first_frame:
        return FIRST_FRAME_ADAPTIVE_RATIO
    return aspect_ratio


@dataclass(frozen=True)
class FrameSlotPlan:
    """Compressor input specs and the position of each request field within them.

    ``start_index`` / ``end_index`` being None means that slot isn't sent this time; ``reference_start_index`` being None
    means there are no compressible array reference items, and the caller falls back to the original ``reference_images``
    (keeping the None / [] semantics).
    """

    specs: "list[ReferenceSpec]"
    start_index: int | None = None
    end_index: int | None = None
    reference_start_index: int | None = None


def gate_video_request(
    *,
    caps: VideoCapabilities | None,
    provider: str,
    model: str,
    prompt: str | None = None,
    has_image: bool = False,
    has_first_frame: bool = False,
    end_image: Path | None = None,
    reference_images: "list[Path] | None" = None,
    reference_audio_files: "list[Path] | None" = None,
    reference_audio_total_seconds: float | None = None,
) -> None:
    """Unified request-time capability pre-check: raises ``VideoCapabilityError`` on violation, returns silently on pass.

    Pure text-to-video capability and the four optional input paths (first frame / last frame / reference images /
    reference audio) are decided in one place here, rather than each backend's payload assembly writing its own -- the
    consequence of scattering is that the same violation hard-fails under some providers and silently truncates under
    others, and users get results billed as usual but not matching their intent without knowing it. So this function only
    rejects, never degrades: unsupported capabilities always raise, rendered by the upper layer into a user-readable error
    (copy in ``lib/i18n/*/errors.py``).

    ``has_image`` is filled in by the caller according to the image slots actually sent; when False, pure text-to-video
    capability is checked. ``has_first_frame`` likewise reflects whether the request actually sent carries a first frame
    (``plan_frame_slots``'s ``start_index``).

    ``caps`` being None means the caller didn't query backend capabilities -- when none of the four paths are used, the
    capability declaration affects nothing, and the caller can skip the query. Passing None with input on any path is
    always rejected as unsupported rather than allowed: a placeholder fake "supported" capability would let requests
    without verified capabilities go out, exactly the degradation this function exists to block.

    ``reference_audio_total_seconds`` is the total duration (seconds) of multiple reference audio clips probed in advance by
    the caller; this function does no I/O and doesn't probe itself -- probing requires reading audio metadata, which can only
    be done in the pre-assembly check where the files are accessible (see
    :func:`lib.generation.media_generator.MediaGenerator.generate_video_async`). None means the total duration is unknown
    (probe failed/environment unsupported); the total duration check is then skipped rather than rejected as over-limit --
    consistent with this repo's existing rule of degrading to allow when media probing is unavailable.

    ``prompt`` differs from the four optional paths: it exists on every request, so when ``caps`` doesn't declare
    ``max_prompt_chars`` (including ``caps`` being None) this item is skipped -- an undeclared constraint is not a limit of 0.

    Separating it from :func:`plan_frame_slots` is deliberate: validation raises, assembly is a pure function, and they are
    called at different times -- validation must precede the ledger bracket (a hard failure must not be billed or leave a
    failed ApiCall row), while assembly can happen after as needed.
    """
    prompt_limit = None if caps is None else caps.max_prompt_chars
    if prompt_limit is not None and prompt is not None and len(prompt) > prompt_limit:
        # Providers generally truncate overlong prompts silently rather than erroring (e.g. the wan2.7 docs say "the excess is truncated automatically",
        # with no matching entry in the error code table), billing as usual but producing a video that doesn't match intent -- reject before paying, don't let it through.
        raise VideoCapabilityError(
            "video_prompt_too_long",
            provider=provider,
            model=model,
            limit=prompt_limit,
            count=len(prompt),
        )

    if caps is not None and not has_image and not caps.text_to_video:
        raise VideoCapabilityError("video_capability_missing_t2v", provider=provider, model=model)

    if has_first_frame and (caps is None or not caps.first_frame):
        raise VideoCapabilityError("video_first_frame_unsupported", provider=provider, model=model)

    if end_image is not None and (caps is None or not caps.last_frame):
        raise VideoCapabilityError("video_last_frame_unsupported", provider=provider, model=model)

    if reference_images:
        image_limit = InputLimit.unsupported() if caps is None else reference_image_limit(caps)
        if not image_limit.accepts_input:
            raise VideoCapabilityError("video_reference_images_unsupported", provider=provider, model=model)
        bound = image_limit.clamp_bound()
        if bound is not None and len(reference_images) > bound:
            raise VideoCapabilityError(
                "video_reference_images_exceeded",
                names=excess_image_names(bound, len(reference_images), reference_images),
                provider=provider,
                model=model,
                limit=bound,
                count=len(reference_images),
            )

    if reference_audio_files:
        audio_limit = InputLimit.unsupported() if caps is None else reference_audio_count_limit(caps)
        if not audio_limit.accepts_input:
            raise VideoCapabilityError("video_reference_audio_unsupported", provider=provider, model=model)
        audio_bound = audio_limit.clamp_bound()
        if audio_bound is not None and len(reference_audio_files) > audio_bound:
            raise VideoCapabilityError(
                "video_reference_audio_exceeded",
                provider=provider,
                model=model,
                limit=audio_bound,
                count=len(reference_audio_files),
            )

        total_limit = None if caps is None else caps.max_reference_audio_total_seconds
        if (
            total_limit is not None
            and reference_audio_total_seconds is not None
            and reference_audio_total_seconds > total_limit
        ):
            raise VideoCapabilityError(
                "video_reference_audio_duration_exceeded",
                provider=provider,
                model=model,
                limit=total_limit,
                total=reference_audio_total_seconds,
            )


def plan_frame_slots(
    *,
    start_image: "str | Path | Image.Image | None" = None,
    end_image: Path | None = None,
    reference_images: "list[Path] | None" = None,
) -> FrameSlotPlan:
    """Assemble frame/reference image slots from the inputs -- a pure function that doesn't judge capabilities and doesn't raise.

    Capability decisions belong to :func:`gate_video_request`; this function only lays the three request fields into the
    compressor's specs sequence and records their positions.

    ``start_image`` only enters the compressor when it is a ``str`` / ``Path`` file source; ``PIL.Image`` and None don't
    enter specs (the corresponding request field stays None).
    """
    from lib.references.reference_compression import ReferenceSpec, RefRole

    specs: list[ReferenceSpec] = []
    start_index: int | None = None
    end_index: int | None = None
    reference_start_index: int | None = None

    if isinstance(start_image, (str, Path)):
        start_index = len(specs)
        specs.append(ReferenceSpec(source=Path(start_image), role=RefRole.FRAME))
    if end_image is not None:
        end_index = len(specs)
        specs.append(ReferenceSpec(source=Path(end_image), role=RefRole.FRAME))
    if reference_images:
        reference_start_index = len(specs)
        specs.extend(ReferenceSpec(source=Path(r), role=RefRole.ARRAY) for r in reference_images)

    return FrameSlotPlan(
        specs=specs,
        start_index=start_index,
        end_index=end_index,
        reference_start_index=reference_start_index,
    )
