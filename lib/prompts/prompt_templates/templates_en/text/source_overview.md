---
id: text/source_overview
category: text
title: Source overview
description: Distills a project overview (story synopsis, genre, theme, world setting and source language) from the project's source text, for use by the prompts of all later generation steps.
stage: source_overview
invoked_by:
  kind: user_action
  name: source_overview
applies_to:
  source_kind:
  - novel
  - screenplay
output_schema: lib.project.project_manager:ProjectOverview
slots:
  source_kind: Source kind
  target_language: Output language, taken from the project's source language, defaulting to Chinese
  source_content: Body text concatenating all source texts in the project's source directory
protected: false
---
{{ variant("text/source_overview/task", source_kind) }}

**Output language**: All string values must use {{ target_language }}; JSON key names / enum values stay in English.

{{ source_content }}
