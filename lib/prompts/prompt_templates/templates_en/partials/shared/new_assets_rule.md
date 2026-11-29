# New assets in this episode (new_assets)

The asset table above lists all registered assets, with aliases in parentheses. For assets that appear in this episode's source text, first identify them against the names, aliases and descriptions in the table: if you recognize one, reference its registered name directly. For a character / scene / prop you cannot recognize, write the source text's name for it at the reference point, and list an entry for it in `new_assets`; a name listed in `new_assets` can be referenced just like a registered name. List only one entry per name of the same type, and write an empty array `[]` when there are no new assets.

Each entry gives `type`, `name` (the name written at the reference point), `decision` and a one-sentence `reason` (the basis, e.g. "first appears in paragraph 3, has dialogue"). `decision` takes one of these four values:

- `register`: register as a new asset. `description` describes the appearance based on the source text (for a character, looks and clothing; for a scene, the space and furnishings; for a prop, form and material); other names for it in the source text go into `aliases`; fill in `asset_name` when a registered name more formal than the name used is needed.
- `merge`: another name for an already registered asset (e.g. "the General" refers to the registered "Pei Yu"). `target` takes a registered name of the same type, or the name of another new asset in this batch; once confirmed, the name is recorded as an alias of that asset.
- `derivative`: characters only; another appearance of a registered character (e.g. as a youth, a change of outfit). `target` takes the base character's registered name, `asset_name` takes the derivative name (e.g. "Youth"), and `description` describes only the changes relative to the base character.
- `skip`: a person or thing that appears once and needs no fixed appearance; described in text only, and not registered once confirmed.

`name` and `asset_name` are each a single name; the derivative relationship is expressed by `target`. Descriptions of registered assets stay as they are; leave `description` empty for `merge` and `skip`.