---
id: storyboard/video
category: video
title: Storyboard video
description: The complete prompt for storyboard-to-video, made up of the video body and negative constraints.
stage: storyboard_video
invoked_by:
  kind: generation_task
  name: video
applies_to: {}
slots:
  body: The serialized or plain-text video body, including the voicing declaration derived per gating
protected: false
idempotent: true
---
{{ body }}

{{ partial("storyboard/video/avoid") }}
