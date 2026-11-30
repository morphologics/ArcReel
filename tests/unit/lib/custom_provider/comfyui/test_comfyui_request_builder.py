"""Building the workflow to send: value filling, size and frame-count conversion, seed, `Avoid` split, and
changing the graph by image count.
"""

from __future__ import annotations

from random import Random
from typing import Any

import pytest

from lib.custom_provider.comfyui.failures import IMAGE_DROP_UNSUPPORTED, ComfyuiError
from lib.custom_provider.comfyui.request_builder import (
    SEED_UPPER_BOUND,
    MediaInputs,
    build_workflow,
    workflow_sha256,
)
from lib.generation.task_failure import FAILURE_CODE_KEYS, encode_failure, render_failure
from tests.factories import comfyui_endpoint_definition, make_display_names, make_translator


def _build(definition: dict[str, Any], **kwargs: Any):
    """Build one workflow to send; the arguments give defaults usable for every dimension."""
    kwargs.setdefault("prompt", "一只猫走过屋顶")
    kwargs.setdefault("aspect_ratio", "9:16")
    kwargs.setdefault("rng", Random(0))
    return build_workflow(definition, **kwargs)


def _inputs(built: Any, node_id: str) -> dict[str, Any]:
    return built.workflow[node_id]["inputs"]


class TestDraftIsNeverTouched:
    def test_the_definition_workflow_stays_untouched(self):
        definition = comfyui_endpoint_definition()

        built = _build(definition, resolution="720p")

        assert definition["workflow"]["5"]["inputs"]["width"] == 832
        assert definition["workflow"]["6"]["inputs"]["text"] == "一只猫"
        assert _inputs(built, "6")["text"] == "一只猫走过屋顶"

    def test_the_prompt_body_is_written_verbatim_to_every_prompt_target(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["prompt"].append(
            {"node": "7", "input": "text", "class_type": "CLIPTextEncode", "title": "负向"}
        )

        built = _build(definition, prompt="镜头缓缓推近\n第二行")

        assert _inputs(built, "6")["text"] == "镜头缓缓推近\n第二行"
        assert _inputs(built, "7")["text"] == "镜头缓缓推近\n第二行"


class TestWorkflowDigest:
    def test_the_same_inputs_produce_the_same_digest(self):
        first = _build(comfyui_endpoint_definition(), resolution="720p", seed=7)
        second = _build(comfyui_endpoint_definition(), resolution="720p", seed=7)

        assert first.workflow_sha256 == second.workflow_sha256
        assert len(first.workflow_sha256) == 64

    def test_the_digest_ignores_key_insertion_order(self):
        assert workflow_sha256({"a": {"class_type": "X"}, "b": {"class_type": "Y"}}) == workflow_sha256(
            {"b": {"class_type": "Y"}, "a": {"class_type": "X"}}
        )

    def test_a_changed_value_changes_the_digest(self):
        assert (
            _build(comfyui_endpoint_definition(), seed=1).workflow_sha256
            != _build(comfyui_endpoint_definition(), seed=2).workflow_sha256
        )


class TestSize:
    def test_the_tier_short_edge_drives_the_derived_size(self):
        built = _build(comfyui_endpoint_definition(), aspect_ratio="9:16", resolution="720p")

        assert (built.width, built.height) == (720, 1280)
        assert _inputs(built, "5")["width"] == 720
        assert _inputs(built, "5")["height"] == 1280

    def test_the_project_ratio_wins_over_the_ratio_implied_by_a_custom_resolution(self):
        built = _build(comfyui_endpoint_definition(), aspect_ratio="16:9", resolution="1280*720")

        assert built.width > built.height

    def test_an_unselected_resolution_takes_the_shorter_literal_edge(self):
        """The template's 832×480 is the tier the author tuned: the short edge is 480 and the aspect ratio
        still follows the project (720p gives 720).
        """
        literal = _build(comfyui_endpoint_definition(), aspect_ratio="9:16", resolution=None)
        tiered = _build(comfyui_endpoint_definition(), aspect_ratio="9:16", resolution="720p")

        assert (literal.width, literal.height) == (432, 768)
        assert (tiered.width, tiered.height) == (720, 1280)

    def test_the_round_to_is_the_least_common_multiple_of_both_steps(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["width"][0]["step"] = 8
        definition["bindings"]["height"][0]["step"] = 12

        built = _build(definition, aspect_ratio="1:1", resolution="720p")

        assert (built.width, built.height) == (720, 720)

    def test_each_target_is_aligned_down_to_its_own_step(self):
        """Both sides have step 64: short edge 1080 lands on a multiple of 9·64·t; taking t = 2 gives
        1152×2048.
        """
        definition = comfyui_endpoint_definition()
        definition["bindings"]["width"][0]["step"] = 64
        definition["bindings"]["height"][0]["step"] = 64

        built = _build(definition, aspect_ratio="9:16", resolution="1080p")

        assert (built.width, built.height) == (1152, 2048)

    def test_a_tiny_short_edge_still_yields_at_least_one_step(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["width"][0]["step"] = 64
        definition["bindings"]["height"][0]["step"] = 64

        built = _build(definition, aspect_ratio="9:16", resolution="8")

        assert (built.width, built.height) == (576, 1024)

    def test_an_unbound_size_keeps_the_literal_value(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["width"] = []
        del definition["bindings"]["height"]

        built = _build(definition, resolution="1080p")

        assert (built.width, built.height) == (None, None)
        assert _inputs(built, "5")["width"] == 832
        assert _inputs(built, "5")["height"] == 480

    @pytest.mark.parametrize("dropped", ["width", "height"])
    def test_binding_only_one_side_leaves_both_literals_alone(self, dropped: str):
        """When one side is writable and the other fixed, the derived aspect ratio fits neither, so the
        whole dimension is treated as fixed and not a byte is changed.
        """
        definition = comfyui_endpoint_definition()
        del definition["bindings"][dropped]

        built = _build(definition, aspect_ratio="9:16", resolution="1080p")

        assert (built.width, built.height) == (None, None)
        assert _inputs(built, "5")["width"] == 832
        assert _inputs(built, "5")["height"] == 480

    def test_a_non_integer_literal_falls_back_to_the_shared_default_short_edge(self):
        definition = comfyui_endpoint_definition()
        definition["workflow"]["5"]["inputs"]["width"] = "832"
        definition["workflow"]["5"]["inputs"]["height"] = "480"

        built = _build(definition, aspect_ratio="9:16", resolution=None)

        assert (built.width, built.height) == (720, 1280)

    def test_an_image_endpoint_reads_the_image_tier_table(self):
        definition = comfyui_endpoint_definition(media_type="image")

        built = _build(definition, aspect_ratio="1:1", resolution="1K")

        assert (built.width, built.height) == (1024, 1024)


class TestFrames:
    @staticmethod
    def _with_frames(step: int, *, fps: int | None = None, entry_fps: float | None = None) -> dict[str, Any]:
        definition = comfyui_endpoint_definition()
        entry: dict[str, Any] = {"node": "9", "input": "length", "class_type": "SaveVideo", "step": step}
        if entry_fps is not None:
            entry["fps"] = entry_fps
        definition["bindings"]["frames"] = [entry]
        definition["workflow"]["9"]["inputs"]["length"] = 1 + (fps or entry_fps or 0) * step
        if fps is None:
            del definition["bindings"]["fps"]
        else:
            definition["workflow"]["9"]["inputs"]["fps"] = fps
        return definition

    def test_four_n_plus_one_alignment(self):
        """16 fps × 5 seconds = 81 frames, already 4n+1."""
        built = _build(self._with_frames(4, fps=16), duration_seconds=5)

        assert built.frames == 81
        assert _inputs(built, "9")["length"] == 81

    def test_eight_n_plus_one_alignment(self):
        """24 fps × 4 seconds + 1 = 97, already 8n+1."""
        built = _build(self._with_frames(8, fps=24), duration_seconds=4)

        assert built.frames == 97
        assert (built.frames - 1) % 8 == 0

    def test_a_non_conforming_count_is_aligned_down(self):
        built = _build(self._with_frames(4, fps=25), duration_seconds=5)

        assert built.frames == 125
        assert (built.frames - 1) % 4 == 0

    def test_the_read_only_fps_binding_wins_over_the_hand_written_constant(self):
        built = _build(self._with_frames(4, fps=16, entry_fps=8), duration_seconds=5)

        assert built.frames == 81

    def test_the_hand_written_constant_is_used_when_no_fps_is_bound(self):
        built = _build(self._with_frames(4, entry_fps=8), duration_seconds=5)

        assert built.frames == 41

    def test_frames_stay_literal_when_no_frame_rate_is_known_at_all(self):
        built = _build(self._with_frames(4), duration_seconds=5)

        assert built.frames is None
        assert _inputs(built, "9")["length"] == 1

    def test_a_duration_below_one_step_is_floored_at_one_plus_step(self):
        built = _build(self._with_frames(8, fps=16), duration_seconds=0.1)

        assert built.frames == 9

    @pytest.mark.parametrize("length", [81, 1, ["7", 0]])
    def test_a_workflow_that_keeps_its_own_length_is_not_rewritten(self, length):
        """81 frames @ 24fps does not make a whole tier, so the endpoint reports that duration is not driven
        by ArcReel; the fill layer must give the same answer.
        """
        definition = self._with_frames(1, fps=24)
        definition["workflow"]["9"]["inputs"]["length"] = length

        built = _build(definition, duration_seconds=4)

        assert built.frames is None
        assert _inputs(built, "9")["length"] == length

    def test_a_length_that_does_map_to_a_tier_is_still_driven(self):
        definition = self._with_frames(4, fps=16)
        definition["workflow"]["9"]["inputs"]["length"] = 81

        built = _build(definition, duration_seconds=3)

        assert built.frames == 49

    def test_an_unbound_frames_key_writes_nothing(self):
        definition = comfyui_endpoint_definition()

        built = _build(definition, duration_seconds=5)

        assert built.frames is None


class TestSeed:
    def test_the_random_policy_rolls_inside_the_thirty_two_bit_range(self):
        built = _build(comfyui_endpoint_definition(), rng=Random(1234))

        assert built.seed is not None
        assert 0 <= built.seed < SEED_UPPER_BOUND
        assert _inputs(built, "3")["seed"] == built.seed
        assert _inputs(built, "3")["seed"] != 123456

    def test_every_random_target_gets_the_same_seed(self):
        """The two samplers in one workflow share one seed; otherwise the same generation is not
        reproducible.
        """
        definition = comfyui_endpoint_definition()
        definition["workflow"]["10"] = {"class_type": "KSampler", "inputs": {"seed": 1, "model": ["4", 0]}}
        definition["bindings"]["seed"].append({"node": "10", "input": "seed", "class_type": "KSampler"})

        built = _build(definition)

        assert _inputs(built, "3")["seed"] == _inputs(built, "10")["seed"] == built.seed

    def test_the_keep_policy_reports_the_literal_and_writes_nothing(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["seed"][0]["policy"] = "keep"

        built = _build(definition)

        assert built.seed == 123456
        assert _inputs(built, "3")["seed"] == 123456

    def test_a_requested_seed_wins_over_the_roll(self):
        built = _build(comfyui_endpoint_definition(), seed=42)

        assert built.seed == 42
        assert _inputs(built, "3")["seed"] == 42

    def test_a_requested_seed_does_not_override_an_explicit_keep(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["seed"][0]["policy"] = "keep"

        built = _build(definition, seed=42)

        assert built.seed == 123456
        assert _inputs(built, "3")["seed"] == 123456

    def test_an_unbound_seed_reports_none(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["seed"] = []

        built = _build(definition)

        assert built.seed is None
        assert _inputs(built, "3")["seed"] == 123456


class TestAvoidSplit:
    def test_every_avoid_line_is_lifted_out_of_the_body(self):
        built = _build(
            comfyui_endpoint_definition(),
            prompt="一只猫\n\nAvoid: BGM、文字字幕、水印、Logo\n\n镜头推近\n\nAvoid: 模糊、畸变",
        )

        assert _inputs(built, "6")["text"] == "一只猫\n\n镜头推近"
        assert built.negative_prompt == "BGM、文字字幕、水印、Logo，模糊、畸变"

    def test_the_avoid_text_is_appended_after_a_non_empty_literal(self):
        definition = comfyui_endpoint_definition()
        definition["workflow"]["7"]["inputs"]["text"] = "low quality"

        built = _build(definition, prompt="一只猫\nAvoid: 水印")

        assert _inputs(built, "7")["text"] == "low quality，水印"

    def test_an_empty_literal_takes_the_avoid_text_as_is(self):
        built = _build(comfyui_endpoint_definition(), prompt="一只猫\nAvoid: 水印")

        assert _inputs(built, "7")["text"] == "水印"

    def test_an_unbound_negative_prompt_only_strips_the_lines(self):
        definition = comfyui_endpoint_definition()
        definition["bindings"]["negative_prompt"] = []

        built = _build(definition, prompt="一只猫\n\nAvoid: 水印")

        assert _inputs(built, "6")["text"] == "一只猫"
        assert _inputs(built, "7")["text"] == ""
        assert built.negative_prompt == "水印"

    def test_the_legacy_avoid_line_without_a_logo_is_still_lifted(self):
        built = _build(comfyui_endpoint_definition(), prompt="一只猫\n\nAvoid: BGM、文字字幕、水印")

        assert _inputs(built, "6")["text"] == "一只猫"
        assert _inputs(built, "7")["text"] == "BGM、文字字幕、水印"


class TestMediaValues:
    def test_a_start_frame_is_written_to_its_read_node(self):
        definition = _i2v_definition()

        built = _build(definition, media=MediaInputs(start_image="sub/first.png"))

        assert _inputs(built, "20")["image"] == "sub/first.png"

    def test_reference_images_fill_their_slots_in_order(self):
        definition = _reference_definition()

        built = _build(definition, media=MediaInputs(reference_images=("a.png", "b.png")))

        assert _inputs(built, "20")["image"] == "a.png"
        assert _inputs(built, "21")["image"] == "b.png"
        assert built.dropped_nodes == ()


class TestImageDrop:
    def test_an_optional_entry_loses_its_key(self):
        """No value for the last frame: the image-reading node is deleted, and the video node's
        ``end_image`` is an optional input, so dropping the key is enough.
        """
        definition = _i2v_definition()

        built = _build(definition, media=MediaInputs(start_image="first.png"))

        assert "21" not in built.workflow
        assert "end_image" not in _inputs(built, "30")
        assert _inputs(built, "30")["start_image"] == ["20", 0]
        assert "21" in built.dropped_nodes

    def test_surplus_autogrow_reference_slots_lose_their_keys(self):
        """Fewer Hailuo H3 reference images than slots: the extra ``ref_images.ref_image_N`` keys are
        dropped and the node itself stays.
        """
        definition = _autogrow_reference_definition(slots=3)

        built = _build(definition, media=MediaInputs(reference_images=("a.png",)))

        assert _inputs(built, "50")["ref_images.ref_image_0"] == ["40", 0]
        assert "ref_images.ref_image_1" not in _inputs(built, "50")
        assert "ref_images.ref_image_2" not in _inputs(built, "50")
        assert "41" not in built.workflow
        assert "42" not in built.workflow
        assert built.workflow["50"]["class_type"] == "MiniMaxH3ReferenceToVideo"
        assert _dangling_links(built.workflow) == []

    def test_a_pairwise_merge_node_is_bypassed_and_its_consumer_rewired(self):
        definition = _reference_definition()

        built = _build(definition, media=MediaInputs(reference_images=("a.png",)))

        assert "21" not in built.workflow
        assert "22" not in built.workflow
        assert _inputs(built, "30")["reference_image"] == ["20", 0]

    def test_a_merge_whose_two_inputs_share_one_loader_is_not_bypassed(self):
        """Both inputs of the merge node come from the same image reader: the remaining path points at
        exactly the node just deleted.

        Rewiring to it would give the downstream a dangling link, while the workflow would still be
        submitted and only the remote would error. If it cannot be removed, the merge node must be
        deleted too and the cascade continues; on this graph the cascade runs all the way to the artifact
        node, which is exactly "cannot change it".
        """
        definition = _reference_definition()
        definition["workflow"]["22"]["inputs"]["image2"] = ["20", 0]
        definition["bindings"]["reference_images"] = definition["bindings"]["reference_images"][:1]
        # The merge node's downstream is ordered before it: when the delete pass reaches the downstream the
        # merge has not been removed yet, and the dead link left by rewiring gets no second chance to be
        # cleaned up. On a graph ordered the other way the same defect would be masked by the later hop, so
        # this order is fixed here.
        nodes = definition["workflow"]
        definition["workflow"] = {"30": nodes.pop("30"), **nodes}

        built = _build(definition, media=MediaInputs(reference_images=()))

        assert _dangling_links(built.workflow) == []
        assert "22" not in built.workflow, "摘不掉就该连它一起删，而不是照一条死链改接下游"
        assert "reference_image" not in _inputs(built, "30")

    def test_a_consumer_outside_the_two_tables_repeats_the_last_image_instead(self):
        """The input the slot feeds is in neither the optional-input table nor the merge-node table: the
        graph cannot be changed, so fall back to repeating the last image.

        When this binding was saved, inference already warned with the same rule that "fewer images will
        repeat-fill the last one"; both sides agree.
        """
        definition = _masher_definition()

        built = _build(definition, media=MediaInputs(reference_images=("a.png",)))

        assert _inputs(built, "20")["image"] == "a.png"
        assert _inputs(built, "21")["image"] == "a.png"
        assert "22" in built.workflow
        assert built.dropped_nodes == ()

    def test_the_cascade_continues_past_a_node_type_outside_the_two_tables(self):
        """The second hop of the cascade onward hits a type outside the catalog: delete it as an "other
        node" and continue, stopping only at the next optional input.
        """
        definition = _reference_definition()
        definition["workflow"]["23"] = {"class_type": "SomeCustomImageMasher", "inputs": {"images": ["22", 0]}}
        definition["workflow"]["30"]["inputs"]["reference_image"] = ["23", 0]

        built = _build(definition, media=MediaInputs(reference_images=()))

        assert "22" not in built.workflow
        assert "23" not in built.workflow
        assert "30" in built.workflow
        assert "reference_image" not in _inputs(built, "30")

    def test_reaching_the_output_node_is_refused(self):
        """The whole final-cut chain does not tolerate this image being absent, so the cascade runs all the
        way to the artifact node; this generation can only fail.
        """
        definition = _reference_definition()
        definition["workflow"]["30"]["class_type"] = "SomeCustomVideoNode"

        with pytest.raises(ComfyuiError) as caught:
            _build(definition, media=MediaInputs(reference_images=()))

        assert caught.value.code == IMAGE_DROP_UNSUPPORTED
        assert caught.value.params == {"node": "9"}

    def test_upstream_that_only_fed_a_dropped_node_is_removed_too(self):
        definition = _i2v_definition()
        definition["workflow"]["19"] = {"class_type": "ImageScale", "inputs": {"image": ["18", 0]}}
        definition["workflow"]["18"] = {"class_type": "LoadImageOutput", "inputs": {"image": "raw.png"}}
        definition["workflow"]["21"]["inputs"]["image"] = ["19", 0]
        definition["bindings"]["end_image"] = [
            {"node": "21", "input": "image", "class_type": "ImageOnlyCheckpointLoader"}
        ]

        built = _build(definition, media=MediaInputs(start_image="first.png"))

        assert "21" not in built.workflow
        assert "19" not in built.workflow
        assert "18" not in built.workflow

    def test_a_terminal_node_outside_the_dropped_chain_survives(self):
        """Backward cleanup only walks upstream of deleted nodes; a preview node that never had a downstream
        should not be swept away.
        """
        definition = _i2v_definition()
        definition["workflow"]["40"] = {"class_type": "PreviewImage", "inputs": {"images": ["20", 0]}}

        built = _build(definition, media=MediaInputs(start_image="first.png"))

        assert "40" in built.workflow

    def test_no_reference_image_at_all_drops_every_slot(self):
        definition = _reference_definition()

        built = _build(definition, media=MediaInputs(reference_images=()))

        assert "20" not in built.workflow
        assert "21" not in built.workflow
        assert "22" not in built.workflow
        assert "reference_image" not in _inputs(built, "30")

    def test_a_slot_with_no_consumer_recorded_repeats_the_last_image_instead(self):
        definition = _reference_definition()
        del definition["bindings"]["reference_images"][1]["consumer"]

        built = _build(definition, media=MediaInputs(reference_images=("a.png",)))

        assert _inputs(built, "20")["image"] == "a.png"
        assert _inputs(built, "21")["image"] == "a.png"
        assert "22" in built.workflow
        assert built.dropped_nodes == ()

    def test_a_slot_with_no_consumer_recorded_and_no_image_at_all_keeps_the_literals(self):
        definition = _reference_definition()
        del definition["bindings"]["reference_images"][0]["consumer"]
        del definition["bindings"]["reference_images"][1]["consumer"]

        built = _build(definition, media=MediaInputs(reference_images=()))

        assert _inputs(built, "20")["image"] == "ref_a.png"
        assert _inputs(built, "21")["image"] == "ref_b.png"

    def test_a_merge_node_whose_survivor_is_a_literal_cascades_instead(self):
        definition = _reference_definition()
        definition["workflow"]["22"]["inputs"]["image1"] = "baked.png"

        built = _build(definition, media=MediaInputs(reference_images=()))

        assert "22" not in built.workflow
        assert "reference_image" not in _inputs(built, "30")

    def test_a_definition_without_any_image_binding_leaves_the_graph_alone(self):
        """A text-to-video endpoint has no image-reading node to delete, so no graph change should happen at
        all.
        """
        definition = comfyui_endpoint_definition()

        built = _build(definition, media=MediaInputs())

        assert built.dropped_nodes == ()
        assert set(built.workflow) == set(definition["workflow"])


class TestFailureCodeRegistration:
    def test_the_drop_failure_renders_in_every_locale(self):
        assert IMAGE_DROP_UNSUPPORTED in FAILURE_CODE_KEYS
        reason = encode_failure(IMAGE_DROP_UNSUPPORTED, node="30")

        for locale in ("zh", "en", "vi"):
            rendered = render_failure(reason, make_translator(locale), make_display_names(locale))
            assert "30" in rendered
            assert IMAGE_DROP_UNSUPPORTED not in rendered


def _i2v_definition() -> dict[str, Any]:
    """One image-reading node each for the first and last frame, both landing on optional inputs of the
    video node.
    """
    definition = comfyui_endpoint_definition()
    definition["workflow"]["20"] = {"class_type": "LoadImage", "inputs": {"image": "first.png"}}
    definition["workflow"]["21"] = {"class_type": "LoadImage", "inputs": {"image": "last.png"}}
    definition["workflow"]["30"] = {
        "class_type": "WanFirstLastFrameToVideo",
        "inputs": {"positive": ["6", 0], "start_image": ["20", 0], "end_image": ["21", 0]},
    }
    definition["workflow"]["3"]["inputs"]["latent_image"] = ["30", 0]
    definition["bindings"]["start_image"] = [{"node": "20", "input": "image", "class_type": "LoadImage"}]
    definition["bindings"]["end_image"] = [{"node": "21", "input": "image", "class_type": "LoadImage"}]
    return definition


def _dangling_links(workflow: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Links pointing at nodes no longer in the graph: ``(consumer, input name, upstream)``."""
    return [
        (node_id, name, raw[0])
        for node_id, node in workflow.items()
        for name, raw in (node.get("inputs") or {}).items()
        if isinstance(raw, list) and len(raw) == 2 and isinstance(raw[0], str) and raw[0] not in workflow
    ]


def _reference_definition() -> dict[str, Any]:
    """Two reference image slots are merged into one stream by ``ImageBatch`` and fed into an optional input
    of the video node.
    """
    definition = comfyui_endpoint_definition()
    definition["workflow"]["20"] = {"class_type": "LoadImage", "inputs": {"image": "ref_a.png"}}
    definition["workflow"]["21"] = {"class_type": "LoadImage", "inputs": {"image": "ref_b.png"}}
    definition["workflow"]["22"] = {"class_type": "ImageBatch", "inputs": {"image1": ["20", 0], "image2": ["21", 0]}}
    definition["workflow"]["30"] = {
        "class_type": "WanVaceToVideo",
        "inputs": {"positive": ["6", 0], "reference_image": ["22", 0]},
    }
    definition["workflow"]["3"]["inputs"]["latent_image"] = ["30", 0]
    definition["bindings"]["reference_images"] = [
        {
            "node": "20",
            "input": "image",
            "class_type": "LoadImage",
            "consumer": {"node": "22", "input": "image1", "class_type": "ImageBatch"},
        },
        {
            "node": "21",
            "input": "image",
            "class_type": "LoadImage",
            "consumer": {"node": "22", "input": "image2", "class_type": "ImageBatch"},
        },
    ]
    return definition


def _autogrow_reference_definition(*, slots: int) -> dict[str, Any]:
    """Several reference image slots wired directly to the autogrow port ``ref_images.ref_image_N`` of the
    Hailuo H3 reference-to-video node.
    """
    definition = comfyui_endpoint_definition()
    h3_inputs: dict[str, Any] = {"prompt": "一只猫"}
    targets = []
    for slot in range(slots):
        loader = str(40 + slot)
        definition["workflow"][loader] = {"class_type": "LoadImage", "inputs": {"image": f"ref_{slot}.png"}}
        h3_inputs[f"ref_images.ref_image_{slot}"] = [loader, 0]
        targets.append(
            {
                "node": loader,
                "input": "image",
                "class_type": "LoadImage",
                "consumer": {
                    "node": "50",
                    "input": f"ref_images.ref_image_{slot}",
                    "class_type": "MiniMaxH3ReferenceToVideo",
                },
            }
        )
    definition["workflow"]["50"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": h3_inputs}
    definition["workflow"]["3"]["inputs"]["latent_image"] = ["50", 0]
    definition["bindings"]["reference_images"] = targets
    return definition


def _masher_definition() -> dict[str, Any]:
    """Two reference image slots wired into a custom node outside the catalog: inference recognizes them as
    reference images but cannot change the graph.
    """
    definition = _reference_definition()
    definition["workflow"]["22"]["class_type"] = "SomeCustomImageMasher"
    for target in definition["bindings"]["reference_images"]:
        target["consumer"]["class_type"] = "SomeCustomImageMasher"
    return definition


@pytest.mark.parametrize("count", [0, 1, 3])
def test_reference_audio_rewires_api_slots_in_binding_order_without_stale_audio(count):
    import json
    from pathlib import Path

    definition = comfyui_endpoint_definition()
    definition["workflow"] = json.loads((Path(__file__).parent / "data/minimax_h3_ref2va.json").read_text())
    definition["bindings"] = {
        "prompt": [{"node": "138", "input": "value", "class_type": "PrimitiveStringMultiline"}],
        "output": [{"node": "92", "class_type": "SaveVideo"}],
        "reference_audio": [
            {"node": node, "input": "audio", "class_type": "LoadAudio"} for node in ("501", "502", "503")
        ],
    }
    built = _build(
        definition,
        prompt="<Audio 1> then <Audio 2>",
        media=MediaInputs(reference_audio_files=[f"uploaded-{i}.wav" for i in range(count)]),
    )
    inputs = built.workflow["136"]["inputs"]
    audio_ports = sorted(key for key in inputs if key.startswith("ref_audios."))
    assert len(audio_ports) == count
    assert [built.workflow[inputs[key][0]]["inputs"]["audio"] for key in audio_ports] == [
        f"uploaded-{i}.wav" for i in range(count)
    ]
    assert built.workflow["138"]["inputs"]["value"] == "<Audio 1> then <Audio 2>"
    assert definition["workflow"]["501"]["inputs"]["audio"] == "old-1.wav"


@pytest.mark.parametrize(("ratio", "value"), [("16:9", "landscape"), ("9:16", "portrait")])
def test_aspect_mapping_and_pixel_bindings_use_the_same_ratio(ratio, value):
    definition = comfyui_endpoint_definition()
    definition["workflow"]["20"] = {"class_type": "RatioNode", "inputs": {"ratio": "draft"}}
    definition["bindings"]["aspect_ratio"] = [
        {
            "node": "20",
            "input": "ratio",
            "class_type": "RatioNode",
            "values": {"16:9": "landscape", "9:16": "portrait"},
        }
    ]
    built = _build(definition, aspect_ratio=ratio, resolution="720p")
    assert built.workflow["20"]["inputs"]["ratio"] == value
    assert (built.width > built.height) == (ratio == "16:9")
    with pytest.raises(ComfyuiError, match="comfyui_aspect_ratio_unmapped"):
        _build(definition, aspect_ratio="1:1")
