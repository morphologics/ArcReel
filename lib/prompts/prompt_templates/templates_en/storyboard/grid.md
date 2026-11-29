---
id: storyboard/grid
category: storyboard
title: Combined Grid Image
description: Prompt that draws a group of shots into one combined grid image following the first/last-frame chain; after generation it is cut back into the individual shots by cell.
stage: grid
invoked_by:
  kind: generation_task
  name: grid
applies_to: {}
slots:
  reference_images: Reference image type declarations, numbered "Image N" by the order of the reference images sent with the request; empty when there are no reference images
  rows: Number of grid rows
  cols: Number of grid columns
  cell_count: Total number of cells
  grid_aspect_ratio: Aspect ratio of the whole combined image
  panel_aspect_ratio: Aspect ratio of a single cell, computed from the whole-image ratio and the row and column counts
  last_chain_cell: Index of the last cell in the frame chain; 0 when there is only the opening cell, in which case the transition-frame line is not rendered
  opening: The opening shot for cell 0 (scene_id, description)
  transitions: List of transition cells (index, row, col, from_id, to_id, action, description)
  placeholders: List of empty placeholder cells (index, row, col)
  style: Project art style
  style_description: Project style description
protected: false
---
{% if reference_images %}
Reference_Images: {{ reference_images }}

{% endif %}
You are a professional storyboard artist. Strictly following a {{ rows }}×{{ cols }} grid layout, generate one combined image containing exactly {{ cell_count }} equally sized cells.

[Layout Requirements]
- Exactly {{ rows }} rows and {{ cols }} columns, {{ cell_count }} cells in total, reading order: left to right, top to bottom
- Overall image aspect ratio: {{ grid_aspect_ratio }}
- Aspect ratio of each cell: {{ panel_aspect_ratio }}, with all cells exactly the same size
- No borders, no gaps and no blank space between cells, packed tightly
- Do not merge cells, do not omit cells, do not misalign cells
- All cells keep consistent character appearance, lighting and color style

[Frame Chain Rhythm]
This grid uses a first/last-frame chain structure:
- Cell 0 is the opening frame of the first scene
{% if last_chain_cell %}
- Cells 1~{{ last_chain_cell }} are transition frames between adjacent scenes (the end of the previous scene = the start of the next scene)
{% endif %}
- Adjacent cells should show natural visual transitions and continuity of action

[Content of Each Cell]
Cell 0 (row1 col1) — {{ opening.scene_id }} opening:
  {{ opening.description }}
{{ partial("storyboard/grid/lists/cells") }}

{{ partial("shared/media_style") }}

{{ partial("storyboard/grid/avoid") }}
