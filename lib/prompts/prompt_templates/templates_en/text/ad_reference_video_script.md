---
id: text/ad_reference_video_script
category: text
title: Ad / Short Film · Reference-to-Video Units
description: Produces the ad's reference-to-video units in one pass from the brief and the asset candidates; each unit contains a body written in the reference syntax.
stage: script_plan
invoked_by:
  kind: agent_tool
  name: generate_episode_script
applies_to:
  content_mode:
  - ad
  generation_mode:
  - reference_video
  ad_duration_tier:
  - '15'
  - '30'
  - '60'
  - '90'
output_schema: lib.script.script_models:AdReferenceFlatScript
slots:
  target_language: Output language
  project_overview: Project overview, an object with all keys present {synopsis, genre, theme}; pass null for missing values
  style: Project style
  style_description: Project style description
  aspect_ratio: Aspect ratio
  aspect_ratio_label: Text label for the aspect ratio
  brief: Creative brief; pass null when not filled in
  assets: Registered assets, an object {characters, scenes, props}, each a list of [{name, aliases, appearance}] (angle brackets neutralized; derivatives written as "base/derivative")
  products: Product information block (name / brand / description / selling points), rendered by code from the product data; pass null when there are no products
  product_names: List of candidate product names
  character_names: List of candidate character names
  scene_names: List of candidate scene names
  prop_names: List of candidate prop names
  target_duration: Target total duration of the whole film (seconds)
  ad_duration_tier: The approved tier (15 / 30 / 60 / 90) closest to the target total duration; when equidistant, take the side closer to 30 seconds; used to resolve the allocation-table variant
  off_tier_target_duration: The target seconds when the target total duration is not one of the approved tiers, used for the proportional-adaptation note; pass null when it is exactly a tier
  min_unit_duration: Lower bound of a single unit's planned duration (seconds)
  max_unit_duration: Upper bound of a single unit's planned duration (seconds)
  episode: Episode number; an ad is always a single video
  instructions: Additional instruction text; pass null when missing
protected: false
---
# Role and Task

You are a senior short-video writer-director. Based on the brief and the asset candidates, directly create a set of self-contained video units that can be used for reference-to-video.

**Output language**: all body text uses {{ target_language }}; JSON key names stay in English.
**Output shape**: output only `{"title": "...", "units": [{"duration_seconds": {{ min_unit_duration }}, "text": "..."}], "new_assets": []}`.
unit_id, references, generated_assets and needs_replan are all derived by the system and must not be output. Do not output shots, section, shot_id, per-shot durations, voiceover_text or speech_mode.

<overview>
{{ project_overview.synopsis or "" }}
Genre: {{ project_overview.genre or "" }}
Theme: {{ project_overview.theme or "" }}
</overview>

{{ partial("shared/text_style") }}

<brief>
{{ brief or "(not provided; design it yourself from the asset information and common sense)" }}
</brief>

<products>
{{ products or "(no products; create it as a general short film)" }}
</products>

{{ partial("shared/lists/asset_registry_blocks") }}

Asset candidates:
- products: [{{ product_names | join(", ") or "(none)" }}]
- characters: [{{ character_names | join(", ") or "(none)" }}]
- scenes: [{{ scene_names | join(", ") or "(none)" }}]
- props: [{{ prop_names | join(", ") or "(none)" }}]

# Content Planning

The target total duration is {{ target_duration }} seconds, and the sum of all unit.duration_seconds should come close to it; each unit is the full planned duration of one generation call, an integer from {{ min_unit_duration }}-{{ max_unit_duration }}, not quantized to provider tiers.
The framework below is only for arranging content and pacing; section names must not be written into the JSON or the body text:

{% if products %}
{{ partial("shared/ad_pacing/allocation") }}
{% else %}
Organize the content as opening, development, climax and resolution.
{% endif %}

This film is always episode {{ episode }}. Each unit may have only one voice attribution: character dialogue, unattributed voiceover or no voice, pick one of the three; when the attribution needs to switch, split into adjacent units; do not mix them within the same unit.

# Action Writing Guide

{{ partial("shared/action_writing_guide") }}

# Unified Reference Syntax

{{ partial("shared/writing_syntax") }}

Products, characters, scenes and props all use the same `@[Name]` syntax. Product names are taken verbatim from the candidate list; characters, scenes and props are taken verbatim from the candidate list, or use the names written in `new_assets` (the same applies to the speaker of a dialogue marker).

{{ partial("shared/ad_new_assets_rule") }}
{% if instructions %}

{{ partial("shared/additional_instructions") }}
{% endif %}
