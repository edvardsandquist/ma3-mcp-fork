# The patch of fixtures that exist

## Tools

| Tool | |
|------|---|
| `ma3_get_patch` | Names, types, modes, DMX addresses, inverts, offsets, layers, classes and notes of fixtures. How full each universe is, what is free in it, and which fixtures use the same addresses |
| `ma3_find_addresses` | The next free addresses where fixtures fit one after the other |
| `ma3_set_patch` | Changes names, notes, DMX addresses, inverts and offsets of fixtures that exist. Can swap addresses, and can be undone |

## What the operator should know

- Names, notes, the 3D inverts and the encoder inverts need the mode "program". Addresses, unpatching, DMX inverts and
  offsets change the output at once, so they also need `SetGlobalVariable "MCP_SETUP" "yes"`. Their undo needs it as well.
- A fixture that a cue or a programmer is controlling is not touched without `allow_live=True`, also when its level is 0.
  The answer names these fixtures. The other fixture on an address that gets used twice counts, too.
- An address that another fixture has stops the change without `override=True`. The answer names the other fixture.
- MA3 lets a fixture go on in the next universe when it does not fit. The tools never do that: with several fixtures the
  next one starts the next universe, and a single address where it does not fit is refused.
- While somebody has the patch menu open, nothing is changed. Close it first.
- Everything in one call happens in the same frame and is one step for Oops.
- One call changes at most 200 addresses, because each takes the console 2 ms and the console waits for all of them.
- Only fixtures with a fixture ID or a multipatch number can be changed. A multipatch fixture has an address of its own
  and stays where it is when its main fixture moves.
- The tools know what is patched in the show, not what is plugged in.

## Measured on onPC 2.5.1

**Addresses**

- `Set Fixture 1 Property "Patch" "7.101"` works without the patch menu, in the same frame, and is one step for Oops.
  `Break1` to `Break8` are the single addresses of a fixture with several. `Patch` shows all of them: `3.001,4.001`, or
  `3.001,` when the second has none. One takes about 2 ms, and a name 0.02 ms. `Set ... "Patch" "8.001"` empties the others, so set `Break1`. A break that the mode
  does not have answers "Illegal property".
- An empty text unpatches. **A wrong address answers "Illegal value" and unpatches the fixture as well**: `None`, `0`, `-`,
  `1.513`, `2000.1`, `abc`. So check an address before it is sent.
- `7.1` is 7.001. `3001` is an absolute address (6.441), and `7 101` is 1.007.
- MA3 puts two fixtures on the same address without a word. The property `ConflitedPatch` (MA3 writes it like that) is
  "Yes" on both then. So a swap needs no free address in between.
- MA3 also accepts 9.500 for a fixture with 54 channels. The rest of its channels are in universe 10 (channel 47 at
  10.041), and `CheckDMXCollision` says that this is fine. At 1024.500 the rest has no address at all.
- `DMXFootprint` of a mode (`fixture.ModeDirect`), as a text: `0,53,-1,-1,...` is the first and the last channel of each
  break, counted from 0. `-1` means that there is no such break. A grouping fixture has none.
- Compare addresses as texts. As numbers 1.001 and 1.005 are only 0.004 apart, and `Thing.same` takes them for the same.
- `GetRTChannels(sf, true)[1]:Get("Coarse", Enums.Roles.Edit)` is where a channel really goes out. It follows a new address in
  the same frame.
- `GetDMXUniverse` returns nothing for a universe that this station was not granted (`Granted` of the DmxUniverse). An onPC
  without parameters only gets universes in which nothing is patched.

**Other properties**

- `DMXInvertPan`, `DMXInvertTilt`, `EncInvertPan`, `Invert3DPan` and so on: set `Yes` or `No`. As a raw value they are true or
  false, and as a text `Inverted` or empty. `On` and `None` are "Illegal value".
- `OffsetPan` and `OffsetTilt`: a number, 0 for none. As a text they are `None`, `90°` or ` -45.50`, so read the raw value.
  1000 is accepted too. A wrong value sets it to `None`.
- An empty `Name` becomes the short name of the fixture type. Two fixtures can have the same name.

**Groups**

- `Group:Get("SelectionData")` is a list of `{ sf_index =, grid = }` in the order of the selection, so a group can be read
  without selecting it.

**The patch menu**

- When the patch is open at another station, every `Set Fixture ...` answers "Multi user access conflict".
- **When it is open at the same station, `Set` works, but the change is lost when the menu is closed.** MA3 edits a copy in
  `ShowData.Patch` then, and puts it in the place of `ShowData.LivePatch`. `ShowData.Patch` has no children while the menu is
  closed, so that shows it.

**Multipatch**

- A multipatch fixture has no fixture ID. Its address on the command line is `Multipatch 1`, `MultipatchMain` is the handle
  of its main fixture, and it has a DMX address of its own.
- Creating one gives other fixtures another patch index, so never keep one.
- `ToAddr()` of a fixture without any ID gives something like `Stage 1.2.39`. `ObjectList` finds another fixture there.
