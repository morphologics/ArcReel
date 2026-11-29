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
- A few templates mention strings the code itself writes or reads (markers, fixed labels). In `templates/` those
  stay Chinese because the code matches them; here they are translated for reading. They are listed below.

When upstream or the fork changes a template in `templates/`, the copy here goes out of date; compare the two by path.

**Planned (owner 2026-11-29):** a template-language switch in the path resolver (`builtin.py`, today a fixed
`BUILTIN_DIRECTORY`), so the same generation can run from `templates/` or `templates_en/` and the outputs of the two
prompt languages can be compared. Before that, the strings listed below matter: where code writes or matches a
Chinese marker, the English template would not match it. Each one must either stay Chinese here, or the code that
writes / reads it must follow the switch too.

## Strings the code depends on (translated here, Chinese in the live templates)

Checked against the fork's code on 2026-11-29 (paths in `lib/`). "Code writes" = the live prompt contains the Chinese
string whatever the template says; "code reads" = code matches the string in model output or input.

| Translated here as | Live (Chinese) | Code | Templates |
|---|---|---|---|
| `[To be written]` | `【待编写】` | writes: `prompts/prompt_builders_ad.py` `_PENDING_MARK`, put into `units_content` / `shots_content`; the template tells the model to look for it | `text/ad_reference_video_prompt_authoring.md`, `text/ad_storyboard_prompt_authoring.md` |
| `image N` / `Image N` | `图N` | writes: `prompts/reference_image_numbering.py` (`f"图{position + 1}"`), replaces `@[Name]` in the final prompt and labels `Reference_Images` | `partials/shared/image_prompt_writing_guide.md`, `storyboard/grid.md` (slot text) |
| `<X>@ImageN`, `@AudioN` | `<X>@图片N`, `@音频N` | writes: `script/reference_video/prompt_render.py` (subject bindings and voice references of a reference-video unit) | `reference_video/unit.md` (slot text) |
| `portrait composition` / `landscape composition` / `<ratio> composition` | `竖屏构图` / `横屏构图` / `<比例> 构图` | writes: `prompts/prompt_builders_script.py` (the `aspect_ratio_label` slot value) | `text/drama_prompt_authoring.md` and other script templates (slot text) |
| the full-width braces, described in words | `｛｝` | reads: `script/reference_video/draft_validation.py` `_FULLWIDTH_BRACES` rejects them | `partials/shared/writing_syntax.md` |
| `@[Li Ming]: {…}` (ASCII colon) | `@[李明]：{…}` | reads: `script/reference_video/text_parser.py` `_SPEAKER_SEPARATORS = "：:"` accepts both colons | `partials/shared/writing_syntax.md` |
| `base/derivative` | `本体/衍生` | the words are placeholders; code writes derivative names as `base/derivative` (the slash is what counts) | script plan and prompt authoring templates (slot text), `partials/shared/writing_syntax.md` |
| `", "` separator, `(none)`, `(none yet)`, `(not provided; …)` fallbacks | `、`, `（无）`, `（暂无）`, `（未提供，…）` | none: quoted text inside `{{ … }}`, the only template-code differences from `templates/` | `partials/shared/lists/asset_registry_blocks.md`, `text/ad_reference_video_prompt_authoring.md`, `text/ad_reference_video_script.md`, `text/ad_storyboard_prompt_authoring.md`, `text/ad_storyboard_script.md`, `text/drama_script_plan.md` |

Labels that appear only in prompt wording (no code reads them): `Violations:` / `Current content:` (draft repair),
`Genre` / `Theme` / `World setting`, `Style` / `Description` / `Aspect ratio`, `Title:`, `yes` / `no` for scene breaks,
`Cell N` (grid cells, cut back by position), the `E{episode}S{two-digit number}` placeholder (the id format itself is
checked by code).

Translation choices worth a second look (Chinese → English): 剧情演绎 → "Dramatization"; 文字字幕 → "text
subtitles"; 门控 → "gating"; 卡点留悬 → "on-the-beat cliffhanger"; 投流款 → "paid-traffic products"; 促单收尾块 →
"conversion closing block"; 标准带货位 → "standard product-selling slot"; 正侧 → "profile" (90° side view); 画内音 /
画外音 → "in-frame sound (diegetic sound)" / "off-screen voice". Exclusion fragments such as `出镜人物、` became
lowercase with a trailing `, ` because they are joined straight after `Avoid: `. The screenplay symbol △ is kept.
