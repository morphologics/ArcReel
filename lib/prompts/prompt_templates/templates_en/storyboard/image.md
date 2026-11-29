---
id: storyboard/image
category: storyboard
title: Storyboard Image
description: The complete prompt for a storyboard image, made up of the style, the reference image declarations and the shot's frame content.
stage: storyboard_image
invoked_by:
  kind: generation_task
  name: storyboard
applies_to: {}
slots:
  style: Project art style
  style_description: Project style description
  reference_images: Serialized reference image type declarations; empty when there are no reference images
  structured_body: Serialized Scene and Composition; empty in the plain-text form
  text_body: Plain-text body; empty in the structured form
protected: false
idempotent: true
---
{{ partial("shared/media_style") }}
{% if reference_images %}
{{ partial("storyboard/image/references") }}
{% endif %}
{% if text_body %}

{{ text_body }}

{% else %}
{{ structured_body }}
{% endif %}
{{ partial("storyboard/image/avoid") }}