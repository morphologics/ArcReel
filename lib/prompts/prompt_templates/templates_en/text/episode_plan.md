---
id: text/episode_plan
category: text
title: Episode planning
description: Splits the source text into a number of episodes, giving each a title, an end-of-episode hook and an end anchor; drama additionally gives story beats and a next-episode teaser.
stage: episode_plan
invoked_by:
  kind: agent_tool
  name: plan_episodes
applies_to:
  content_mode: [drama, narration]
  source_kind: [novel, screenplay]
output_schema: lib.episode.episode_planner:DramaPlanDraft
slots:
  content_mode: Content-mode axis value (drama / narration), used to resolve named variant fragments
  source_kind: Source-kind axis value (novel / screenplay), used to resolve named variant fragments
  synopsis: Story synopsis; passed as null when absent
  genre: Genre; passed as null when absent
  unit_noun: Reading-unit measure word (characters / words), following the source language
  target_volume: Target volume per episode, an object with all keys present {units, seconds, units_per_second}; seconds and units_per_second have values only when converted from the per-episode target duration, with the speech rate already formatted as text; passed as null when not set
  max_episodes: Maximum number of episodes to plan in this batch, derived from the text model's output limit
  context_entries: The last few episodes already planned, a list of objects with all keys present {episode, title, hook}, with title null when the title is missing; passed as an empty list when there are none
  instructions: Additional instructions text; passed as null when absent
  progress: Global progress, an object with all keys present {planned_count, remaining_units, window_units}; passed only when there are additional instructions, otherwise null
  window_is_final: Whether this window already contains the end of the full text (when planning an unsplit stretch of source text, whether it already contains the end of that stretch)
  followed_by_episode: An already planned episode immediately follows the end of this window (true when planning an unsplit stretch of source text and this window already contains its end)
  failure: List of reasons the previous round's output failed validation; passed as null in the first round
  window: Body text of this batch's source window
protected: false
---
{{ variant("text/episode_plan/intro", source_kind) }}

# Project information
- Content mode: {{ variant("text/episode_plan/content_mode_label", content_mode) }}
{% if synopsis %}
- Story synopsis: {{ synopsis }}
{% endif %}
{% if genre %}
- Genre: {{ genre }}
{% endif %}
{% if target_volume %}
- Target volume per episode: about {{ target_volume.units }} {{ unit_noun }} ({% if target_volume.seconds %}roughly converted from a per-episode target duration of {{ target_volume.seconds }} seconds and a voiceover speech rate of about {{ target_volume.units_per_second }} {{ unit_noun }}/second; {% endif %}may vary up or down for the sake of plot completeness)
{% else %}
- Target volume per episode: not set; judge it yourself by short-video pacing (complete story arcs take priority)
{% endif %}
{% if max_episodes %}
- Plan at most {{ max_episodes }} episodes in this batch
{% endif %}
{% if context_entries %}

# Story so far, already planned (fixed context, must not be changed; continue planning from it)
{{ partial("text/episode_plan/lists/context_entries") }}
{% endif %}
{% if instructions %}

{{ partial("shared/additional_instructions") }}
{% endif %}
{% if progress %}

# Global progress
- {{ progress.planned_count }} episodes planned
- About {{ progress.remaining_units }} {{ unit_noun }} left unplanned (including this window and subsequent source files)
- This window is the first {{ progress.window_units }} {{ unit_noun }} of that
- If the additional instructions contain global constraints such as a total episode count or alignment with chapters, combine them with the progress and remaining amount above to work out this batch's splitting pace and episode count.
{% endif %}

# Splitting rules
- Each episode gives a title (a catchy short title), a hook (end-of-episode hook note: why the cut falls here, and what suspense it leaves the audience),
  and an end_anchor (a source-text fragment at the end of the episode, 10~30 characters, which must be copied verbatim from the source text below, including punctuation, and occur only once in the whole source text;
  the episode's content = all source text after the end of the previous episode up to the end of this fragment).
{{ variant("text/episode_plan/author_division_rule", source_kind) }}
{{ variant("text/episode_plan/outline_rule", content_mode) }}
- Episodes are arranged in order, and end_anchor positions must strictly increase (ranges contiguous, no overlaps, no gaps).
{% if window_is_final and followed_by_episode %}
- This stretch of source text is immediately followed by an already planned next episode: plan up to the end of this stretch of source text; the last episode's end_anchor takes a fragment at the end of this stretch; leave no tail.
{% elif window_is_final %}
- This stretch of source text already contains the end of the full text: plan up to the end; the last episode's end_anchor takes a fragment at the end of the full text; leave no tail.
{% else %}
- This stretch of source text is only one window of the full text: do not force content at the end of the window whose story arc is incomplete into an episode; leave it for the next batch of planning.
{% endif %}
- If no split point with a complete story arc can be found in this stretch of source text, return an empty episodes list; do not force a cut.
- Output only JSON conforming to the schema; output nothing else.
{% if failure %}

# The previous round's output failed validation; make targeted corrections and output again
{{ partial("text/episode_plan/lists/failure") }}
{% endif %}

{{ variant("text/episode_plan/source_heading", source_kind) }}
---
{{ window }}
---
