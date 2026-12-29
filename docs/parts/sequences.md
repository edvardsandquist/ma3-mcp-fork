# Sequences and the order of cues

## For the table of tools in README.md

| Tool | |
|---|---|
| `ma3_move_cues` | Move cues to another place, or give them new numbers ("1 Thru" in steps of 5). |
| `ma3_copy_cues` | Copy cues, also into another sequence. |
| `ma3_create_sequence` | An empty sequence, or a copy of another one. |
| `ma3_set_sequence` | Name and settings: tracking, wrap around, priority, restart mode, speed master ... |
| `ma3_delete_sequence` | Delete a sequence. A complete copy stays. |

## What the operator should know

- All of this works in the mode "program", and `ma3_undo_change` takes it back.
- Moving and copying change what tracks into the cues behind the old and the new place. `tracks_into` says how many cues
  look different then. Renumbering in the same order changes no look, so it also works while the sequence is running.
- Nothing is moved to a number that is taken. MA3 itself would push the other cue to a new number without a word.
- `ma3_copy_cues` only replaces cues with `override=True`. The old ones move to the sequence "MCP Backup".
- Macros and commands in cues that name a cue number are not changed. The answer lists them (`named_in_commands`), but only
  those that are written out like `Goto Cue 5 Sequence 1`. The same goes for a tracking distance with a cue number.
- A running sequence stops the tools when the stage would change now, or another cue would become the next one. With
  `allow_live=True` it can be done anyway. Only the running cue itself can never be taken away.
- After a move, older changes of that cue cannot be undone any more until the move is undone, because the number may belong
  to another cue. Even `override=True` does not change that.
- A deleted sequence stays as "MCP Backup of ..." at a number from 9900 to 9999. Delete old ones when these are full.
- The undo of a deleted sequence brings back cues, settings, name and executors, but the executors have the default size,
  buttons and faders, and a sequence that was running is off. It does not bring back that another sequence had the same cues, or what else pointed to the sequence. Oops at
  the console does, as long as it was the last step.
- `ma3_set_sequence` only takes settings from a list. Left out: appearance and color, tags, input and output filter, cue zero
  mode, the action and the default times. Cues cannot be moved to another sequence: copy and delete them.

## Measured on onPC 2.5.1

- `Move Sequence 1 Cue 2 At Sequence 1 Cue 5 /NoConfirmation` keeps everything: values, links, parts, times, trigger, note,
  command, release, tracking break. The cue stays the same object. MA3 writes nothing into other cues, whatever the store
  settings of the user are. It is one step for Oops, and safe for cues whose absolute and relative values are in different
  parts. It works the same into another sequence and back.
- When the new number is taken, `Move` answers OK and pushes the cue that is there to the next thousandth (3 to 3.001).
- A cue that does not exist: "Illegal source list".
- When the running cue moves, the sequence stays in it, with its new number. The output follows the new tracking at once.
- While the demo sequence was running in cue 3, `GetRTChannel().info.cue_part` named cue 5 for the color of fixtures 21 to 23, and
  cue 1 when cue 3 had moved to 0.5. So the console seems to name the next cue with a color there. Move in Black would explain
  that, but this was not looked into. The check for changes on stage does not know about it.
- Setting the property `No` is worse: with a taken number it opens a window, or leaves two cues with the same number.
- A tracking distance with a plain cue number keeps this number.
- Sequences that have the same cues (`Assign Sequence 1 At Sequence 2`) also have the moved ones.
- `Store Sequence 7` creates cue 1 with the active values of the programmer. `DataPool().Sequences:Create(7, "Sequence", undo)`
  creates an empty sequence, and Oops takes it back.
- `Copy Sequence 1 At Sequence 7 /NoConfirmation` copies all cues and settings exactly and does no harm to split cues, unlike
  the copy of a single cue. The name gets "#2". A name that exists gets that with `Set ... Property "Name"` too.
- `Delete Sequence 7 /NoConfirmation` also deletes a running one, and its executors disappear. Oops brings all of it back.
- An executor that is two rows high has a second child of the page, of the class "Proxy" (302 for 202). It goes along when the
  sequence is deleted. `Assign Sequence 2 At Page 1.202` creates an executor in the default size, without it.
- `h:GetReferences()` of a sequence lists its executors, sequences with the same cues, and outputs (class "Output") while it
  runs.
- `Set Sequence 1 Property "WrapAround" "No"` and the other settings: they read back as they are typed. Masters are called
  "Speed1" to "Speed15", "Playback1", "BPM" (tried as speed master) and "None". For "Speed 1", "1" or "Master 3.1" MA3
  answers OK and changes nothing, and also for "Speed16", which does not exist.
- An appearance can be set by its number but reads back as a handle, not by its name. `Tags`: "Illegal value". A locked
  sequence: "Object locked".
