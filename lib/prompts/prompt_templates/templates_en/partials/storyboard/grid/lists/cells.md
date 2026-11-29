{% for cell in transitions %}
Cell {{ cell.index }} (row{{ cell.row }} col{{ cell.col }}) — {{ cell.from_id }}→{{ cell.to_id }} transition:
  {{ cell.action }}, transitioning to {{ cell.description }}
{% endfor %}
{% for cell in placeholders %}
Cell {{ cell.index }} (row{{ cell.row }} col{{ cell.col }}) — empty placeholder: plain gray background, no content at all
{% endfor %}