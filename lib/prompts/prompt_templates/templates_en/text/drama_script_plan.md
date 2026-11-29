---
id: text/drama_script_plan
category: text
title: Drama Script Planning
description: Splits this episode's source text into structured shot content for a drama performance - shot boundaries, appearing assets, frame descriptions, verbatim spoken lines and source anchors.
stage: script_plan
invoked_by:
  kind: agent_tool
  name: generate_script_plan
applies_to:
  content_mode:
  - drama
  generation_mode:
  - storyboard
  source_kind:
  - novel
  - screenplay
output_schema: lib.script.script_models:DramaNormalizedScript
slots:
  source_kind: Source text type
  target_language: Output language, taken from the project's source language
  project_overview: Project overview, an object with all keys present {synopsis, genre, theme, world_setting}; pass null for missing values
  style: Project art style
  assets: Registered assets, an object {characters, scenes, props}, each a list of [{name, aliases, appearance}] (angle brackets neutralized; derivatives written as "base/derivative")
  character_names: Character names that can be referenced, derivatives written as "base/derivative"
  scene_names: Scene names that can be referenced
  prop_names: Prop names that can be referenced
  novel_text: This episode's source text
  episode: Episode number
  durations: Second tiers supported by the video model
  max_duration: Seconds of the longest tier
  default_duration: Default seconds for a single shot; empty when not set
  speech_rate: Speech rate of spoken lines (reading units per second)
  speech_unit: Measure word for the reading unit (character or word)
  episode_target_duration: Target duration of a single episode in seconds; empty when not set
  episode_outline: This episode's outline (title, story_beats, hook, next_episode_teaser); empty when not planned
  next_episode_outline: Next episode's outline, same shape as this episode's outline; empty when not planned
  instructions: Additional instructions; empty when not provided
protected: false
---
{{ variant("text/drama_script_plan/task", source_kind) }}

**Output language**: natural-language string values must use {{ target_language }}; JSON key names / enum values stay in English.{{ variant("text/drama_script_plan/language_rule", source_kind) }}
**Structural constraints**: fields / enums / required items are enforced by response_schema; this prompt only explains **how to write good content for each field**.

{{ partial("shared/pacing/drama") }}

## Project Information

<overview>
{{ project_overview.synopsis or "" }}

Genre: {{ project_overview.genre or "" }}
Core theme: {{ project_overview.theme or "" }}
World setting: {{ project_overview.world_setting or "" }}
</overview>

<style>
{{ style }}
</style>

{{ partial("shared/lists/asset_registry_blocks") }}

## Source Text

<{{ source_kind }}>
{{ novel_text }}
</{{ source_kind }}>

{% if episode_outline %}
<episode_outline>
This episode's outline (designed in episode planning; the script content should cover all story beats):
{% if episode_outline.title %}
Episode title: {{ episode_outline.title }}
{% endif %}
{{ partial("shared/lists/episode_outline_lines", outline=episode_outline) }}
</episode_outline>

{% if episode_outline.hook or episode_outline.next_episode_teaser %}
The frames and dialogue of the final scene (the last shot or last few shots) must actually present the dramatic content of the episode-ending hook, so the suspense freezes on screen; when there is a next-episode teaser line, lead into it naturally through the closing frames or dialogue, and do not awkwardly insert a voiceover with the words "Next episode".

{% endif %}
{% endif %}
{% if next_episode_outline %}
<next_episode_outline>
Next episode's outline (only for designing how this episode's ending connects; do not write the next episode's plot into this episode ahead of time):
{% if next_episode_outline.title %}
Next episode title: {{ next_episode_outline.title }}
{% endif %}
{{ partial("shared/lists/episode_outline_lines", outline=next_episode_outline) }}
</next_episode_outline>

{% endif %}
# Field Writing Guide

Split the source text into ordered shots and produce structured shot content for each one. Episode {{ episode }} is currently being generated.

## Basic Fields

- **scene_id**: `E{{ episode }}S{two-digit number}` format (e.g. E{{ episode }}S01), incrementing in shot order; a prefix with any other episode number must not be used.
- **duration_seconds**:
  - Tier: {% if default_duration %}choose from the supported second tiers ({{ durations }}) according to the frame content: default {{ default_duration }} seconds; frames such as fights / large-scale scenes / emotional build-up can take a longer tier, up to {{ max_duration }} seconds; do not default to the shortest tier{% else %}from the supported second tiers ({{ durations }}), match a suitable duration to the complexity of the frame content (at most {{ max_duration }} seconds), with no forced default{% endif %}.
  - Spoken-line lower bound: first estimate roughly how many seconds it takes to read out this shot's utterances (dialogue + voiceover) (speech rate about {{ speech_rate }} {{ speech_unit }}/second), and among the tiers above take the closest tier that is **not lower than** that number of seconds. This is a one-way lower bound; breathing room for frames / emotion can take a longer tier above it; shots with empty utterances have no such lower bound; if the spoken-line estimate already exceeds the longest {{ max_duration }} seconds, just take the longest tier, and do not cut dialogue.
{% if episode_target_duration %}
  - Episode target: {{ partial("shared/episode_target_duration_rule") }}.
{% endif %}
- **segment_break**: {{ variant("text/drama_script_plan/break_rule", source_kind) }}
- **characters_in_scene** / **scenes** / **props**: from the candidates below, list the assets that actually appear in this shot.
  - Candidate characters: [{{ character_names | join(", ") or "(none yet)" }}]
  - Candidate scenes: [{{ scene_names | join(", ") or "(none yet)" }}]
  - Candidate props: [{{ prop_names | join(", ") or "(none yet)" }}]
  - For assets not among the candidates, write the original text's form of address and list them in `new_assets` (see below); generic extras (e.g. "Old Man A", "several villagers") do not go into characters_in_scene.
- **scene_description**: {{ variant("text/drama_script_plan/scene_rule", source_kind) }}

## Verbatim Content (the source of truth for content; kept as is after finalization, not rewritten again)

- **source_text**: excerpt verbatim the original text passage that corresponds to this shot, as close to the original as possible; better to leave something out than to fabricate (may be left empty if unsure).
- **utterances**: {{ variant("text/drama_script_plan/utterances_rule", source_kind) }}

Each shot should be one independent visual frame that can be completed within the specified duration; avoid arranging multiple actions or frame changes within one shot.

{{ partial("shared/new_assets_rule") }}
{% if instructions %}

{{ partial("shared/additional_instructions") }}
{% endif %}
