# Cloning

## For the tools table

| Tool | |
|---|---|
| `ma3_clone` | Give fixtures the same programming as others, in groups, worlds, presets and cues. Needs the setup permission. |

## What the operator should know

- Example: "The 8 new spots 301 Thru 308 should do everything that 101 Thru 108 do." The agent shows with `dry_run` who gets what from whom, and how many values are added, replaced, removed or kept in each group, preset and cue.
- Fixtures are paired in the order written, and the ones of a group in the order in which they were selected for it. With fewer sources than targets it starts again with the first source. More sources than targets, and fixtures that are in both, are refused.
- What the target has already stays (`MergeLowPriority`). `MergeHighPriority` and `Overwrite` need `override=True`. Overwrite also takes the target out of the cues, presets and groups that the source is not in.
- With a scope, MA3 also clones in the presets and groups that those cues use. The answer marks them with `along`. `no_dependencies` leaves them alone.
- When this would change a running cue, or a preset that is in use on stage, it stops unless `allow_live=True`.
- Before the clone the show is saved under its own name. MA3 keeps the earlier file in its backups.
- `ma3_undo_change` takes a clone back with one Oops, so it only works while the clone is the last thing that was done at the station of the agent. Even a selection after it is too much. Then the way back is the saved show file, and the answer names it.
- If somebody else changed the same objects in the meantime, the undo stops: Oops would take that back as well.
- Other fixture types: MA3 converts the values. The answer lists the attributes that the target does not have, and the numbers are estimates.
- Whole fixtures only, no single cells. Cells come along with their fixture. The sequence "MCP Backup" is never cloned into. Layouts, macros and other data pools are not touched.
- After a clone, cues have to be read again before they are edited.
- On the demo show, one fixture into everything took 2 to 3 seconds to plan and 7 to do. Large shows take longer.

## Measured on onPC 2.5.1

- `SaveShow /NoConfirmation` takes the option for a name: it saves a new show "NoConfirmation" and goes on working in that. `SaveShow "name" /NoConfirmation` with the name of the open show is right. After that `NeedShowSave()` is false. It is no step for Oops.
- `Clone Fixture 1 + 2 At Fixture 5 + 6 If <scope> /MergeLowPriority /NoConfirmation` pairs in the order written. Fewer sources are repeated in turn, sources that are left over are ignored, and overlaps are accepted.
- `If` takes `Group`, `World`, `Preset 4`, `Preset 4.1` and `Sequence`, also with `Thru` and `+`. `If Sequence 1 Cue 2 Thru 3` works alone. In `If Group 160 + World 40 + Sequence 910 Cue 1 + Sequence 912` MA3 took all cues of sequence 910, so cues get a command of their own. A scope that does not exist answers OK and changes nothing.
- MergeLowPriority is the default. It looks at each part and preset by itself: when the target has the absolute or the relative value of a channel there, neither is written. If it has the channel in another part, both stay, and the higher part counts.
- MergeHighPriority replaces the absolute and the relative value separately. Overwrite makes the target like the source and removes it where the source has nothing.
- Presets and groups that the values and recipes use are cloned along, in the same mode. With `/NoDependencies` a value keeps its link only if the target is in the preset already or the preset is Global or Universal. Otherwise it becomes a plain value.
- Global and Universal presets stay as they are between fixtures of the same type, also where they have selective rows.
- `SelectionData` of a group is sorted by the patch. `grid.x` has the order of the selection. A clone gets the grid position of its source.
- One Oops takes back a whole undo group with clones exactly. `CmdObj()` has a child "Undos" with the steps, the newest last. Its name is the label from `CreateUndo`, and Oops removes it from the list.
- Cloning cues with the absolute value in one part and the relative one in another did not stop playback (36 clones), unlike copying such a cue.
- Clone writes into a running cue at once, visible 1 to 2 frames later. It does not touch programmers or the selection.
- MA3 fills in `Color1` and the like of values from Universal presets whenever it wants, for the source as well.
