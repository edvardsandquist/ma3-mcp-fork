# Groups and presets

## Rows for the table of tools

| Tool | |
|---|---|
| `ma3_store_group` | Create a group, or add, replace or remove fixtures. Keeps their order |
| `ma3_store_preset` | Create a preset, or change its values, in Preview. Lists the cues that follow it |
| `ma3_label_object` | Name and color of a group or a preset |
| `ma3_copy_object` | Copy a group or a preset |
| `ma3_delete_object` | Take a group or a preset out of its place, after telling what uses it. Can be undone with all links |

All of them work in the mode "program", have `dry_run`, and can be undone with `ma3_undo_change`.

## What the operator should know

- **Every cue follows a changed preset.** The answer lists these cues (`used_in`). The tools stop when such values are on
  stage or in a programmer now, unless `allow_live=True`. A group counts too, when a recipe on stage uses it or when it is a
  group master.
- **Nothing is deleted for good.** A deleted group or preset is moved to a free slot from 9001 on in the same pool and is
  called `MCP Backup ...`. Cues, recipes and executors follow it there, so nothing on stage changes, and an undo brings it
  back with all links. Before a change, the old content is copied to such a slot. These objects stay until you delete them
  at the console. After that, the change that they belong to cannot be undone any more. Do not delete one that cues still
  use: MA3 then empties the recipes that use it.
- A preset with selective values that cues use cannot become Global or Universal here (code `scope`). In MA3 these cues would
  keep the old values for most fixtures. The other way round works.
- An undo puts back content, name and appearance. It stops when somebody changed the object since, unless `override=True`.
- MA3 gives pool objects no color, only appearances. For a new color the tool makes the appearance `MCP #FF8000`, from
  number 9001 on, and uses it again the next time. An undo leaves the appearance in its pool.
- With `merge`, a fixture that is in the group already moves to the end. MA3 does it so. For another order use `overwrite`.
- Preset pools 1 to 9 only take their own attributes. The tool says what was left out (`not_stored`), and refuses when nothing
  would be left.
- Presets that are made by a recipe are not changed. MAtricks of a group are not shown.

## Measured on onPC 2.5.1

- `Store Group` and `Store Preset` out of Preview reach the real pools.
- `SelectionData` of a group is sorted by the patch, **not** by the order of the group. The order is only in `grid.x` (then y
  and z). `SelectionNext` on a group with a grid also goes by the patch.
- `Store Group N /Merge` appends at the next free x and moves fixtures that were in it to the end. `/Remove` leaves gaps in x.
  With nothing selected MA3 answers OK and makes an empty group.
- `GetPresetData(preset)`: `pm` is 1 for a selective value, 2 for global, 3 for universal. Global and universal values are
  kept in the channel of one fixture that stands for the others.
- `Store Preset /Universal` with different values for the fixtures keeps one of them without a word. `/Global` keeps the
  others as selective values.
- A preset pool with an input filter leaves other attributes out without a word. When nothing fits, MA3 answers OK and makes an
  empty preset. The pool of an attribute is the number of the parent of its `Feature`.
- `Delete Preset`: cues keep their numbers and lose the link; recipes lose their values. Oops brings back the preset and the
  links. A copy to the same number, storing it again, or an import with the same GUID do not bring the links back.
- `Move Preset A At Preset B` and `Move Group` keep all links in cues and recipes, also back again. So "delete" is a move here.
- `Copy ... /Overwrite` and `Store ... /Overwrite` keep the object, so the links stay. **The cues follow later**: the preset has
  its new values at once, `GetPresetData` of the cue for more than 5 frames (up to 0.2 s) still the old ones.
- A cue value that was linked while the preset was Selective only follows a value of its own fixture. When the preset becomes
  Global or Universal (`Store` or `Copy`), only the fixture that holds the value follows; the others keep the old value and the
  link. All other changes of the scope work, and so does the way back. Nothing in the data of the cue shows how it was linked.
- `Copy` without `/Overwrite` but with `/NoConfirmation` also overwrites. It takes name, appearance and note along; a source
  without them wipes those of the target.
- `handle:GetReferences()` lists what uses a preset or a group: `Part`, `StandardRecipe`, `Preset`, `Executor`.
- A name that another object of the pool has becomes `Name#2`. `Set ... Property "Name" ""` gives back the default name.
- `Set Group 1 Property "Appearance" "3"` takes a number or a name; `""` takes it away. An appearance gets its color with
  `Property "BackRGBA" "00FF80FF"`.
- A locked object answers "Object locked" to Set and Delete.
- A group on an executor has the `Mode` "Positive" and is a group master.
