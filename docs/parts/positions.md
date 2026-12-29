# Fixture positions in 3D

## Rows for the README

| Tool | |
| --- | --- |
| `ma3_get_positions` | Where fixtures are in the 3D space and how they are turned, what they are in, and which have no position yet |
| `ma3_set_positions` | Moves or turns fixtures, to a value or by an amount |
| `ma3_arrange_fixtures` | Places fixtures in a line, a grid, a circle or an arc |

## What the operator should know

- Mode "program" is enough. One call is one step for Oops, and `ma3_undo_change` takes it back.
  After an `ma3_look`, the first `Oops` seems to take back a step of the look instead: use `ma3_undo_change` then.
- Moving a fixture changes the picture in 3D, not the light. The exception are fixtures that are aimed by XYZ values or a
  MArker at that moment: MA3 works out their pan and tilt from the position in the patch, so the real ones turn. The tools
  stop then, also for an undo, unless the agent passes `allow_live=True`.
- Cues and presets with XYZ values aim from the new position when they are played later. Cues and presets with pan and tilt
  stay as they are, so in the 3D view they hit another place than before.
- Fixtures in a grouping fixture (a truss, a wall) have positions relative to it. `on_stage` tells where they really are.
- Only fixtures with an ID can be moved. Grouping fixtures, trusses and scenery have none in most shows. Give a grouping
  fixture a FID to let the agent move it with everything in it.
- Multipatch fixtures have positions of their own, which these tools neither read nor move. They say so when there are some.
- The camera of `ma3_look` adds up the positions of grouping fixtures, but not their rotation. In a grouping fixture that is
  turned, fixtures can be outside of the picture.
- MArkers are guarded in the same way (moving one stops when fixtures point at it), but this was never tried on a console:
  the demo show has none.

## Measured on onPC 2.5.1.0

- `PosX`, `PosY`, `PosZ` of a fixture are meters with three decimals: x to the right as the audience sees it, y to the back, z
  up. `RotX`, `RotY`, `RotZ` are degrees. MA3 turns around x first, then y, then z, all three around the fixed axes of the
  stage (worked out from `RotDirect`). Without rotation a fixture hangs and points straight down.
  `RotX` above 0 turns the beam to the back, below 0 to the audience, `RotY` above 0 to the left as the audience sees it.
- MA3 keeps a rotation as a quaternion and works out the three angles from it, with `RotY` from -90 to 90. `RotY` 125 on a
  fixture without rotation reads 180, 55, 0, and at 90 `RotX` and `RotZ` get mixed up. So setting the angles one after the
  other and comparing each of them fails. `Set Fixture 1 Property "RotDirect" "0.5,0.5,0.5,0.5"` (x, y, z, w) sets all at once, reads
  back the same six decimals, and `Oops` takes it back. The tools send, compare and undo rotations like this.
- `"1e-05"` for a position is read as 1, `"2m"` as 2. A text without a number changes nothing, and the answer is OK. There is no
  limit for positions.
- Inside one undo group 1,230 `Set` commands take 0.2 seconds, and one `Oops` takes all of them back. The tool with all of its
  checks needs about 1 second for 176 fixtures.
- With XYZ values active, `Pan` and `Tilt` have no source any more, and the beams stay on their point when the fixture is
  moved in the patch: MA3 works out pan and tilt anew. Without them only the feedback of the XYZ channels changes. The DMX levels
  could not be compared, because this onPC gets no universe (`GRANTED` is No, `GetDMXUniverse` returns nil).
- A cell has no position: `Get("PosX")` returns no value, and `Set` answers "Illegal property".
- What is in a grouping fixture is moved and turned together with it. Its position is relative to it.
- `Handle:ToAddr()` of a fixture without an ID is wrong by one: for "LED Backwall" it says `Stage 1.2.39`, which is the next
  one, "Stage and Set". `Stage 1.2.38` is right, and `Set` with the wrong address changes the wrong object with an OK.
- A fixture alone cannot be locked. When the list of fixtures in the patch is locked, `IsLocked()` is true for each of them and
  `Set` answers "Object locked". STRUCTURELOCKED does not matter.
- `ObjectList("Fixture 8 Thru 5 + 1")` keeps the order of a selection. `SelectionData` of a group is a list in the order of the
  group with `sf_index` and `grid` in each entry.
- "Follow Target" is only a Yes or No. The manual says that it makes something selectable for the Follow function of the 3D
  viewer, not that a fixture follows a target.
