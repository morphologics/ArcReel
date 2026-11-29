# English prompt templates (reference only)

English copies of every prompt template in `../templates/`, at the same paths (owner 2026-11-29: "to better
understand the prompt structure and composition … fully translate all the prompt templates … into passive english
versions stored in templates_en").

**Passive:** nothing here is loaded. The template registry reads `templates/` alone (`builtin.py`
`BUILTIN_DIRECTORY`), so these files never reach a model and editing them changes nothing in the studio.

How they were made:

- Templates already in English in `templates/` (the style templates since 2026-11-17, some partials) are copied as they
  are.
- The Chinese ones are translated faithfully: same rules, order and emphasis, nothing added or dropped. Only the
  human-language text changed. Template code is identical to the original: every `{{ … }}` and `{% … %}` tag,
  `partial(...)` paths, front-matter keys, ids, slot names, JSON keys and `@[Name]` syntax. This was checked file by
  file against the source.
- Strings the code itself writes into the prompt or matches stay **Chinese** here too (owner 2026-11-29: "safest to
  leave the replacement tokens as Chinese to avoid upstream merge complexity"): an English template then works with the
  code exactly as upstream has it, and the language switch below needs no code change. They are listed below.

When upstream or the fork changes a template in `templates/`, the copy here goes out of date; compare the two by path.

**Planned (owner 2026-11-29):** a template-language switch in the path resolver (`builtin.py`, today a fixed
`BUILTIN_DIRECTORY`), so the same generation can run from `templates/` or `templates_en/` and the outputs of the two
prompt languages can be compared. The code is not changed for it: the strings it writes or matches stay Chinese in
both folders (below).

## Strings kept in Chinese (the code writes or reads them)

Checked against the fork's code on 2026-11-29 (paths in `lib/`). "Writes" = the live prompt contains the string
whatever the template says; "reads" = code matches it in model output.

| Kept as | Meaning | Code | Templates |
|---|---|---|---|
| `【待编写】` | "to be written": the shots / units the model must write | writes: `prompts/prompt_builders_ad.py` `_PENDING_MARK`, into `units_content` / `shots_content` | `text/ad_reference_video_prompt_authoring.md`, `text/ad_storyboard_prompt_authoring.md` |
| `图N` | "image N": a reference picture's number, replacing `@[Name]` in the final prompt and labelling `Reference_Images` | writes: `prompts/reference_image_numbering.py` (`f"图{position + 1}"`) | `partials/shared/image_prompt_writing_guide.md`, `storyboard/grid.md` (slot text) |
| `<X>@图片N`, `@音频N` | "@imageN", "@audioN": subject bindings and voice references of a reference-video unit | writes: `script/reference_video/prompt_render.py` | `reference_video/unit.md` (slot text) |
| `竖屏构图` / `横屏构图` / `"<比例> 构图"` | "portrait / landscape / <ratio> composition": the `aspect_ratio_label` value | writes: `prompts/prompt_builders_script.py` | `text/drama_prompt_authoring.md` (slot text) |
| `｛｝` | full-width braces, which the rule forbids | reads: `script/reference_video/draft_validation.py` `_FULLWIDTH_BRACES` rejects them | `partials/shared/writing_syntax.md` |

Translated, because the code does not depend on the wording:

- `@[Li Ming]: {…}` (ASCII colon; was `@[李明]：{…}`): `script/reference_video/text_parser.py`
  `_SPEAKER_SEPARATORS = "：:"` accepts both colons.
- `base/derivative` (was `本体/衍生`): placeholder words; code writes derivative names with the slash.
- Quoted fallback text inside `{{ … }}`: `", "` (was `、`), `(none)`, `(none yet)`, `(not provided; …)`; the only
  template-code differences from `templates/`, in `partials/shared/lists/asset_registry_blocks.md`,
  `text/ad_reference_video_prompt_authoring.md`, `text/ad_reference_video_script.md`,
  `text/ad_storyboard_prompt_authoring.md`, `text/ad_storyboard_script.md`, `text/drama_script_plan.md`.

Labels that appear only in prompt wording (no code reads them): `Violations:` / `Current content:` (draft repair),
`Genre` / `Theme` / `World setting`, `Style` / `Description` / `Aspect ratio`, `Title:`, `yes` / `no` for scene breaks,
`Cell N` (grid cells, cut back by position), the `E{episode}S{two-digit number}` placeholder (the id format itself is
checked by code).

Translation choices worth a second look (Chinese → English): 剧情演绎 → "Dramatization"; 文字字幕 → "text
subtitles"; 门控 → "gating"; 卡点留悬 → "on-the-beat cliffhanger"; 投流款 → "paid-traffic products"; 促单收尾块 →
"conversion closing block"; 标准带货位 → "standard product-selling slot"; 正侧 → "profile" (90° side view); 画内音 /
画外音 → "in-frame sound (diegetic sound)" / "off-screen voice". Exclusion fragments such as `出镜人物、` became
lowercase with a trailing `, ` because they are joined straight after `Avoid: `. The screenplay symbol △ is kept.
