---
id: text/reference_video_script_plan
category: text
title: Reference video · unit splitting
description: Splits the source text into a reference-video unit table; each unit has a duration, a source anchor and a body in reference syntax.
stage: script_plan
invoked_by:
  kind: agent_tool
  name: generate_script_plan
applies_to:
  content_mode: [drama, narration]
  generation_mode: [reference_video]
  source_kind: [novel, screenplay]
output_schema: lib.script.script_models:ReferenceScriptPlanFlatDraft
slots:
  source_kind: Source text type; only drama takes screenplay
  target_language: Output language
  project_overview: Project overview, an object with all keys present {synopsis, genre, theme, world_setting}; pass null for missing values
  assets: Registered assets, an object {characters, scenes, props}, each a list of [{name, aliases, appearance}] (angle brackets neutralized; derivatives written as "base/derivative")
  character_names: List of candidate reference names for characters (including base/derivative)
  scene_names: List of candidate reference names for scenes
  prop_names: List of candidate reference names for props
  novel_text: Verbatim source text
  episode_outline: Outline of this episode, an object with all keys present {title, story_beats, hook, next_episode_teaser}; pass null when there is no valid content
  next_episode_outline: Outline of the next episode, same shape as above; pass null when there is no valid content
  episode: Current episode number
  durations: Sorted, de-duplicated legal duration tiers in seconds, already formatted as text
  duration_tiers: The two sets of "reference images ↔ duration" tiers, an object {with_references, without_references, default_with_references_only, default_without_references_only}, tiers already formatted as text; the last two indicate that the default duration falls in only one of the two sets; pass null when the two sets are identical or the model does not declare them
  default_duration: Default duration preference in seconds; pass null when not set
  speech_rate: Speaking rate of spoken lines (reading units / second), already formatted as text
  speech_unit: Measure word for the reading unit (character / word)
  max_duration: Upper duration limit of a single generation (seconds)
  max_reference_images: Upper limit of reference images for a single video unit; pass null when unlimited
  max_speakers: Upper limit of speakers in a single video unit when both buckets are the same; pass null when unconstrained or the buckets differ
  reference_max_speakers: Upper limit of speakers in a video unit with usable reference images when the buckets differ; pass null when unconstrained or the buckets are the same
  text_max_speakers: Upper limit of speakers in a video unit without usable reference images when the buckets differ; pass null when unconstrained or the buckets are the same
  episode_target_duration: Target duration of a single episode in seconds; pass null when not set
  instructions: Body of additional instructions; pass null when missing
protected: false
---
# Role and task

{{ variant("text/reference_video_script_plan/task", source_kind) }}
Each video_unit corresponds to **one video generation call**; its body is one continuous frame description, fully covered by a single generation.
What this stage settles is the **structure and content contract**: unit boundaries, durations, placement of dialogue, identification of the core assets -- the user will review and confirm this contract unit by unit.
Visual arrangement (shot size / composition / expansion of camera moves) is generated afterwards by prompt_authoring using your split as the base; it is not written at this stage.

**Output language**: all string values must use {{ target_language }}; JSON key names stay in English.
Exceptions (kept verbatim, not translated): asset names in `@[Name]` must be verbatim equal to the registered names in the candidate table below or the labels in `new_assets`; `source_text` must be copied verbatim from the source text.
**Structural constraints**: fields / enums / required items are enforced by response_schema; this prompt only explains **how to write the content of each field well**.

# Context

{{ partial("shared/overview_block") }}

{{ partial("shared/lists/asset_registry_blocks") }}

{{ variant("text/reference_video_script_plan/source_heading", source_kind) }}

<{{ source_kind }}>
{{ novel_text }}
</{{ source_kind }}>

{% if episode_outline %}
<episode_outline>
{% if episode_outline.title %}
Title: {{ episode_outline.title }}
{% endif %}
{{ partial("shared/lists/episode_outline_lines", outline=episode_outline) }}
</episode_outline>

{% endif %}
{% if next_episode_outline %}
<next_episode_outline>
{% if next_episode_outline.title %}
Title: {{ next_episode_outline.title }}
{% endif %}
{{ partial("shared/lists/episode_outline_lines", outline=next_episode_outline) }}
</next_episode_outline>

{% endif %}
# Splitting rules

Episode {{ episode }} is currently being generated. Cover all of the source plot, producing unit by unit in narrative order.

- **Unit boundaries**: {{ variant("text/reference_video_script_plan/unit_rule", source_kind) }}
- **source_text**: the source excerpt the unit is based on, **copied verbatim** (the start and end may be truncated, but nothing in the middle may be deleted, rewritten, translated or summarized).
  It is a traceability anchor, used to map the generated result back to the source; not copying verbatim will be rejected by mechanical validation.
- **Duration decision order** (top to bottom; higher priorities are hard boundaries, lower priorities optimize within them):
  1. Hard constraint: `duration_seconds` is the unit's duration (one generation call, one duration) and must take a value from the supported tiers ({{ durations }}).
     When the duration the narrative needs does not fit, re-split that unit into multiple units in narrative order; **the duration must not be violated**.
{% if duration_tiers %}
     For this model, the tiers are further split into two sets by "with or without reference images", chosen by whether the unit's **frame description has `@` asset references** (the speaker of a dialogue marker `@[Character]{line}` does not count -- it does not generate a reference image, it only drives the voice declaration): with `@` references take ({{ duration_tiers.with_references }}), without take ({{ duration_tiers.without_references }}). The server sets the tier by the **reference images available** for the unit at this moment: when a referenced asset does not yet have a generated reference image, the unit is run with the without-references set of tiers. Choose one of the two: either switch to a value within the tiers matching the unit's reference state, or adjust the references -- blend secondary assets into the descriptive text without an `@` reference, so that the without-references set of tiers applies.
{% endif %}
  2. Dialogue lower bound: first estimate roughly how many seconds it takes to read out all the unit's dialogue and off-screen voice (speaking rate about {{ speech_rate }} {{ speech_unit }}/second),
     and take a tier **not lower than** that number of seconds. This is a one-way lower bound -- dialogue is never squeezed into a short tier it cannot be read out in; units without dialogue have no such lower bound.
     When the amount of dialogue exceeds the longest tier ({{ max_duration }} seconds), split the unit; do not cram the dialogue into one unit.
  3. Default preference: {% if default_duration %}a unit defaults to {{ default_duration }} seconds{% if duration_tiers and duration_tiers.default_with_references_only %} (this default value falls only within the tiers for units with `@` references; units in the other state take values per the hard constraint above){% endif %}{% if duration_tiers and duration_tiers.default_without_references_only %} (this default value falls only within the tiers for units without `@` references; units in the other state take values per the hard constraint above){% endif %}; when the narrative needs more, a longer tier may be taken (the preference can be overridden by what the content needs, the hard constraint cannot){% else %}take values from the tiers as the narrative needs, with no default value enforced{% endif %}.
  4. Packing efficiency: within 1-3, organize the body content{% if episode_target_duration %}, packing to this episode's target duration -- {{ partial("shared/episode_target_duration_rule") }}; within the target a single unit may be long or short and need not approach the single-generation limit of {{ max_duration }} seconds, and also{% else %} so that unit durations approach {{ max_duration }} seconds;{% endif %} do not default to the shortest / conservative value.
{% if max_reference_images %}
- **References limit**: the asset names `@`-referenced **in a unit's frame description** (after de-duplication) are no more than {{ max_reference_images }} (the speaker of a dialogue marker `@[Character]{line}` does not count -- it does not generate a reference image); when exceeded, blend secondary characters into the background description (without an `@` reference); do not compress the main assets.
{% endif %}
{% if max_speakers %}
- **Reference audio limit**: the number of speakers in one video unit (de-duplicated by the character's base; derivatives share the base's voice) is no more than {{ max_speakers }}; when exceeded, split the shots by speaker into different video units. A character without reference audio still counts as a speaker.
{% endif %}
{% if reference_max_speakers %}
- **Reference audio limit**: the number of speakers in a video unit with usable reference images (de-duplicated by the character's base; derivatives share the base's voice) is no more than {{ reference_max_speakers }}; when exceeded, split the shots by speaker into different video units. A character without reference audio still counts as a speaker.
{% endif %}
{% if text_max_speakers %}
- **Reference audio limit**: the number of speakers in a video unit without usable reference images (de-duplicated by the character's base; derivatives share the base's voice) is no more than {{ text_max_speakers }}; when exceeded, split the shots by speaker into different video units. A character without reference audio still counts as a speaker.
{% endif %}

# Body writing syntax

{{ partial("shared/writing_syntax") }}

# Body writing guide for this stage

- The frame description focuses on the **visible action** of the present moment: who did what, interactions with objects, environmental dynamics; verbs describe physically observable actions
  (reach out / turn around / push the door / throw toward), avoiding inner-state verbs such as "sink into / recall / realize / decide".
- Take asset names verbatim from the candidates below; for those not among the candidates, write the source's label and list it in `new_assets` (see below); the same applies to the speakers of dialogue markers:
  - character: {{ partial("shared/asset_name_candidates", names=character_names) }}
  - scene: {{ partial("shared/asset_name_candidates", names=scene_names) }}
  - prop: {{ partial("shared/asset_name_candidates", names=prop_names) }}
{{ variant("text/reference_video_script_plan/dialogue_rule", source_kind) }}
- Each unit's body must `@`-reference the scene asset of the place where it happens; when the location switches to a new unit, change to the new location's scene,
  and consecutive units at an unchanged location repeat the reference to the same scene in each unit (only use text for the location when the candidate table has no matching scene).
- This stage does not write shot size / composition / camera movement (prompt_authoring adds them); just write the narrative content and the course of the action clearly.

{{ partial("shared/new_assets_rule") }}
{% if instructions %}

{{ partial("shared/additional_instructions") }}
{% endif %}
