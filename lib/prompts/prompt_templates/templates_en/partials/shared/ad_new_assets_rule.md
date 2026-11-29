# New assets (new_assets)

The asset table above lists all registered characters, scenes and props; aliases are in parentheses. For each asset that will appear in the short video, first check it against the names, aliases and descriptions in the table: for those already in the table, reference the registered name directly. For a character / scene / prop that is not in the table and needs a fixed appearance, write a short label where it is referenced, and list one entry for it in `new_assets`; a label listed in `new_assets` can be referenced just like a registered name. List only one entry per label of the same type and name; when there are no new assets, write an empty array `[]`. Products only reference registered product names and are not listed in `new_assets`.

Each entry has `type`, `name` (the label written where it is referenced), `decision` and a one-sentence `reason` (the basis, e.g. "the protagonist from the opening to the end"). `decision` takes one of the following four values:

- `register`: register as a new asset. `description` gives an appearance that can be used directly to generate the asset sheet (for a character, looks and clothing; for a scene, space and furnishings; for a prop, form and material); other labels go in `aliases`; fill in `asset_name` when a registered name more formal than the label is needed.
- `merge`: another label for an already-registered asset (e.g. "big sister" refers to the registered "Xiaomei"). `target` is a registered name of the same type, or the label of another new asset in this batch.
- `derivative`: characters only; another appearance of a registered character (e.g. a change of clothes). `target` is the base's registered name, `asset_name` is the derivative name, and `description` gives only the changes relative to the base.
- `skip`: a person or thing that appears only fleetingly and needs no fixed appearance; described in text only, not registered.

`name` and `asset_name` are each a single name; the derivative relationship is expressed by `target`. Descriptions of registered assets stay as they are; `description` is left empty for `merge` and `skip`.
