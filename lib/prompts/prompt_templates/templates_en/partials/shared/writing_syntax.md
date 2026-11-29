---
protected: true
---
The body of each video unit is a piece of **freely written text**; simply write it line by line.

There are only three markers. They are independent of the output language and may appear anywhere in the body:

1. `@[Name]` -- references a registered asset (product / character / scene / prop), meaning it appears in the frame.
   Take the name verbatim from the candidate table; do not invent names outside the table.
   When a character has a **derivative** (another appearance of the same character, written as `base/derivative` in the candidate table), choose one according to the story state of that unit:
   if at this moment the character is wearing it / is in that form, write `@[base/derivative]`; if back to the normal state described in the base's entry in the candidate table, write `@[base]`.
2. `@[CharacterName]{line}` -- this character speaks this line. Inside the braces `{}` is the verbatim line; the character name must be a registered
   character asset name. Whitespace or one colon is allowed between `@[Name]` and `{`; the three forms `@[Li Ming]{…}`, `@[Li Ming] {…}` and
   `@[Li Ming]: {…}` are equivalent. The speaker position may likewise be written `@[base/derivative]{line}` -- the voice still binds to the base, the appearance is taken from the derivative.
3. `{line}` -- off-screen voice (no speaker specified). Braces not immediately preceded by an `@[Name]` take this form.
   This kind of unattributed narration is not sent to the video model; it is handled by TTS / post-production dubbing. Write it in the body as usual; it just does not go into image generation.

A dialogue marker immediately follows the action it belongs to: written at the end of the same line (`@[Li Ming] pushes the door open. @[Li Ming]{I'm here.}`) or on the line right after.
A line may contain several markers. Only the speaker position inside a dialogue marker stays out of the frame's reference images; if a character appears only in speaker positions throughout the text,
it provides only the voice. An `@[Name]` written outside a marker goes into the frame's reference images as usual, regardless of whether the same line has dialogue.

The structural markers do not change with the output language: `@[]` and the braces `{}` are syntax markers recognised by the parser; projects in any language keep these two markers
verbatim, and only the frame description and the dialogue content between the markers are written in the project language.

Hard constraints (any violation rejects the entire output):

- Braces are used only for dialogue and off-screen voice; they must be closed in pairs, not nested, and non-empty;
  **no stray `{` or `}` may appear in the frame description** -- braces not recognised as a dialogue marker go into the frame description as-is.
- The body must have a frame description; it cannot consist only of dialogue and off-screen voice.
- Syntax markers are always half-width: the square brackets of `@[Name]` are closed in pairs and the name is non-empty; dialogue braces are written `{}`, not the full-width braces (U+FF5B U+FF5D).
- Every `@[Name]` must be an asset name registered in the candidate table, and so must the character names of dialogue.
- The frame description does not describe looks / clothing / scene furnishings / color tone and lighting -- static appearance is carried by the reference images;
  generic extras (Old Man A / some villagers) are written directly into the description, without an `@` reference.

Scene references (judged per video unit, not once for the whole output):

- The frame description of each video unit must `@`-reference the scene asset of the place where that unit happens: without a reference the model decides the location freely,
  and adjacent units alternating between indoors and outdoors will each improvise and not match up.
- When the location changes between adjacent units, switch to referencing the scene asset of the new location.
- Consecutive units at the same location **repeat the reference to the same scene asset in each unit**; it cannot be written only once in the first unit.
- Only when the candidate table has no scene asset matching the location, describe the location in text instead; in that case all units at the same location
  keep the same sentence describing the location.

Example (the body of one video unit):

```
@[Li Ming] pushes open the wooden door of @[Tavern] and steps sideways over the threshold. @[Li Ming]{This place is livelier than I expected.}
He walks to the counter, lays @[Longsword] across the countertop, and taps the scabbard twice with his knuckles.
{He knew tonight would not be peaceful.}
```