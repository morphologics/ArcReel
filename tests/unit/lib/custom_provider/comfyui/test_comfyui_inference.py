"""Node binding inference: candidates, scores, signals and hints.

The sample workflows are sampled node shapes from the official ComfyUI template library and Kijai's
community examples, written in the "Export (API)" format; the official template library stores canvas
saves, which cannot be used directly as the API format.
"""

import json
from pathlib import Path

import pytest

from arcreel_market_core.comfyui.bindings import BINDING_KEYS_BY_MEDIA_TYPE
from arcreel_market_core.endpoint_definition.validator import validate_definition
from lib.custom_provider.comfyui.inference import (
    BindingSignal,
    BindingState,
    InferenceNote,
    infer_bindings,
)
from tests.factories import comfyui_endpoint_definition

DATA = Path(__file__).parent / "data"

SAMPLES = {
    "wan21_t2v": "video",
    "wan22_moe_t2v": "video",
    "ltxv_i2v": "video",
    "two_stage_sdxl_svd": "video",
    "kijai_wanvideo_flf2v": "video",
    "wan_vace_flf2v": "video",
    "minimax_h3_ref2v": "video",
    "minimax_h3_i2v": "video",
    "flux_kontext_edit": "image",
    "qwen_image_edit_2509": "image",
    "sdxl_batch_t2i": "image",
}

GRADED_SIGNALS = (
    BindingSignal.MANUAL_BINDING,
    BindingSignal.TITLE_MARKER,
    BindingSignal.EXTERNAL_NODE_FAMILY,
    BindingSignal.SAMPLER_PORT_TRACE,
    BindingSignal.ALIAS_WITH_CLASS_TYPE,
    BindingSignal.ALIAS_ONLY,
    BindingSignal.LINK_TRACE,
)


def sample_workflow(name: str) -> dict:
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


def infer_sample(name: str, *, bindings: dict | None = None, workflow: dict | None = None):
    return infer_bindings(
        {
            "media_type": SAMPLES[name],
            "workflow": workflow if workflow is not None else sample_workflow(name),
            "bindings": bindings if bindings is not None else {},
        }
    )


def landings(result, key: str) -> list[tuple[str, str | None]]:
    return [(c.node, c.input) for c in result.keys[key].candidates if c.selected]


def offered(result, key: str) -> list[tuple[str, str | None]]:
    return [(c.node, c.input) for c in result.keys[key].candidates]


def signals_on(result, key: str) -> set[str]:
    return {hit.signal.value for c in result.keys[key].candidates for hit in c.signals}


def graded_on(result, key: str) -> set[str]:
    return signals_on(result, key) & {signal.value for signal in GRADED_SIGNALS}


def note_codes(result, key: str) -> set[str]:
    return {note.code.value for note in result.keys[key].notes}


def marked(workflow: dict, node: str, title: str) -> dict:
    workflow[node]["_meta"] = {"title": title}
    return workflow


def external_workflow() -> dict:
    """A graph with ComfyUI-Deploy parameter nodes installed: the positive text is driven by an external
    node.
    """
    return {
        "1": {"class_type": "ComfyUIDeployExternalText", "inputs": {"input_id": "prompt", "default_value": "一只猫"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": ["1", 0], "clip": ["3", 1]}},
        "3": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "wan.safetensors"}},
        "4": {"class_type": "KSampler", "inputs": {"seed": 1, "model": ["3", 0], "positive": ["2", 0]}},
        "5": {"class_type": "VAEDecode", "inputs": {"samples": ["4", 0], "vae": ["3", 2]}},
        "6": {"class_type": "CreateVideo", "inputs": {"fps": 16, "images": ["5", 0]}},
        "7": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "video/x", "video": ["6", 0]}},
    }


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_every_sample_gets_a_verdict_on_every_semantic_key(name):
    result = infer_sample(name)
    assert set(result.keys) == BINDING_KEYS_BY_MEDIA_TYPE[SAMPLES[name]]
    for key, verdict in result.keys.items():
        assert isinstance(verdict.state, BindingState), key


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_every_candidate_carries_a_score_and_at_least_one_signal(name):
    for verdict in infer_sample(name).keys.values():
        for candidate in verdict.candidates:
            assert candidate.signals
            assert candidate.score == sum(hit.weight for hit in candidate.signals)


def test_each_graded_signal_is_hit_by_at_least_one_fixture():
    seen: set[str] = set()
    for name in SAMPLES:
        for verdict in infer_sample(name).keys.values():
            seen |= {hit.signal.value for c in verdict.candidates for hit in c.signals}
    seen |= signals_on(
        infer_sample("wan21_t2v", workflow=marked(sample_workflow("wan21_t2v"), "7", "ARCREEL:prompt")), "prompt"
    )
    seen |= signals_on(
        infer_bindings({"media_type": "video", "workflow": external_workflow(), "bindings": {}}), "prompt"
    )
    seen |= signals_on(
        infer_sample(
            "wan21_t2v",
            bindings={"seed": [{"node": "3", "input": "seed", "class_type": "KSampler", "title": "KSampler"}]},
        ),
        "seed",
    )
    assert {signal.value for signal in GRADED_SIGNALS} <= seen


def test_a_single_highest_score_is_selected_automatically():
    result = infer_sample("wan21_t2v")
    assert result.keys["prompt"].state is BindingState.AUTO_SELECTED
    assert landings(result, "prompt") == [("6", "text")]


def test_a_tie_at_the_top_is_ambiguous_and_selects_nothing():
    """The two samplers of a two-stage workflow each have a seed, and neither looks more like the answer
    than the other.
    """
    result = infer_sample("two_stage_sdxl_svd")
    assert result.keys["seed"].state is BindingState.AMBIGUOUS
    assert landings(result, "seed") == []
    assert offered(result, "seed") == [("3", "seed"), ("14", "seed")]
    assert result.savable is False


def test_zero_candidates_reads_as_not_found():
    """When the artifact node only previews and does not save, there are no candidates at all, rather than
    treating the preview node as the final cut.
    """
    result = infer_sample("kijai_wanvideo_flf2v")
    assert result.keys["output"].state is BindingState.NOT_FOUND
    assert result.keys["output"].candidates == ()


def test_an_empty_list_means_the_workflow_does_not_support_that_semantic():
    result = infer_sample("wan21_t2v", bindings={"end_image": []})
    assert result.keys["end_image"].state is BindingState.UNSUPPORTED
    assert result.keys["end_image"].candidates == ()


def test_a_missing_key_is_inferred_from_scratch():
    result = infer_sample(
        "wan21_t2v",
        bindings={
            "prompt": [
                {
                    "node": "6",
                    "input": "text",
                    "class_type": "CLIPTextEncode",
                    "title": "CLIP Text Encode (Positive Prompt)",
                }
            ]
        },
    )
    assert result.keys["prompt"].candidates[0].origin.value == "kept"
    assert result.keys["width"].state is BindingState.AUTO_SELECTED


def test_a_title_marker_suppresses_the_other_signals_on_that_key_only():
    """A marker suppresses inference per semantic key: positive text goes to the marked node, other keys are
    inferred as usual.
    """
    workflow = marked(sample_workflow("wan21_t2v"), "7", "ARCREEL:prompt 我说了算")
    result = infer_sample("wan21_t2v", workflow=workflow)
    assert landings(result, "prompt") == [("7", "text")]
    assert graded_on(result, "prompt") == {BindingSignal.TITLE_MARKER.value}
    assert landings(result, "seed") == landings(infer_sample("wan21_t2v"), "seed")


def test_a_title_marker_is_case_insensitive_and_stops_at_the_first_space():
    workflow = marked(sample_workflow("wan21_t2v"), "40", "arcreel:width 宽")
    assert landings(infer_sample("wan21_t2v", workflow=workflow), "width") == [("40", "width")]


def test_a_marked_node_with_several_fields_is_narrowed_by_the_input_name():
    """``ARCREEL:width`` placed on a node that has both width and height binds only width."""
    workflow = marked(sample_workflow("wan21_t2v"), "40", "ARCREEL:width")
    result = infer_sample("wan21_t2v", workflow=workflow)
    assert landings(result, "width") == [("40", "width")]
    assert ("40", "length") not in offered(result, "width")


def test_reference_image_markers_are_numbered_by_ascending_node_id():
    workflow = sample_workflow("flux_kontext_edit")
    marked(workflow, "147", "ARCREEL:reference_images 后一张")
    marked(workflow, "142", "ARCREEL:reference_images 前一张")
    result = infer_sample("flux_kontext_edit", workflow=workflow)
    assert landings(result, "reference_images") == [("142", "image"), ("147", "image")]


def test_an_external_parameter_node_outranks_the_field_it_drives():
    result = infer_bindings({"media_type": "video", "workflow": external_workflow(), "bindings": {}})
    assert landings(result, "prompt") == [("1", "default_value")]
    assert BindingSignal.EXTERNAL_NODE_FAMILY.value in signals_on(result, "prompt")


def test_an_external_node_whose_parameter_names_another_semantic_is_left_alone():
    workflow = external_workflow()
    workflow["1"]["inputs"]["input_id"] = "my_own_knob"
    result = infer_bindings({"media_type": "video", "workflow": workflow, "bindings": {}})
    assert offered(result, "prompt") == []


def test_polarity_comes_from_the_sampler_ports_not_from_the_node_order():
    result = infer_sample("wan21_t2v")
    assert landings(result, "prompt") == [("6", "text")]
    assert landings(result, "negative_prompt") == [("7", "text")]


def test_a_workflow_without_a_negative_path_reports_not_found_instead_of_the_positive_node():
    """When the negative conditioning comes from zeroing out the positive, the correct answer is "this
    workflow has no negative text".
    """
    result = infer_sample("flux_kontext_edit")
    assert result.keys["negative_prompt"].state is BindingState.NOT_FOUND
    assert landings(result, "prompt") == [("6", "text")]


def test_one_node_holding_both_polarities_is_split_by_input_name():
    """Community-style samplers have no positive/negative ports; the two texts sit in two fields of the same
    node.
    """
    result = infer_sample("kijai_wanvideo_flf2v")
    assert landings(result, "prompt") == [("18", "positive_prompt")]
    assert landings(result, "negative_prompt") == [("18", "negative_prompt")]


def test_the_qwen_editor_carries_prompts_on_a_field_not_called_text():
    result = infer_sample("qwen_image_edit_2509")
    assert landings(result, "prompt") == [("111", "prompt")]
    assert landings(result, "negative_prompt") == [("110", "prompt")]


def test_the_image_field_means_different_things_on_different_carriers():
    """``image`` is a file name on an image-reading node, a first frame on a model conditioning node, and
    just an intermediate link on a resize node.
    """
    result = infer_sample("ltxv_i2v")
    assert landings(result, "start_image") == [("78", "image")]
    assert ("79", "image") not in offered(result, "start_image")


def test_first_and_last_frames_are_told_apart_by_the_port_they_feed():
    result = infer_sample("kijai_wanvideo_flf2v")
    assert landings(result, "start_image") == [("20", "image")]
    assert landings(result, "end_image") == [("21", "image")]


def test_reference_images_record_the_entry_they_feed_in_list_order():
    result = infer_sample("flux_kontext_edit")
    targets = [c.target for c in result.keys["reference_images"].candidates if c.selected]
    assert [t["node"] for t in targets] == ["142", "147"]
    assert [t["consumer"]["input"] for t in targets] == ["image1", "image2"]


def test_autogrow_reference_slots_record_the_entry_they_feed():
    """Hailuo H3 reference images are the growable ``ref_images.ref_image_N``; record per slot which port it
    feeds.

    ``consumer`` is only inferred and not saved with the binding, so this assertion guards "re-importing
    a workflow already in use still infers it": if it cannot be inferred, fewer images than slots can
    only be filled by repeating the last one.
    """
    result = infer_sample("minimax_h3_ref2v")
    targets = [c.target for c in result.keys["reference_images"].candidates if c.selected]
    assert [t["node"] for t in targets] == [str(node) for node in range(401, 410)]
    assert [t["consumer"]["input"] for t in targets] == [f"ref_images.ref_image_{slot}" for slot in range(9)]


def test_minimax_h3_first_and_last_frames_are_told_apart_by_their_named_ports():
    """Hailuo H3 image-to-video first/last frame inputs are named ``first_frame`` / ``last_frame``;
    image-reading nodes are recognized even without a title marker.

    First/last frame entries do not record ``consumer``; which port they feed shows only in the
    link-tracing signal. These two images are not treated as reference images either.
    """
    result = infer_sample("minimax_h3_i2v")
    for key, node, port in (("start_image", "401", "first_frame"), ("end_image", "402", "last_frame")):
        selected = [c for c in result.keys[key].candidates if c.selected]
        assert [(c.node, c.input) for c in selected] == [(node, "image")], key
        traced = [dict(hit.params) for c in selected for hit in c.signals if hit.signal is BindingSignal.LINK_TRACE]
        assert traced == [{"consumer": "136", "input": port}], key
    assert offered(result, "reference_images") == []


def test_an_entry_that_cannot_be_rewired_warns_about_repeated_filling():
    """Image-reading inputs outside the catalog can neither be removed nor bypassed; with fewer images than
    slots, the last one can only be repeated.
    """
    workflow = sample_workflow("wan_vace_flf2v")
    workflow["90"] = {"class_type": "MyStyleReference", "inputs": {"reference_image": ["82", 0], "weight": 0.6}}
    workflow["84"]["inputs"].pop("reference_image")
    result = infer_sample("wan_vace_flf2v", workflow=workflow)
    assert landings(result, "reference_images") == [("82", "image")]
    assert InferenceNote.REFERENCE_CONSUMER_UNKNOWN.value in note_codes(result, "reference_images")


def test_an_optional_entry_is_dropped_instead_of_repeated_and_needs_no_warning():
    result = infer_sample("wan_vace_flf2v")
    assert landings(result, "reference_images") == [("82", "image")]
    assert note_codes(result, "reference_images") == set()


def test_frames_encoded_as_a_control_video_are_not_reported_as_reference_images():
    """VACE stitches the first/last frames into an image batch fed to the control video; those two images
    are not reference images, and first/last frames cannot be inferred either.
    """
    result = infer_sample("wan_vace_flf2v")
    assert [node for node, _ in offered(result, "reference_images")] == ["82"]
    assert result.keys["start_image"].state is BindingState.NOT_FOUND
    assert InferenceNote.MANUAL_ONLY_NODE.value in {note.code.value for note in result.notes}


def test_a_two_stage_workflow_takes_the_size_group_closest_to_the_output():
    result = infer_sample("two_stage_sdxl_svd")
    assert landings(result, "width") == [("12", "width")]
    assert ("5", "width") in offered(result, "width")


def test_the_bound_size_entry_carries_the_step_of_its_carrier():
    result = infer_sample("wan21_t2v")
    assert result.keys["width"].selected_targets[0]["step"] == 16
    assert infer_sample("two_stage_sdxl_svd").keys["width"].selected_targets[0]["step"] == 8


def test_frames_come_from_the_carrier_field_whatever_it_is_called():
    assert landings(infer_sample("wan21_t2v"), "frames") == [("40", "length")]
    assert landings(infer_sample("kijai_wanvideo_flf2v"), "frames") == [("24", "num_frames")]
    assert landings(infer_sample("two_stage_sdxl_svd"), "frames") == [("12", "video_frames")]


def test_fps_binds_the_output_side_node_not_the_model_side_frame_rate():
    result = infer_sample("ltxv_i2v")
    assert landings(result, "fps") == [("57", "fps")]
    assert ("69", "frame_rate") not in offered(result, "fps")
    assert result.keys["fps"].selected_targets[0]["direction"] == "read"


def test_a_wired_field_binds_the_constant_node_it_comes_from():
    result = infer_sample("wan22_moe_t2v")
    assert landings(result, "fps") == [("161", "value")]


def test_a_field_computed_upstream_is_left_unbound_with_a_hint():
    result = infer_sample("wan22_moe_t2v")
    assert result.keys["frames"].state is BindingState.NOT_FOUND
    assert InferenceNote.COMPUTED_SOURCE.value in note_codes(result, "frames")


def test_only_the_sampler_that_actually_takes_noise_is_a_seed_candidate():
    """In MoE's low-noise stage ``add_noise`` is disable, so the seed is always 0."""
    result = infer_sample("wan22_moe_t2v")
    assert landings(result, "seed") == [("70", "noise_seed")]
    assert ("71", "noise_seed") not in offered(result, "seed")


def test_the_seed_entry_defaults_to_a_fresh_value_every_submission():
    assert infer_sample("wan21_t2v").keys["seed"].selected_targets[0]["policy"] == "random"


@pytest.mark.parametrize("class_type", ["SaveImage", "SaveImageAdvanced", "SaveAnimatedWEBP", "SaveWEBM"])
def test_a_saver_that_cannot_export_a_video_container_is_never_offered(class_type: str):
    """Artifact candidates only list save nodes that export ISO BMFF: inferring onto a node that cannot
    produce a final-cut container would only be caught as a mismatch at fetch time.
    """
    workflow = sample_workflow("wan21_t2v")
    workflow["59"] = {"class_type": class_type, "inputs": {"filename_prefix": "still", "images": ["8", 0]}}
    result = infer_sample("wan21_t2v", workflow=workflow)
    assert landings(result, "output") == [("58", None)]
    assert ("59", None) not in offered(result, "output")


def test_an_animated_webp_saver_is_never_offered_as_an_image_output():
    """An animated image is not a storyboard image: storing it as an image only yields the first frame."""
    workflow = sample_workflow("sdxl_batch_t2i")
    workflow["59"] = {"class_type": "SaveAnimatedWEBP", "inputs": {"filename_prefix": "anim", "images": ["8", 0]}}
    result = infer_sample("sdxl_batch_t2i", workflow=workflow)
    assert ("59", None) not in offered(result, "output")


def test_a_preview_node_never_becomes_the_output():
    result = infer_sample("two_stage_sdxl_svd")
    assert landings(result, "output") == [("58", None)]
    assert ("20", None) not in offered(result, "output")


def test_the_deeper_of_two_savers_wins_and_equal_depth_goes_to_the_user():
    workflow = sample_workflow("wan21_t2v")
    workflow["59"] = {"class_type": "CreateVideo", "inputs": {"fps": 16, "images": ["8", 0]}}
    workflow["60"] = {"class_type": "SaveVideo", "inputs": {"filename_prefix": "b", "video": ["59", 0]}}
    tied = infer_sample("wan21_t2v", workflow=workflow)
    assert tied.keys["output"].state is BindingState.AMBIGUOUS

    workflow["60"]["inputs"]["video"] = ["61", 0]
    workflow["61"] = {"class_type": "CreateVideo", "inputs": {"fps": 16, "images": ["62", 0]}}
    workflow["62"] = {"class_type": "ImageUpscaleWithModel", "inputs": {"image": ["8", 0]}}
    deeper = infer_sample("wan21_t2v", workflow=workflow)
    assert landings(deeper, "output") == [("60", None)]


def test_a_saver_that_only_previews_is_excluded_but_still_carries_the_frame_rate():
    result = infer_sample("kijai_wanvideo_flf2v")
    assert offered(result, "output") == []
    assert landings(result, "fps") == [("30", "frame_rate")]


def test_a_batch_field_above_one_is_reported_without_touching_the_workflow():
    result = infer_sample("sdxl_batch_t2i")
    codes = {note.code.value for note in result.notes}
    assert InferenceNote.BATCH_SIZE_ABOVE_ONE.value in codes


def test_two_keys_cannot_both_write_one_field_and_the_weaker_one_yields_it():
    """Markers are given per node, so one text field can satisfy both the positive and the negative
    criteria.

    If both keys really landed there, the request builder would write the positive prompt first and then
    append the Avoid text to the same field, and the negative prompt the user gets would actually be the
    positive one. The higher-scoring key stays; the other yields this candidate.
    """
    workflow = marked(sample_workflow("wan21_t2v"), "7", "ARCREEL:prompt")
    result = infer_sample("wan21_t2v", workflow=workflow)

    assert landings(result, "prompt") == [("7", "text")]
    assert result.keys["negative_prompt"].state is BindingState.NOT_FOUND
    assert InferenceNote.TARGET_TAKEN.value in {note.code.value for note in result.keys["negative_prompt"].notes}


def test_a_field_two_keys_want_equally_is_left_to_neither():
    """One image reader feeds both the first-frame input and the reference image input: the two keys tie, so
    neither takes it automatically.
    """
    workflow = sample_workflow("wan21_t2v")
    workflow["20"] = {"class_type": "LoadImage", "inputs": {"image": "a.png"}, "_meta": {"title": "图"}}
    workflow["21"] = {"class_type": "WanImageToVideo", "inputs": {"positive": ["6", 0], "start_image": ["20", 0]}}
    workflow["22"] = {"class_type": "WanVaceToVideo", "inputs": {"positive": ["6", 0], "reference_image": ["20", 0]}}

    result = infer_sample("wan21_t2v", workflow=workflow)

    assert result.keys["start_image"].state is BindingState.NOT_FOUND
    assert result.keys["reference_images"].state is BindingState.NOT_FOUND


def test_a_saved_binding_keeps_its_field_and_inference_yields_it_instead():
    """A target the user confirmed is not yielded by inference: a saved binding outweighs any inference
    signal, and a marker cannot override it either.
    """
    marker = "ARCREEL:prompt"
    workflow = marked(sample_workflow("wan21_t2v"), "7", marker)
    saved = {"negative_prompt": [{"node": "7", "input": "text", "class_type": "CLIPTextEncode", "title": marker}]}

    result = infer_sample("wan21_t2v", workflow=workflow, bindings=saved)

    assert landings(result, "negative_prompt") == [("7", "text")]
    assert result.keys["prompt"].state is BindingState.NOT_FOUND


def test_two_saved_bindings_on_one_field_are_not_savable():
    """When both sides are user-confirmed targets inference leaves them alone, but the definition is
    inconsistent and must be blocked before saving.
    """
    entry = {"node": "6", "input": "text", "class_type": "CLIPTextEncode", "title": "正向"}

    assert infer_sample("wan21_t2v", bindings={"prompt": [entry], "negative_prompt": [entry]}).savable is False


def test_a_key_that_yields_a_field_does_not_settle_on_another_one_already_taken():
    """After yielding, the second choice may collide with someone else again: one round is not enough;
    resolve until nobody yields any more.

    The last frame takes the image reader 78 via a marker, the first frame yields it and switches to 90,
    while the reference image also claims 90. With only one round of claims this second collision goes
    unhandled, and the first frame and reference image both go out on 90, exactly the scene mutually
    exclusive targets are meant to block.
    """
    workflow = marked(sample_workflow("ltxv_i2v"), "78", "ARCREEL:end_image")
    workflow["90"] = {"class_type": "LoadImage", "inputs": {"image": "b.png"}, "_meta": {"title": "Load Image"}}
    workflow["91"] = {"class_type": "WanVaceToVideo", "inputs": {"reference_image": ["90", 0]}}
    workflow["92"] = {"class_type": "WanImageToVideo", "inputs": {"start_image": ["90", 0]}}

    result = infer_sample("ltxv_i2v", workflow=workflow)

    assert landings(result, "end_image") == [("78", "image")]
    # On 90 the first frame and reference image tie; by the tie rule neither stays, and both keys should hear
    # what they yielded.
    assert landings(result, "start_image") == []
    assert landings(result, "reference_images") == []
    assert note_codes(result, "reference_images") == {InferenceNote.TARGET_TAKEN.value}
    assert result.savable is True


def test_a_read_only_key_does_not_claim_the_field_it_reads():
    """Frame rate only reads its value from the field and does not write back, so it does not conflict with
    write targets.
    """
    result = infer_sample("wan21_t2v")

    assert landings(result, "fps") != []
    assert result.keys["fps"].state is BindingState.AUTO_SELECTED


def test_the_inference_result_saves_as_a_definition_without_errors():
    """Inferred entries saved as-is must pass definition validation.

    Inference and the definition schema are two halves of one contract: one extra field on an entry that
    the schema does not declare (writeTarget is ``additionalProperties: false``) makes the inferred
    result impossible to save back, and that only shows at save time. ltxv_i2v has an image-reading node
    wired into the first-frame port, which covers the rule that only reference images carry ``consumer``.
    """
    workflow = sample_workflow("ltxv_i2v")
    result = infer_sample("ltxv_i2v", workflow=workflow)
    definition = comfyui_endpoint_definition(
        media_type="video",
        workflow=workflow,
        bindings={key: list(r.selected_targets) for key, r in result.keys.items() if r.selected_targets},
    )

    assert landings(result, "start_image") == [("78", "image")]
    assert validate_definition(definition).errors == ()


def test_a_result_is_savable_only_when_nothing_is_pending_and_the_two_required_keys_landed():
    assert infer_sample("wan21_t2v").savable is True
    assert infer_sample("kijai_wanvideo_flf2v").savable is False
    assert infer_sample("two_stage_sdxl_svd").savable is False
