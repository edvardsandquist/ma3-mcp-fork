# Recipes, phasers and MAtricks

## Rows for the tools table

| Tool | |
|---|---|
| `ma3_get_recipes` | The recipe lines of a cue or a preset: group, preset, and how the values are spread |
| `ma3_set_recipe` | Add a recipe line to a cue or change one: phase, speed, delay, fade, wings, blocks, groups, MAtricks |
| `ma3_delete_recipe` | Delete a recipe line and the values that it makes |
| `ma3_store_phaser` | Store an effect as a new universal phaser preset |
| `ma3_list_matricks` | List the MAtricks in the pool |

## What the operator should know

- An effect that the agent builds is an ordinary recipe: open the recipe editor of the cue and change it by hand. The next
  edit of the agent stops then, because the cue changed since it was read.
- The agent changes the line in a copy of the cue in the sequence "MCP Backup" first. The cue itself changes in one step, and
  only when the recipe makes values. The copy is deleted afterwards.
- `ma3_undo_change` puts back the lines and their values together.
- A new line takes the place of values that were stored in the cue without a recipe, and the answer says how many. Deleting the
  line does not bring them back, `ma3_undo_change` does. The same can happen to values stored over another line of the cue.
- Phaser presets are only ever new, and always universal. `ma3_undo_change` deletes one, and stops when a cue uses it. When the
  pool has a preset with that name already, MA3 adds "#2".
- One Oops at the station of the agent takes back one edit of a recipe.
- Not possible yet: to change the lines inside a preset, to make MAtricks in the pool, to set the filter of a line, and
  `cue_only` for recipes: later cues follow the change, "tracks_into" names them.

## Measured on onPC 2.5.1

- A recipe line is a child of a cue part, class `StandardRecipe`, with the address `Sequence 2 Cue 1 Part 0.1`. It has no
  `No`, only an `Index`. `Store <address>` makes one. A number beyond the end makes the next one.
- That store takes active values of the programmer into the line ("Int. Preset 1"). So it is sent in Preview with an empty one.
- `Assign Group 2 At <line>`, `Assign Preset 21.2 At <line>` and `Assign MAtricks 5 At <line>` fill a line.
  `Set <line> Property "Selection" "Group 3"` and the same with `Values` answer OK and EMPTY the field. An `Assign` of something
  that does not exist answers OK and does nothing.
- MA3 cooks by itself after every change of a line. The values have `mask_cooked` 511. A later line wins over an earlier one.
- Values that were stored by hand hide those of a line until `Cook ... /Merge` is sent. That replaces them, under every line.
- `EmptyLastCooking` is Yes on a line that makes nothing. `FailedCookedPart` names the reason.
- What a line in one part cooks goes out of the other parts of the cue. It does not come back when that line goes away, only
  after `Cook Sequence N Cue M /Merge`. `Cook ... Part 0` gives the values to part 0 instead.
- `Copy` of a part drops its cooked values when a later part of the target cooks the same ones at that moment, also when that
  part is replaced or deleted right after. So copy the later part first, or everything twice. Values by hand are not dropped.
- Deleting a preset empties the lines that use it, and their values go. `preset:GetReferences()` lists the parts and lines.
- Fields: `PhaseFromX`, `PhaseToX`, `SpeedFromX`, `XWings`, `XGroup`, `XBlock`, `XWidth`, `XShift` ... "None" clears one. Speed is
  set in BPM, its Edit text is in Hz. The raw value of `XShift` -1 is 4294967295, its Edit text is right. What a line only has
  from its MAtricks is in <> in the Display role.
- `Copy ... Part 0 At ... Part 0` with "Content" and "Overwrite" takes the recipe lines along, with all fields and values, and
  replaces those of the target. So a backup and an undo keep them.
- `SetProgPhaser(channel, {speed=0.25, phase=90, measure=100, {absolute=0, trans=100, width=100}, {absolute=80, ...}})` makes a
  phaser, also without a selection. Speed is in Hz. With `measure=100` the whole phaser takes one beat, without it every step does.
  `Store Preset 21.40 /Universal` keeps one set of values for all fixtures. When several fixtures have
  the phaser, it keeps the phase of the last one.
- A higher phase runs later (`normed_phaser_time` in `GetRTChannel(...).info`). `XWings` 2 with a phase from 360 to 0 runs from the
  center out. The phase follows the selection grid of the group: every row of the grid starts again, shifted by its place.
- A store makes the programmer values inactive, so a second `Store Preset` right after it makes an empty preset.
- A universal preset works in a recipe for other fixture types too, a selective one does not.
- An option of `Store Preset` that MA3 does not know can become the name of the preset, without an error.
- The phaser presets 21.2 and so on of the demo show hold no values. They have a `PhaserRecipe` as a child, which is only cooked
  where the preset is used.
