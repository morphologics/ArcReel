"""Derive ComfyUI endpoint capabilities and parameter constraints from node bindings.

ComfyUI endpoint definitions have no ``capabilities`` section (``docs/adr/0082``): a workflow is exactly one model, and the
binding table is already the complete model-level fact; storing a separate capability declaration would only clash with it.
This module translates the binding table into two kinds of conclusions read by both the execution layer and the UI:

* **Capability bits**: first frame / end frame / reference image limit / pure text-to-video map directly to the three image
  bindings; the audio track depends on whether the ``audio`` input on the artifact's chain is connected. All are pure
  functions that ignore the model name: renaming a model row doesn't change what the workflow can do. This module only
  answers "what does the binding table say"; packing conclusions into :class:`VideoCapabilities` /
  :class:`ImageCapability` is the job of ``lib/custom_provider/endpoints.py``: the subpackage is bound by an import
  contract of "not depending on the declarative runtime" (``pyproject.toml``), and those two backend-layer types reach it indirectly.
* **Parameter constraints**: whether ArcReel can drive the width/height and frame count dimensions depends on whether the
  matching semantic keys are bound. Selectors for dimensions that can't be driven are disabled in the UI with an
  explanation, rather than accepting the user's choice and silently dropping it.

Derivation only reads the definition; no DB reads, no requests, and no writing back to the definition.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from arcreel_market_core.comfyui.bindings import (
    align_frames,
    bound_fps,
    int_literal_of,
    positive_number,
    step_of,
    targets_of,
)
from arcreel_market_core.comfyui.graph import class_type_of, link_of
from arcreel_market_core.comfyui.workflow import is_link, node_inputs
from lib.capabilities.kernel import AudioProtocol, DurationMode, Endpoint, EndpointDurations, FixedDuration

from .inference_rules import AudioTrackSource, load_inference_rules

#: The three semantic keys that decide "is there image input". All three empty means this workflow takes no image assets.
_IMAGE_BINDING_KEYS = ("start_image", "end_image", "reference_images")

#: The two conclusions for the audio track; values are identical to the member values of :class:`arcreel_market_core.video_backend_contract.VideoAudioMode`.
#: Never ``controllable``: the ComfyUI side has no audio track switch that can be sent.
AudioTrack = Literal["always_on", "always_off"]


@dataclass(frozen=True)
class BindingCapabilities:
    """绑定表对「这份 workflow 能做什么」的全部回答，按 ``VideoCapabilities`` 的字段命名。

    ``last_frame`` 是「支持」而非「要求」：绑了尾帧的 workflow 在用户没给尾帧时照常出片，那一格
    由构造层按参考图同一套改图规则摘掉。

    参考音频只声明绑定数量，不从数量推测总时长；成片音轨仍从产物链独立推导。
    """

    text_to_video: bool
    first_frame: bool
    last_frame: bool
    max_reference_images: int
    audio_track: AudioTrack
    max_reference_audio_count: int


def derive_video_capabilities(definition: Mapping[str, Any]) -> BindingCapabilities:
    """Translate a video endpoint definition's binding table into capability bits. Pure function: ignores the model name, no DB reads."""
    bindings: Mapping[str, Any] = definition["bindings"]
    workflow: Mapping[str, Any] = definition["workflow"]
    has_image_input = any(targets_of(bindings.get(key)) for key in _IMAGE_BINDING_KEYS)
    return BindingCapabilities(
        text_to_video=not has_image_input,
        first_frame=bool(targets_of(bindings.get("start_image"))),
        last_frame=bool(targets_of(bindings.get("end_image"))),
        max_reference_images=len(targets_of(bindings.get("reference_images"))),
        audio_track=derive_audio_track(workflow, bindings),
        max_reference_audio_count=len(targets_of(bindings.get("reference_audio"))),
    )


def derive_audio_track(workflow: Mapping[str, Any], bindings: Mapping[str, Any]) -> AudioTrack:
    """Form of the final video's audio track: ``always_on`` if the ``audio`` input on the artifact's chain is connected, otherwise ``always_off``.

    Never ``controllable``: on the ComfyUI side the audio switch is not a request parameter but whether the workflow author
    connected that wire; ArcReel has no switch to send, and reporting it as controllable would only make the user's on / off intent silently fail.

    The artifact node has its own ``audio`` input (``VHS_VideoCombine``), or the audio input is on the video node one hop
    upstream (``SaveVideo`` ← ``CreateVideo``); both forms are written in ``audio_track_sources`` of
    ``inference_rules.video.json``. Artifact node forms outside the registry always fall back to ``always_off``: reporting
    "silent" when unrecognized lets the user see an empty audio switch to check, while reporting "always with audio" would vouch for a graph we can't read.
    """
    targets = targets_of(bindings.get("output"))
    if not targets:
        return "always_off"
    node = workflow.get(str(targets[0]["node"]))
    if not isinstance(node, Mapping):
        return "always_off"
    for source in load_inference_rules("video").audio_track_sources:
        if class_type_of(node) != source.class_type:
            continue
        carrier = _audio_carrier(workflow, node, source)
        if carrier is None:
            return "always_off"
        return "always_on" if is_link(node_inputs(carrier).get(source.audio_input)) else "always_off"
    return "always_off"


def _audio_carrier(
    workflow: Mapping[str, Any], node: Mapping[str, Any], source: AudioTrackSource
) -> Mapping[str, Any] | None:
    """The node with the ``audio`` input: the artifact node itself, or the video node one hop upstream via the ``through`` input.

    The upstream hop only accepts types in ``through_class_types``: if ``SaveVideo.video`` is connected to something else, the
    graph's output form is not the one the registry describes and the audio track can't be determined.
    """
    if source.through_input is None:
        return node
    link = link_of(node_inputs(node).get(source.through_input))
    if link is None:
        return None
    upstream = workflow.get(link[0])
    if not isinstance(upstream, Mapping) or class_type_of(upstream) not in source.through_class_types:
        return None
    return upstream


def takes_reference_images(definition: Mapping[str, Any]) -> bool:
    """Whether this workflow has reference image slots: the image endpoint's capability is decided by this one bit.

    None means text-to-image only, some means image-to-image only; the two are mutually exclusive rather than a union
    (``docs/adr/0082``): with slots but no image given, the construction layer would either delete the image-reading nodes or
    submit an empty image, neither of which is "also supports text-to-image". Strict split by bucket with no fallback
    (``docs/adr/0015``), so the endpoint only reports the one path it can actually run.
    """
    return bool(targets_of(definition["bindings"].get("reference_images")))


def size_is_fixed(bindings: Mapping[str, Any]) -> bool:
    """ArcReel can't drive the size dimension: width and height are not both bound.

    Requires both sides rather than either: with only one side bound, the derived width/height can only be written to the bound
    side while the other stays the workflow's fixed value, and the resulting ratio is neither the workflow's native one nor the
    user's choice; worse than binding neither, because the user would think their chosen ratio took effect. Missing one side
    means the whole dimension is judged fixed, and the resolution selector is disabled with an explanation.
    """
    return not (targets_of(bindings.get("width")) and targets_of(bindings.get("height")))


def native_short_edge(definition: Mapping[str, Any]) -> int | None:
    """The smaller of the workflow's literal width and height, i.e. the graph's native short edge. ``None`` when uncertain.

    The UI uses it to write the empty-value placeholder of the resolution selector, text like "workflow native (480p)", so the
    user sees "what you get without choosing a tier" instead of an unexplained "default". That statement is about the graph's
    own tier, so every input on each of the width and height sides must give the same literal value: when one side has two
    inputs with differing literals (two consumers at 1024×576 and 512×512), the graph has no "native" tier to speak of, and
    reporting the smaller would accept one of them on the user's behalf; when one input's literal can't be read (connected to a
    link) it is likewise not reported: the fill layer would still write it, and write-back consistency can't be assured.

    When size is judged fixed there is no value either: ``_write_size`` returns directly in that branch and never reaches the
    literal short edge, so a stated tier would correspond to no actual behavior. That branch's placeholder text is given by the ``size_fixed`` bit instead.

    When no tier is chosen the construction layer still takes the smaller of all literals via
    ``request_builder._literal_short_edge``: it must write a size, and the smaller of the graph's numbers fits the graph better
    than a global fallback constant; the UI side is about "can it be called native", so its criterion is stricter.
    """
    workflow: Mapping[str, Any] = definition["workflow"]
    bindings: Mapping[str, Any] = definition["bindings"]
    if size_is_fixed(bindings):
        return None
    edges: list[int] = []
    for key in ("width", "height"):
        targets = targets_of(bindings.get(key))
        literals = [
            value for target in targets if (value := int_literal_of(workflow, target)) is not None and value > 0
        ]
        if len(literals) != len(targets) or len(set(literals)) != 1:
            return None
        edges.append(literals[0])
    return min(edges)


def duration_is_fixed(bindings: Mapping[str, Any]) -> bool:
    """ArcReel can't drive the duration dimension: ``frames`` is not bound, so the frame count can only be the workflow's literal."""
    return not targets_of(bindings.get("frames"))


def frame_rate_is_missing(definition: Mapping[str, Any]) -> bool:
    """``frames`` is bound but no frame rate source can be read: there is no ``fps`` read-only binding, and some frame count input has no manually entered frame rate.

    Mutually exclusive with :func:`duration_is_fixed` (that branch doesn't even bind ``frames``), and with "frame rate readable,
    but no whole-second duration that can be written back as is comes out of the conversion". All three branches make
    :func:`default_supported_durations` produce an empty set, but what is told to the user differs: only this branch lacks the
    frame rate source itself, and the UI points to what to add based on it, rather than saying the workflow's duration is inherently fixed.
    """
    bindings: Mapping[str, Any] = definition["bindings"]
    workflow: Mapping[str, Any] = definition["workflow"]
    targets = targets_of(bindings.get("frames"))
    if not targets or bound_fps(workflow, bindings) is not None:
        return False
    return any(positive_number(target.get("fps")) is None for target in targets)


def native_duration(definition: Mapping[str, Any]) -> int | None:
    """This workflow's own duration tier (seconds), rounded.

    ``round((literal frames − 1) / fps)``: ComfyUI video models count frames as "first frame + some intervals", the inverse of
    the construction layer's ``frames = round(duration × frame rate) + 1``; the two must share a source, otherwise the default
    tier would be changed to another frame count as soon as it is submitted.

    Missing either source gives ``None``: the literal frame count can only be read from the graph by following the ``frames``
    binding (when unbound ArcReel has no pointer to the input holding the frame count), and the frame rate takes the literal read
    via the ``fps`` read-only binding, or without that binding the constant entered manually on the ``frames`` entry. If it
    can't be derived, don't derive it: giving a default duration from a guessed frame rate, which the user picks only to get a
    clip of a different length, is worse than having this dimension say clearly "not driven by ArcReel".

    A tier that would change the graph once chosen is also ``None``: 81 frames @ 24fps folds to 3 seconds, but submitting 3
    seconds would make the construction layer write 73 frames; with several frame count inputs bound and differing literals, the
    reported tier would change the other inputs too. A tier called "native" that alters the original graph when chosen is worse
    than no tier, so every bound input must be able to write back its current value as is, including each one's frame rate
    source and step; the criterion is shared with the fill layer via :func:`~.bindings.align_frames`. When one input's literal
    frame count can't be read (connected to a link, or the value itself is invalid) it is likewise not reported: the fill layer
    would still write it, and what that slot would be written back as can't be determined.
    """
    bindings: Mapping[str, Any] = definition["bindings"]
    workflow: Mapping[str, Any] = definition["workflow"]
    frames_targets = targets_of(bindings.get("frames"))
    literals = [
        (target, value)
        for target in frames_targets
        if (value := int_literal_of(workflow, target)) is not None and value > 1
    ]
    if not literals or len(literals) != len(frames_targets):
        return None
    bound = bound_fps(workflow, bindings)

    def fps_of(target: Mapping[str, Any]) -> float | None:
        return bound if bound is not None else positive_number(target.get("fps"))

    first_fps = fps_of(literals[0][0])
    if first_fps is None:
        return None
    seconds = round((literals[0][1] - 1) / first_fps)
    if seconds <= 0:
        return None
    for target, value in literals:
        fps = fps_of(target)
        if fps is None or align_frames(round(seconds * fps) + 1, step_of(target)) != value:
            return None
    return seconds


def default_supported_durations(definition: Mapping[str, Any]) -> list[int]:
    """Default ``supported_durations`` set of a ComfyUI video model row: contains only this workflow's native duration.

    Does not use the model-name heuristic of ``duration_presets.infer_supported_durations``: the model row's name is typed
    casually by the user and has nothing to do with how long the workflow can actually produce (a name like ``my-wan-workflow``
    would hit ``[4, 8]`` in the preset table).

    When the native duration can't be derived it is an empty set: unbound ``frames`` always lands in this branch (no literal
    frame count), and bound but without a frame rate source lands here too. On this channel an empty set is a valid state, not a
    defect (see the ``kind: comfyui`` branch in ``lib/config/resolver.py``): the duration dimension is not driven by ArcReel, the
    UI disables duration controls, no duration is sent on submit, and the workflow produces its own tier.
    """
    native = native_duration(definition)
    return [] if native is None or native <= 0 else [native]


def comfyui_description(definition: Mapping[str, Any], media: str) -> Endpoint:
    bindings = definition["bindings"]
    if media == "image":
        count = len(targets_of(bindings.get("reference_images")))
        slots = {"image_to_image", "reference_images"} if count else {"text_to_image"}
        return Endpoint("image", frozenset(slots), limits={"max_reference_images": count}, binding_owned=True)
    if media != "video":
        raise ValueError(media)
    caps = derive_video_capabilities(definition)
    slots = {key for key in ("text_to_video", "first_frame", "last_frame") if getattr(caps, key)}
    if caps.max_reference_images:
        slots.add("reference_images")
    if caps.max_reference_audio_count:
        slots.add("reference_audio")
    seconds = default_supported_durations(definition)
    mode: DurationMode
    if seconds:
        mode = EndpointDurations(tuple(seconds))
    elif duration_is_fixed(bindings):
        mode = FixedDuration("no_frames")
    elif frame_rate_is_missing(definition):
        mode = FixedDuration("missing_fps")
    else:
        mode = FixedDuration("no_whole_seconds")
    return Endpoint(
        "video",
        frozenset(slots),
        limits={
            "max_reference_images": caps.max_reference_images,
            "max_reference_audio_count": caps.max_reference_audio_count,
        },
        defaults={"reference_audio_mode": "direct" if caps.max_reference_audio_count else "none"},
        audio=AudioProtocol.SILENT if caps.audio_track == "always_off" else AudioProtocol.NO_SWITCH,
        duration=mode,
        binding_owned=True,
    )
