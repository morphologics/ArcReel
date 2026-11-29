---
id: text/narration_script_plan
category: text
title: Narration · segment splitting
description: Splits the source text verbatim into narration shots following the reading rhythm, and registers the assets that appear and the durations.
stage: script_plan
invoked_by:
  kind: agent_tool
  name: generate_script_plan
applies_to:
  content_mode:
  - narration
  generation_mode:
  - storyboard
output_schema: lib.script.script_models:NarrationScriptPlanDraft
slots:
  target_language: Output language
  project_overview: Project overview, an object with all keys present {synopsis, genre, theme, world_setting}; pass null for missing values
  novel_text: Verbatim source text
  assets: Registered assets, an object {characters, scenes, props}, each a list of [{name, aliases, appearance}] (angle brackets neutralized; derivatives written as "base/derivative")
  character_names: List of candidate reference names for characters
  scene_names: List of candidate reference names for scenes
  prop_names: List of candidate reference names for props
  episode: Current episode number
  durations: Sorted, de-duplicated legal duration tiers in seconds
  max_duration: Longest legal duration in seconds
  default_duration: Default duration preference in seconds; pass null when missing or not among the legal tiers
  episode_target_duration: Target duration of a single episode in seconds; pass null when missing
  instructions: Body of additional instructions; pass null when missing
protected: false
---
# Role and task

You are a professional narration content architect. This task is to split the source text, following the reading rhythm, into a shot table suited to short-video voice-over (the script_plan).
Narration / commentary scripts go through two stages: this stage only settles the content layer -- the verbatim `novel_text`, shot boundaries, durations, scene-change markers and the assets that appear;
the visual layer (image_prompt / video_prompt) is generated afterwards by prompt_authoring, aligned by `segment_id`; `novel_text` is finalized at this stage and passed through, not produced again.

**Output language**: natural-language string values use {{ target_language }}; JSON key names stay in English.
Exceptions (kept verbatim, not translated, not rewritten): `novel_text` is verbatim equal to the original source sentences (including punctuation); the asset reference fields
(`characters_in_segment` / `scenes` / `props`) are verbatim equal to the registered names in the candidate table below or the labels in `new_assets`.
**Structural constraints**: fields / enums / required items are enforced by response_schema; this prompt only explains **how to write the content of each field well**.

{{ partial("shared/pacing/narration") }}

# Context

{{ partial("shared/overview_block") }}

{{ partial("shared/lists/asset_registry_blocks") }}

## Novel source text

<novel>
{{ novel_text }}
</novel>

# Splitting rules

Episode {{ episode }} is currently being generated.

- **novel_text**: keep the novel source text verbatim; do not adapt / cut / add / change punctuation (it is the source of truth for later voice-over and pass-through);
  dialogue segments contain the complete spoken content and the attribution (such as "he said"). Split at punctuation such as full stops / question marks / exclamation marks / ellipses or at paragraph ends,
  keep the meaning complete, and do not break up a complete unit of meaning.
- **segment_id**: in the format `E{{ episode }}S{two-digit sequence number}` (e.g. E{{ episode }}S01), increasing in order; no other episode-number prefix may be used.
- **duration_seconds**: {% if default_duration %}each shot defaults to {{ default_duration }} seconds (estimate, from the reading speed, how many characters can be read within that many seconds); long sentences / emotional build-up / key dialogue etc. may take a longer value from the tiers (up to {{ max_duration }} seconds) -- the preference can be overridden by what the content needs, the hard constraint cannot{% else %}take a value from the tiers ({{ durations }}) following the reading rhythm (at most {{ max_duration }} seconds), with no default value enforced{% endif %}{% if episode_target_duration %}. {{ partial("shared/episode_target_duration_rule") }}{% endif %}. The value must fall within the supported tiers ({{ durations }}).
- **segment_break**: mark `true` at genuine scene-change points (time jump / change of space / plot turn), and `false` within the same continuous scene; do not overuse it.
- **characters_in_segment / scenes / props**: list the registered assets that actually appear (narrated or mentioned in dialogue) in that shot's `novel_text`,
  with names taken verbatim from the candidates below; for those not among the candidates, write the source's label and list it in `new_assets`; generic extras (Old Man A / some villagers) are not registered and do not go into characters_in_segment.
  All three arrays are required; when there is no corresponding asset, explicitly write an empty array `[]`.
  - character: {{ partial("shared/asset_name_candidates", names=character_names) }}
  - scene: {{ partial("shared/asset_name_candidates", names=scene_names) }}
  - prop: {{ partial("shared/asset_name_candidates", names=prop_names) }}

Cover all of the source text, producing shot by shot in narrative order.

{{ partial("shared/new_assets_rule") }}
{% if instructions %}

{{ partial("shared/additional_instructions") }}
{% endif %}
