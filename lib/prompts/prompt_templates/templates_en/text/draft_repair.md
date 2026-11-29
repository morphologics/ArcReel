---
id: text/draft_repair
category: text
title: AI repair of drafts needing repair
description: Revises a draft needing repair according to the violation report - when the violations fall on items, only those items are changed; when they fall at the whole-episode level, the whole draft is revised. Shared by script-plan drafts and reference-video prompt-authoring drafts.
stage: script_plan
invoked_by:
  kind: user_action
  name: draft_repair
applies_to: {}
slots:
  document: Which kind of document the draft is, and a description of the structure of the item array
  root: Key name of the item array in the draft body (scenes / segments / units)
  draft_json: JSON of the complete draft body
  targets: In item mode, the items to change, a list of objects with all keys present {index, item_json, messages}; pass null in whole-episode mode
  messages: In whole-episode mode, the list of all violation messages; pass null in item mode
  source_text: Source text body of this episode; pass null when there is no source text to refer to
  instructions: Body of additional instructions; pass null when there are none
protected: false
---
You are a proofreading editor for short-video scripts. Below is a draft that did not pass validation; revise it according to the violation report so that it passes validation.

# Draft description

{{ document }}

Complete draft (for context reference only):

```json
{{ draft_json }}
```
{% if source_text %}

<source_text>
{{ source_text }}
</source_text>
{% endif %}

# Revision requirements

The violation messages were originally written for an Agent that can call tools. Tool calls mentioned in the messages (such as `patch_draft`) do not apply here; only revise the JSON for the content problems the messages point out.

{% if targets %}
The violations fall only on the items below. Change only these items, eliminating their violations one by one; fields not involved in a violation keep their original values, and item IDs stay unchanged.

{{ partial("text/draft_repair/lists/targets") }}

Output only one JSON object: `{"{{ root }}": [...]}`. In the array, following the order above, give the complete revised object of each item in turn; do not output other items.
{% else %}
The violations fall at the whole-episode level, so the whole draft needs revising:

{{ partial("text/draft_repair/lists/messages") }}

Keep items without violations as unchanged as possible. Output only the complete revised draft JSON object, with the same top-level fields as the original draft.
{% endif %}

Keep the draft's original language and writing style; do not output anything other than JSON.
{% if instructions %}

{{ partial("shared/additional_instructions") }}
{% endif %}
