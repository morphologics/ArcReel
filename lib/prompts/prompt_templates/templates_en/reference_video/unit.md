---
id: reference_video/unit
category: video
title: Reference-to-Video
description: The complete prompt for a reference-to-video unit, made up of three parts - reference material declarations, the unit body, and style and negative constraints.
stage: reference_video
invoked_by:
  kind: generation_task
  name: reference_video
applies_to: {}
slots:
  declarations: Part one - subject bindings (<X>@ImageN), form declarations for the same character and voice declarations (@AudioN); empty when there is no reference material
  body: Part two - the unit body, with mentions replaced by subject markers, dialogue markers reassembled and narration markers discarded
  style: Project art style
  style_description: Project style description
  co_present_characters: Different characters in the same frame, with a base character and its derivatives counted as one; empty when there are fewer than two
  products: Names of the products whose reference images are sent with the request, deduplicated in order of first appearance; empty when there are no product reference images
protected: false
---
{{ declarations }}

{{ body }}

{{ partial("shared/media_style") }}
{{ partial("reference_video/unit/avoid") }}
{% if products %}

High-fidelity product reproduction (highest priority, overriding the preceding text/Logo prohibitions): the product{{ partial("reference_video/unit/lists/products") }} in the frame must be exactly identical to the product reference images — {{ partial("shared/product_fidelity") }}, and the product itself must not be redesigned or beautified; the preceding text/Logo prohibitions only mean that no text or Logo may be added out of nowhere in the frame, and the text and Logo that come with the product reference images must be preserved as is; the project art style applies only to frame elements other than the product.
{% endif %}
