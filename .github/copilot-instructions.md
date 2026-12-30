# Working on this project

Structure, setup and the files that server and plugin exchange are described in [README.md](../README.md).

## Rules

- **Never touch a console.** `poetry run pytest` is offline. `python -m ma3_mcp.test_endpoints --live` and `./deploy.sh`
  reach a real show, so run them only when the user says that the rig is free.
- **The work is done in the plugin.** A tool in `server.py` calls one operation of `plugin/mcp_server.lua`:
  `operation(name, level, what, run)`. The level is the mode that it needs. "off" and "read" must not change anything.
- **Cues are built in Preview** (`Preview.run`), never in the live programmer. Only tools whose description starts with
  "LIVE" may change the stage.
- **MA3 answers "OK" even when nothing happened.** After a change read back what the console really has, and `fail()` when
  it is something else. Send commands with `ctx:cmd()`: it checks the mode, the user and Preview before each one.
- **Long scans call `ctx:work()`**, so that the console keeps running and the operator can stop them.
- **`tests/fake_ma3.py` behaves like onPC 2.5.1 was measured to.** Change it only for something that was seen on a real
  console. Faults that a console can have go into `Quirks`.
- **A new tool that sends commands gets a line in `tests/test_faults.py`.** There MA3 ignores or refuses each of the
  commands once, and the tool has to notice. For an edit (`EDITS`) the plugin is also killed after each command.
- **Changes to other objects than cues go through `Thing.change`**: one step for Oops and one entry in the change log. Every
  `kind` of entry needs its function in `Thing.undo`. What reaches the whole rig calls `Setup.require` first.
- **Each area** (groups, recipes, positions, patch, fixtures, sequences, clone) has its own part between `-- begin` and
  `-- end` in the plugin and in `server.py`, a file `tests/area_*.py` with how the console behaves there, and its tests. The areas share one
  simulated show: groups and presets are those of `area_groups.py`, the patch is the one of `area_fixtures.py`.
- A Lua function can have 200 local variables, and the main one of the plugin is close to that. So each area is a function of
  its own.
- **The operator works at the same time.** Whatever they do with the playback must not stop an edit: no loops that wait
  for a sequence to stand still, unless `allow_live=False` asks for that. `tests/test_alongside.py` runs the edits while the
  sequence is in another cue in every frame. A new edit gets a line there.
- The plugin has to load with Lua 5.4 and 5.5: `MA3_LUA=5.4 poetry run pytest`.

## How an edit is checked

In `plugin/mcp_server.lua`, in the order in which an edit goes through them:

1. **`Cue.guard`** compares the cue with the fingerprint of what the client has read (`Connection.remember` in
   `ma3_comm.py`). An answer that contains a cue teaches the client its fingerprint. An entry without one makes it forget
   the cue, for example the next one after Cue Only.
2. **`Backup.copy`** copies the old cue, one part after the other (`copyCue`), and compares the copy. Never copy a cue as a
   whole, see [Traps](#traps).
3. **`Preview.run`** builds the look in Preview, and cleans up whatever happens. Before that it writes a note to
   `mcp_state.json`, for `ma3_recover`.
4. **`Stage.ready`** is the last look before every command that changes a cue: is everything still as this request knows
   it? The console waits from there on, so the command has to follow without a pause. Otherwise the operator could still
   get in between. What the command changes on stage is only told (`Stage.permit`), and stops it with `allow_live=False`.
   `Stage.keep` always stops: for what takes away the cue that a sequence is in.
5. **`Edit.verify`** reads the cue back. `withoutOthers` keeps what somebody else did in the same moment out of the change
   log, so that an undo does not throw it away.

What reaches the running cue is worked out with a **`Book`**: a sequence written down as pages, one for each cue. An edit is
a list of steps, and `Book.apply` returns the sequence after one of them, together with what MA3 does by itself: Cue Only
writes into the next cue, and a tracking break gets the old values. `Book.differences` and `Book.later` compare how the cues
look before and after. The rules for this are in [What MA3 writes by itself](#what-ma3-writes-by-itself).

A start of the sequence shows up a frame or two after the command. So a store in the same frame cannot take it into account, and
**`Stage.moved`** looks again afterwards and tells it.

An **undo** is planned first (`planUndo`), then judged like an edit with all of its steps, and done one command after the
other (`doUndo`). Then `takeBack` takes out what MA3 had written into other
cues because of the change. An undo of that undo puts it in again (`planBack`).

## Traps

Measured on onPC 2.5.1.0, some of it by [bdstark/gma3-mcp](https://github.com/bdstark/gma3-mcp):

**Things that break the console**

- **`Copy` of a whole cue** in which one part has the absolute and another part the relative value of the same channel.
  After a few of them every copy is an empty cue, and nothing that sequences play reaches the stage, until onPC is started
  again. `Copy ... Cue 5 Part 0 At ... Cue 6 Part 0 /CopyCueSource "Content" /CopyCueDestination "Overwrite"` is safe and
  exact. It brings the properties of the part along, but not those of the cue (Release, Break, Assert, trigger).
- **`ObjectList` and `GetObject` freeze all Lua** for a cell whose fixture does not exist (`Fixture 99.1`), for
  `Executor 99.1`, and for ranges of pages or executors. `Fixture.find` goes through the patch instead.
- `Store`, `Delete`, `Copy`, `Assign`, `Import` and some others can open a window, which blocks the plugin until somebody
  answers it. They need `/NoConfirmation`. `SaveShow` takes it for a new name of the show, and opens a window about that.

**Programmer**

- **MA3 keeps one value per channel for all users.** Whoever sets it last takes it away from the others for good, live and
  in Preview alike. A command also takes along what belongs to the same activation group: `Attribute "Pan" At 5` takes Tilt.
  `GetProgPhaser` returns that one value, no matter whose it is.
- Whose it is: `GetRTChannel(GetUIChannel(ui).rt_index).info` has `cue_part` (source of the absolute value) and `effect` (of
  the relative one). Each is a `Programmer`, whose parents lead to the user profile, or the part of a cue.
- A channel has two halves, absolute and relative. They can come from different users, cues and parts. In a table the
  relative one has the key channel + 0.5 (`Value.RELATIVE`).
- After a `Store` the values in the programmer are not active any more. A second `Store` answers OK and writes an empty cue.
- `Attribute "ColorRGB_R" At ...` takes green and blue off their preset. `SetProgPhaser` only touches one channel, but is
  not part of an undo group.
- XYZ displaces Pan and Tilt, and HSB displaces RGB, in the programmer and when a cue is merged. `SetProgPhaser` does not do
  that, and a store then keeps only one kind.
- `At` on a phaser changes only its first step.
- `Fixture 5` adds to the selection as long as no value is active, and replaces it otherwise.
- `Preview On` switches to another programmer with a selection of its own (`CurrentEnvironment().name`). `Blind On` does not.

**Cues**

- A cue holds each attribute of a fixture only once, so a store into one part takes it out of the other parts. The property
  "Allow Duplicates" changes that, and the highest part wins. The trap: if any channel leaves a part completely, single
  halves of other channels stay in it, until the next store to the same part. `commit` stores twice then.
- What a part had stays in the data of `GetPresetData` with `has_absolute = 0` or `has_relative = 0`. A release has
  `abs_release` and a dummy value of 6600.
- `At Absolute Remove` and `At Relative Remove` with `Store /Merge` take one half out of a part. `Store /Remove` takes both.
- `Release`: nothing from earlier cues tracks into this cue. "Release First Cue" of the sequence does the same for the first
  one. Without it, the value that was seen last stays when its tracking distance has ended.
- `TrackingDistance` of a part: `4` is the number of the last cue that its values track into, `Δ+2` means 2 more than its
  own number, `+2` means cue 2. With a number in front of its own cue, a part ends with the part of the cue that ends first.
- `Break`: read it with `Get("Break", Enums.Roles.Display)`, for example `Filter 1 'All'`. Set it with
  `Assign World 1 At Sequence 1 Cue 5`. What a filter or world covers is in its properties `Attributes` and `SelectionData`.
- The user's store setting "Cue Only" also counts for `Copy`, unless the command says `/CueOnly "Off"`.
- A name in brackets, like `[Red]`, is automatic: MA3 changes it when other presets are stored.
- Sequences can share their cues (`Assign Sequence 1 At Sequence 2`). The cue objects have the same address then.
- A trigger on the OffCue switches the sequence off after its last cue, also when "Wrap Around" is on.
- The `no` of a cue is its number times 1000. Times are numbers as raw values and texts like `1m04.00` otherwise. An out time
  that follows the in time reads `CueTiming`.

**Pictures of the 3D view** (`Viewer` in the plugin)

- `Store Image 3.5 /Screen "1" /Overwrite /NoConfirmation /XResolution "1280"` takes a picture of a whole screen. When the
  screen is not open the answer is OK as well, and `FileContent` of the image is empty.
- `image:Export(folder, file)` writes XML with the PNG in several blocks. Each block is base64 of its own, so decode them one
  by one.
- MA3 flashes the screen after each picture, which tints the next one. The color of the flash is in
  `Root().ColorTheme.ColorGroups`, "Display", "Screenshot".
- `View 5 /Screen "1"` only reaches the screens of the user who sends it, never those of another station.
- A view that is imported from XML can hold a 3D window, but its camera is reset. Set one from the pool with
  `window:Get("WindowSettings"):Set("Camera", camera)`. The field of view is the vertical one. Pan 0 looks to the
  back (+y), pan 90 to +x, and a positive tilt looks down.
- `Preview Sequence 1 Cue 2` plays a cue only in Preview, and a 3D window with "Follow Preview" shows it a few frames
  later. The sequence has a property `PreviewCopy` as long as it is there. It does not tell which cue. `Preview Off
  Sequence 1` ends it.

**Other**

- A plugin that is started over a terminal connection ends with the connection. `LoadShow` ends every plugin loop.
- `Oops` answers "Not possible at the moment" while an undo group is open. Close it also after an error (`ctx:closeUndo()`).
- `Import Plugin Library ...` can answer "Failed" although it worked.
- Unknown options of a command are ignored, and the answer is OK.
- `h:Get("NoSuchProperty")` returns no value at all, so `tostring(h:Get(...))` raises an error.
- An executor has no name. `Label Page 1.201` renames the sequence that is on it.
- The console removes `\ " $ & * ? , . ; ^ { } | ~` from names, and replaces `$name` in a command by a variable.
- The first argument of `Printf` and of `Cmd` is a format, so a `%` in a name raises an error. Use `Printf("%s", text)`,
  and send commands with `ctx:cmd`, which takes care of it.
- `lower()` and classes like `%s` and `%a` depend on the language settings of a Mac and can split letters like `ö`.
- Every call of a plugin shares `_G`, and the console runs Cleanup after each of them, also while the loop of another call
  goes on.

## What MA3 writes by itself

When cue k changes, MA3 can write values into later cues, so that they go on looking the same. It only writes releases and
values that the sequence had before. `Show._editing` in `tests/fake_ma3.py` has these rules as code; they fit 31,800 recorded
edits except two.

- After copying a part it writes nothing.
- It only thinks of channels whose row in the edited part is another one now. The same number with a link to another preset
  is another one. It does not notice what an overwrite takes out.
- It compares what tracked in before with what the edited part alone makes of it. If the two halves of a channel come from
  different parts, it only sees one of them.
- Each cue with a tracking break gets the old values, always into its first part, and a release for what is new. If it, or a
  cue in between, has one half of a channel, only the other half is written, and only if something tracked in before.
- A cue in front of the last break that has one half of a channel can get the other one too, even a Release cue.
- With Cue Only the next cue gets the same treatment, except a Release cue.

## Groups, recipes, the patch and other objects

Measured on onPC 2.5.1 as well.

### Groups and presets

- `Store Group` and `Store Preset` out of Preview reach the real pools.
- `SelectionData` of a group is sorted by the patch, **not** by the order of the group. The order is only in `grid.x` (then y
  and z). `Selection.members` reads it. `SelectionNext` on a group with a grid also goes by the patch.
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

### Recipes, phasers and MAtricks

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

### Positions in 3D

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
- `ObjectList("Fixture 8 Thru 5 + 1")` keeps the order of a selection.
- "Follow Target" is only a Yes or No. The manual says that it makes something selectable for the Follow function of the 3D
  viewer, not that a fixture follows a target.

### The patch: existing fixtures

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

**The patch menu**

- When the patch is open at another station, every `Set Fixture ...` answers "Multi user access conflict".
- **When it is open at the same station, `Set` works, but the change is lost when the menu is closed.** MA3 edits a copy in
  `ShowData.Patch` then, and puts it in the place of `ShowData.LivePatch`. `ShowData.Patch` has no children while the menu is
  closed, so that shows it.

**Multipatch**

- A multipatch fixture has no fixture ID. Its address on the command line is `Multipatch 1`, `MultipatchMain` is the handle
  of its main fixture, and it has a DMX address of its own.
- Creating one gives other fixtures another patch index, so never keep one.
- When a fixture is deleted, MA3 deletes its multipatch fixtures as well.
- `ToAddr()` of a fixture without any ID gives something like `Stage 1.2.39`. `ObjectList` finds another fixture there.

### The patch: adding and deleting fixtures

- `Patch()` is the live patch, named "LivePatch". `ChangeDestination Root`, then `ChangeDestination "ShowData"."Patch"` opens a copy
  (named "Patch", and `Patch()` returns that one then). `ChangeDestination Root` puts it in place. No menu has to be open. Unquoted,
  `ChangeDestination Patch` says OK and does nothing. A second user gets "Multi user access conflict", but for that command MA3 can
  stand still for more than five seconds. Look at `Owned` of the live patch before: it is "Yes" while somebody has the patch open.
- **Never use `AddFixtures`: it crashes the whole console.** It crashed onPC in most of the processes in which it was tried, always at
  the same place, also when it was called as the manual says, with a pause before it, and with the arguments that MA's own wizard
  passes. In one process it worked many times, so a test that works proves nothing. The crash reports look like it reads memory that
  is not its own.
- What works: open the patch, then `local h = Patch().Stages:Ptr(1).Fixtures:Append()` and `h:Set(...)` for `ModeDirect` (a handle from
  the opened patch), `FID`, `Name`, `Patch`, `Layer` and `Class`. More than 50 rounds in four processes, no crash. The fixtures have the same
  channels as those that were there before.
- Nothing checks for used IDs or addresses while fixtures are added, so do that first. The tool does.
- `CheckFIDCollision` and `CheckDMXCollision` return **false** when there is a collision. The first one only looks at the live patch.
- After the patch closes, all handles of fixtures are new. Handles of sequences stay valid. The plugin goes on running.
- New fixtures come at the end, so all channel numbers stay. After a delete, all fixtures and channels behind it move down. Nothing
  that was remembered under a channel number may be used then.
- `Delete Fixture 5` says "Failed". It works in the place where the fixture is: `Delete <position> /NoConfirmation`, and that is the
  position in the list, not the ID.
- Oops says "Failed" for all changes of the patch.
- When the patch changes, all layers of Pan and Tilt in a programmer become active where a phaser runs, and the next store takes the
  phaser along.
- `Import Library "file.xml" /NoConfirmation` works in `"FixtureTypes"` of the opened patch, and imports a second time without asking.
  `Delete <position>` there answers "Failed" when a fixture uses the type.
- Once anybody had the patch open, `Object` of the layout elements for fixtures is nil until the show is loaded again. The layouts
  themselves are fine: the text of `Object` stays, and after loading the saved show the handles are back.
- Presets do not have fixtures that were added after them, in none of the modes Universal, Global and Selective (`GetPresetData`).
- Running sequences kept their channels while fixtures were added and deleted. The DMX output itself could not be compared, because
  that onPC puts out nothing but zeros.

### Sequences and moving cues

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

### Cloning

- `SaveShow /NoConfirmation` takes the option for a name: it saves a new show "NoConfirmation" and goes on working in that. `SaveShow "name" /NoConfirmation` with the name of the open show is right. After that `NeedShowSave()` is false. It is no step for Oops.
- `Clone Fixture 1 + 2 At Fixture 5 + 6 If <scope> /MergeLowPriority /NoConfirmation` pairs in the order written. Fewer sources are repeated in turn, sources that are left over are ignored, and overlaps are accepted.
- `If` takes `Group`, `World`, `Preset 4`, `Preset 4.1` and `Sequence`, also with `Thru` and `+`. `If Sequence 1 Cue 2 Thru 3` works alone. In `If Group 160 + World 40 + Sequence 910 Cue 1 + Sequence 912` MA3 took all cues of sequence 910, so cues get a command of their own. A scope that does not exist answers OK and changes nothing.
- A range of presets is `If Preset 4.1 Thru 8`. MA3 answers OK to `If Preset 4.1 Thru 4.8` and does nothing.
- `Oops` after a clone brings whole cues back, also a name that somebody else gave them after the clone.
- A clone (and its `Oops`) makes MA3 work out `Color1` again in every cue that is linked to a preset it touched, also in the backups.
  Fingerprints leave it out (`Cue.workedOut`).
- MergeLowPriority is the default. It looks at each part and preset by itself: when the target has the absolute or the relative value of a channel there, neither is written. If it has the channel in another part, both stay, and the higher part counts.
- MergeHighPriority replaces the absolute and the relative value separately. Overwrite makes the target like the source and removes it where the source has nothing.
- Presets and groups that the values and recipes use are cloned along, in the same mode. With `/NoDependencies` a value keeps its link only if the target is in the preset already or the preset is Global or Universal. Otherwise it becomes a plain value.
- Global and Universal presets stay as they are between fixtures of the same type, also where they have selective rows.
- In a group, a clone gets the grid position of its source.
- One Oops takes back a whole undo group with clones exactly. `CmdObj()` has a child "Undos" with the steps, the newest last. Its name is the label from `CreateUndo`, and Oops removes it from the list.
- Cloning cues with the absolute value in one part and the relative one in another did not stop playback (36 clones), unlike copying such a cue.
- Clone writes into a running cue at once, visible 1 to 2 frames later. It does not touch programmers or the selection.
- MA3 fills in `Color1` and the like of values from Universal presets whenever it wants, for the source as well.

---

# grandMA3 Lua Plugin API Reference

> Written for grandMA3 2.0 with Lua 5.4.4. Version 2.5 has more, see the
> [current manual](https://help.malighting.com/grandMA3/2.5/HTML/plugins.html).

---

## Table of Contents

1. [Core Concepts](#core-concepts)
2. [Handle (light_userdata)](#handle-light_userdata)
3. [Object-Free API Functions](#object-free-api-functions)
4. [Object API Functions](#object-api-functions)
5. [Fixture & Channel Functions](#fixture--channel-functions)
6. [DMX Functions](#dmx-functions)
7. [Programmer Functions](#programmer-functions)
8. [Command Execution](#command-execution)
9. [Variables](#variables)
10. [Common Patterns](#common-patterns)
11. [Important Notes for MCP Plugin](#important-notes-for-mcp-plugin)
12. [Quick Reference: Object Address Formats](#quick-reference-object-address-formats)
13. [Cue Storage, Timing, and Triggers](#cue-storage-timing-and-triggers)

---

## Core Concepts

### Plugin Structure
- Plugins are stored in the **Plugins Pool**
- Each plugin can contain multiple **Lua components**
- Components are `.lua` files stored in `gma3_library/datapools/plugins/`
- Use `ReloadAllPlugins` keyword to reload after external edits

### Two API Categories
1. **Object-Free API**: Standalone functions (e.g., `Printf()`, `Cmd()`)
2. **Object API**: Methods on handle objects (e.g., `obj:Dump()`, `obj:Children()`)

---

## Handle (light_userdata)

A **handle** is a unique identifier referencing a grandMA3 object (sequence, cue, preset, fixture, etc.).

### Properties of Handle Objects
- `name` - Object name
- `class` - Object class
- `no` - Object number
- `patch` - Patch address (for fixtures)

### Handle Conversion Functions

| Function | Description |
|----------|-------------|
| `FromAddr(string[, handle])` | Convert address string to handle |
| `ToAddr(handle)` | Convert handle to address string |
| `HandleToStr(handle)` | Convert handle to hex string |
| `HandleToInt(handle)` | Convert handle to integer |
| `StrToHandle(string)` | Convert hex string to handle |
| `IntToHandle(integer)` | Convert integer to handle |

### Example
```lua
local seqHandle = FromAddr("13.13.1.5.1")  -- Numbered address
local seqHandle2 = FromAddr("Sequences.Default", DataPool())  -- Named address
Printf("Address: " .. seqHandle:Addr())
Printf("Native: " .. seqHandle:AddrNative())
```

---

## Object-Free API Functions

### Output Functions

| Function | Description |
|----------|-------------|
| `Printf(string)` | Print to Command Line History (supports format strings) |
| `Echo(string)` | Print to Command Line (different display) |
| `ErrPrintf(string)` | Print error message |

**⚠️ NOTE**: In background/timer plugins, use `Printf()` - `Echo()` may not work in all contexts.

### Object Access Functions

| Function | Description | Return |
|----------|-------------|--------|
| `Root()` | Get root object | Handle |
| `DataPool()` | Get current data pool | Handle |
| `Programmer()` | Get programmer object | Handle |
| `Patch()` | Get patch object | Handle |
| `Pult()` | Get console object | Handle |
| `ShowData()` | Get show data object | Handle |
| `Selection()` | Get current selection object | Handle |
| `CurrentUser()` | Get current user | Handle |
| `CurrentProfile()` | Get current profile | Handle |
| `CurrentExecPage()` | Get current executor page | Handle |
| `SelectedSequence()` | Get selected sequence | Handle |
| `MasterPool()` | Get master pool | Handle |

**⚠️ WARNING**: `Root()` causes "UI functionality out of non-UI thread" error in functions that are called by `Timer()`.
It works in this plugin, which runs in a loop with `coroutine.yield()`.

### Object Query

| Function | Description |
|----------|-------------|
| `ObjectList(string)` | Get table of handles from selection string |
| `IsObjectValid(handle)` | Check if handle is still valid |

```lua
-- Get fixtures 1-10
local fixtures = ObjectList("Fixture 1 Thru 10")
for i, fix in ipairs(fixtures) do
    Printf("Fixture: %s - Patch: %s", fix.name, fix.patch)
end
```

---

## Object API Functions

Methods called on handle objects using colon notation: `object:Method()`

| Function | Description |
|----------|-------------|
| `Addr([handle, boolean])` | Get numbered address string |
| `AddrNative([handle, boolean])` | Get named address string |
| `Children()` | Get table of child handles |
| `Count()` | Get number of children |
| `Ptr(index)` | Get child at index (1-based) |
| `Dump()` | Print all object info to Command Line History |
| `Get(property)` | Get property value |
| `GetClass()` | Get object class name |
| `HasActivePlayback()` | Check if object has active playback |
| `Export(path, name)` | Export object |
| `Import(path, name)` | Import into object |

### Accessing Children
```lua
local dataPool = DataPool()
local sequences = dataPool.Sequences      -- Access by property name
local seq1 = dataPool.Sequences[1]         -- Access by index

-- Or iterate
local children = seq1:Children()
for i, child in ipairs(children) do
    Printf("Child %d: %s", i, child.name)
end
```

---

## Fixture & Channel Functions

### Fixture Selection

| Function | Description | Return |
|----------|-------------|--------|
| `SelectionFirst()` | Get first selected fixture index | Integer (0-based patch index) |
| `SelectionNext(index)` | Get next selected fixture | Integer |
| `SelectionCount()` | Get count of selected fixtures | Integer |
| `GetSubfixture(index)` | Get fixture handle by patch index | Handle |
| `GetSubfixtureCount()` | Get total patched fixture count | Integer |

```lua
-- Iterate through selection
local idx = SelectionFirst()
while idx do
    local fixture = GetSubfixture(idx)
    Printf("Fixture: %s", fixture.name)
    idx = SelectionNext(idx)
end
```

### UI Channels (User Interface Channels)

UI Channels represent the parameter controls visible in the encoder bar.

| Function | Description | Return |
|----------|-------------|--------|
| `GetUIChannelCount()` | Total UI channels in show | Integer |
| `GetUIChannels(fixture_idx/handle[, bool])` | Get UI channels for fixture | Table of indexes or handles |
| `GetUIChannelIndex(fixture_idx, attr_idx)` | Get UI channel for fixture+attribute | Integer |
| `GetAttributeByUIChannel(ui_ch_idx)` | Get attribute handle from UI channel | Handle |
| `GetAttributeIndex(string)` | Get attribute index by name | Integer (0-based) |
| `GetAttributeCount()` | Get total attribute count | Integer |

```lua
-- Get UI channel for fixture 1's Dimmer
local fixtureIdx = SelectionFirst()
local attrIdx = GetAttributeIndex("Dimmer")
local uiChIdx = GetUIChannelIndex(fixtureIdx, attrIdx)

-- Get all UI channels for a fixture (with handles)
local uiChannels = GetUIChannels(fixtureIdx, true)
for _, ch in ipairs(uiChannels) do
    Printf("UIChannel Index: %d, SubAttribute: %s", ch.INDEX-1, ch.SUBATTRIBUTE)
end
```

### RT Channels (Real-Time Channels)

RT Channels represent the actual DMX output channels.

| Function | Description | Return |
|----------|-------------|--------|
| `GetRTChannelCount()` | Total RT channels | Integer |
| `GetRTChannels(fixture_idx/handle[, bool])` | Get RT channels for fixture | Table |
| `GetRTChannel(rt_ch_idx)` | Get RT channel info | Table |

**RT Channel Table Properties**:
- `subfixture` - Handle to subfixture
- `fixture` - Handle to fixture  
- `dmx_channel` - Handle to DMX channel
- `dmx_default` - Default DMX value
- `dmx_highlight` - Highlight DMX value
- `dmx_lowlight` - Lowlight DMX value
- `ui_index_first` - First UI channel index
- `rt_index` - RT channel index
- `freq` - Update frequency
- `info` - Additional info table
- `patch` - Patch info table

```lua
-- Get RT channel info for first fixture
local rtChannels = GetRTChannels(SelectionFirst())
local rtInfo = GetRTChannel(rtChannels[1])
Printf("DMX Default: %d", rtInfo.dmx_default)
Printf("DMX Highlight: %d", rtInfo.dmx_highlight)
```

---

## DMX Functions

| Function | Description | Return |
|----------|-------------|--------|
| `GetDMXValue(addr[, universe, percent])` | Get single DMX value | Integer |
| `GetDMXUniverse(universe[, percent])` | Get all 512 values for universe | Table |

### Parameters
- `addr` - DMX address (1-512)
- `universe` - Universe number (1-1024)
- `percent` - `true` for 0-100%, `false` for 0-255

```lua
-- Get DMX address 1 in universe 4 as raw DMX value
local value = GetDMXValue(1, 4, false)
Printf("DMX 4.001 = %d", value)

-- Get entire universe as percentages
local dmxTable = GetDMXUniverse(1, true)
for addr, val in ipairs(dmxTable) do
    if val > 0 then
        Printf("Addr %d: %d%%", addr, val)
    end
end
```

---

## Programmer Functions

| Function | Description |
|----------|-------------|
| `Programmer()` | Get programmer handle |
| `GetPresetData(handle[, phaser_only, by_fixtures])` | Get preset data table |

```lua
local prog = Programmer()
prog:Dump()  -- See all programmer info

-- Get preset data
local preset = DataPool().PresetPools[1][1]  -- Dimmer preset 1
local data = GetPresetData(preset, false, true)
-- data.by_fixtures contains data keyed by fixture ID
```

---

## Command Execution

| Function | Description | Return |
|----------|-------------|--------|
| `Cmd(string[, undo_handle])` | Execute command synchronously | "OK", "Syntax Error", "Illegal Command" |
| `CmdIndirect(string[, handle, handle])` | Execute asynchronously | - |
| `CmdIndirectWait(string[, handle, handle])` | Execute async and wait | - |

**⚠️ WARNING**: `Cmd()` blocks the Lua task. Bad commands can freeze the system!

```lua
Cmd("ClearAll")
local result = Cmd("Fixture 1 At 50")
Printf("Result: %s", result)  -- "OK"
```

---

## Variables

### Variable Sets
- `UserVars()` - User-specific variables
- `GlobalVars()` - Global session variables

### Functions

| Function | Description |
|----------|-------------|
| `GetVar(handle, name)` | Get variable value |
| `SetVar(handle, name, value)` | Set variable value |
| `DelVar(handle, name)` | Delete variable |

```lua
SetVar(GlobalVars(), "myVar", 42)
local val = GetVar(GlobalVars(), "myVar")
Printf("Value: %s", tostring(val))
```

---

## Common Patterns

### Safe Object Access with pcall
```lua
local success, result = pcall(function()
    return obj:SomeMethod()
end)
if success then
    -- Use result
else
    Printf("Error: %s", tostring(result))
end
```

### Get Object by Address (Alternative to Root())
```lua
-- Don't use Root() in functions that are called by Timer()!
-- Use ObjectList or FromAddr instead
local fixtures = ObjectList("Fixture 1")
if fixtures and #fixtures > 0 then
    local fix = fixtures[1]
end
```

### Iterate Fixtures in Selection
```lua
local function processSelection()
    local idx = SelectionFirst()
    if not idx then
        ErrPrintf("No fixtures selected")
        return
    end
    
    while idx do
        local fixture = GetSubfixture(idx)
        Printf("Processing: %s", fixture.name)
        idx = SelectionNext(idx)
    end
end
```

### Get Fixture Attribute Value via DMX
```lua
local function getFixtureDimmer(fixtureIdx)
    local rtChannels = GetRTChannels(fixtureIdx)
    if not rtChannels or #rtChannels == 0 then
        return nil
    end
    
    local rtInfo = GetRTChannel(rtChannels[1])
    if rtInfo and rtInfo.dmx_channel then
        -- Get the DMX address from the channel
        -- Note: Need to extract universe/address from dmx_channel handle
    end
end
```

---

## Important Notes for MCP Plugin

### Thread Restrictions
In a function that is called by `Timer()` (the MCP plugin runs in a loop of its own instead, where `Root()` works):

1. **❌ DON'T USE**:
   - `Root()` - Causes "UI functionality out of non-UI thread" error
   - `load()` - Dynamic code execution not allowed
   - Direct UI manipulation functions

2. **✅ SAFE TO USE**:
   - `Printf()` - For logging
   - `Cmd()` - For executing commands
   - `GetDMXValue()`, `GetDMXUniverse()` - For reading DMX output
   - `GetSubfixture()`, `GetRTChannels()`, `GetRTChannel()` - For fixture info
   - `ObjectList()` - For getting object handles
   - `FromAddr()` - For converting addresses to handles
   - `DataPool()`, `Programmer()` - For accessing pools
   - File I/O via standard Lua `io` library

### Getting Fixture Values - Best Approaches

**Option 1: Via DMX Universe** (most reliable)
```lua
local dmxTable = GetDMXUniverse(1, true)  -- Universe 1, percent mode
-- Access by DMX address
```

**Option 2: Via RT Channel**
```lua
local fixtureIdx = 0  -- 0-based patch index
local rtChannels = GetRTChannels(fixtureIdx)
local rtInfo = GetRTChannel(rtChannels[1])
-- rtInfo contains dmx_default, dmx_highlight, etc.
```

**Option 3: Via ObjectList**
```lua
local fixtures = ObjectList("Fixture 1")
if fixtures then
    local fix = fixtures[1]
    Printf("Name: %s, Patch: %s", fix.name, fix.patch)
end
```

### Fixture Index Notes
- `SelectionFirst()` returns **0-based** patch index
- `GetSubfixture(index)` takes **0-based** patch index
- Fixture IDs (FID/CID) are different from patch indexes!
- Use `ObjectList("Fixture 1")` if you want to query by fixture ID

### Error Handling Pattern for MCP
```lua
local function safePoll()
    local success, err = pcall(function()
        -- Your polling code here
    end)
    if not success then
        Printf("MCP Poll Error: %s", tostring(err))
    end
end
```

---

## Quick Reference: Object Address Formats

| Object | Address Format |
|--------|----------------|
| Fixture by ID | `"Fixture 1"` or `"Fixture 1 Thru 10"` |
| Sequence | `"Sequence 1"` or `DataPool().Sequences[1]` |
| Page | `"Page 1"` |
| Executor | `"Page 1.201"` (page.executor) |
| Cue | `"Sequence 1.Cue 1"` |
| Preset | `"Preset 1.1"` or `DataPool().PresetPools[1][1]` |
| Group | `"Group 1"` |
| Programmer | `Programmer()` (function, not string) |

---

## Cue Storage, Timing, and Triggers

> These are the commands of the console, for reference. On the live programmer they change the stage. In this project cues
> are built in Preview and read back, see [Rules](#rules).

### 💡 Best Practice: Always Name Cues Descriptively!
Cue names should describe the scene, not just be numbers. Good examples:
- `"Intro"`, `"Verse 1"`, `"Chorus Bump"`, `"Blackout"`, `"Act2-Scene3"`

### Store Cue Syntax
```lua
-- Basic cue storage
Cmd('Store Cue 1 /NC')  -- /NC = No Confirmation

-- With name (ALWAYS recommended!)
Cmd('Store Cue 1 "Opening Look" /NC')

-- With fade and delay (times must be quoted!)
Cmd('Store Cue 2 "Slow Build" CueFade "5" CueDelay "2" /NC')

-- With split In/Out fade (3s fade in, 7s fade out)
Cmd('Store Cue 3 "Dramatic Exit" CueFade "3/7" /NC')

-- With delay split (InDelay/OutDelay)
Cmd('Store Cue 4 CueFade "2" CueDelay "1/3" /NC')
```

### Cue Timing Keywords
| Keyword | Description | Example |
|---------|-------------|---------|
| `CueFade` | In fade time (or In/Out with slash) | `CueFade "3"` or `CueFade "2/5"` |
| `CueDelay` | In delay time (or In/Out with slash) | `CueDelay "1"` or `CueDelay "0/2"` |
| `CueInFade` | Fade time for values going UP | `CueInFade "3"` |
| `CueOutFade` | Fade time for dimmer going DOWN | `CueOutFade "7"` |
| `CueInDelay` | Delay before In fade starts | `CueInDelay "2"` |
| `CueOutDelay` | Delay before Out fade starts | `CueOutDelay "1"` |
| `SnapDelay` | Delay for snap attributes (gobos, etc.) | `SnapDelay "0.5"` |

### Cue Trigger Types
Cues can be triggered automatically after the previous cue:

| Trigger Type | Description |
|--------------|-------------|
| `Go` | Manual trigger (default) - requires Go command |
| `Time` | Auto-trigger X seconds after previous cue STARTS |
| `Follow` | Auto-trigger when previous cue FINISHES (Duration complete) |
| `Sound` | Trigger on sound input (frequency bands) |
| `BPM` | Trigger on beat detection |

```lua
-- Set trigger type using Set command
Cmd('Set Cue 2 Property "TrigType" "Time"')
Cmd('Set Cue 2 Property "TrigTime" "3"')  -- 3 seconds after cue 1 starts

Cmd('Set Cue 3 Property "TrigType" "Follow"')  -- After cue 2 finishes
```

### Cue Parts (Complex Timing)
Cue Parts allow different fade times for different fixtures/attributes within the same cue.

**Use Cases:**
- Different fade times for different fixture groups
- Delayed color change while dimmer stays constant
- Complex scene builds with staggered timing

```lua
-- Store main cue (Part 0 - automatic)
Cmd('Select Fixture 1 Thru 10')
Cmd('Attribute "Dimmer" At 100')
Cmd('Store Cue 5 "Complex Scene" CueFade "2" /NC')

-- Store Part 1 with different timing
Cmd('Select Fixture 11 Thru 20')
Cmd('Attribute "ColorRGB_R" At 100')
Cmd('Store Cue 5 Part 1 "Colors-Slow" CueFade "8" /NC')

-- Store Part 2 with delay
Cmd('Select Fixture 21 Thru 30')
Cmd('Attribute "Dimmer" At 50')
Cmd('Store Cue 5 Part 2 "Delayed-Dim" CueFade "3" CueDelay "5" /NC')
```

**Part Execution:**
- All parts trigger together when the cue is triggered
- Each part uses its own fade and delay times
- Part 0 is the default; higher part numbers are optional
- Parts can have names for identification

### Cue Transitions
The `Transition` property controls the acceleration curve of the fade:
- `Linear` (default) - constant speed
- `Slow` / `Slow+` - slow start, fast end
- `Fast` / `Fast+` - fast start, slow end
- `SCurve` - slow start and end
- `Swing-` / `Swing` / `Swing+` - various S-curve variations

```lua
Cmd('Set Cue 5 Property "Transition" "SCurve"')
```

---

## File I/O (Standard Lua)

```lua
-- Read file
local f = io.open("/path/to/file", "r")
if f then
    local content = f:read("*all")
    f:close()
end

-- Write file
local f = io.open("/path/to/file", "w")
if f then
    f:write("content")
    f:close()
end
```

---

## Links

- [Full Plugin Documentation](https://help.malighting.com/grandMA3/2.0/HTML/plugins.html)
- [Object-Free API](https://help.malighting.com/grandMA3/2.0/HTML/lua_objectfree.html)
- [Object API](https://help.malighting.com/grandMA3/2.0/HTML/lua_object.html)
- [Handle Reference](https://help.malighting.com/grandMA3/2.0/HTML/lua_handle.html)
- [Variable Functions](https://help.malighting.com/grandMA3/2.0/HTML/lua_variables.html)

==========================================
Object-Free API
==========================================

Echo(string:formatted_command ...): nothing
ErrEcho(string:formatted_command ...): nothing
Printf(string:formatted_command ...): nothing
ErrPrintf(string:formatted_command ...): nothing
Cmd(string:formatted_command[ ,light_userdata:undo], ...): string:command_execution_result ('Ok', 'Syntax Error', 'Illegal Command', ...)
CmdIndirect(string:command[, light_userdata:undo[, light_userdata:target]]): nothing
CmdIndirectWait(string:command[, light_userdata:undo[, light_userdata:target]]): nothing
CallRealtimeLockedProtected(function:name): result of function
HostOS(nothing): string:ostype
HostType(nothing): string:hosttype
HostSubType(nothing): string:hostsubtype
HostRevision(nothing): string:hostrevision
SerialNumber(nothing): string:serialnumber
OverallDeviceCertificate(nothing): light_userdata:handle
RemoteCommand(string:ip, string:command): boolean:success
OpenMessageQueue(string:queue name): boolean:success
CloseMessageQueue(string:queue name): boolean:success
SendLuaMessage(string:ip/station, string:channel name, table:data): boolean:success
ReleaseType(nothing): string:releasetype
DevMode3d(nothing): string:devmode3d
Version(nothing): string:version
BuildDetails(nothing): table:build_details
GetShowFileStatus(nothing): string:showfile_status
ConfigTable(nothing): table:config_details
CmdObj(nothing): light_userdata:handle
Root(nothing): light_userdata:handle
Pult(nothing): light_userdata:handle
DefaultDisplayPositions(nothing): light_userdata:handle
Patch(nothing): light_userdata:handle
FixtureType(nothing): light_userdata:handle
ShowData(nothing): light_userdata:handle
ShowSettings(nothing): light_userdata:handle
DataPool(nothing): light_userdata:handle
MasterPool(nothing): light_userdata:handle
DeviceConfiguration(nothing): light_userdata:handle
Programmer(nothing): light_userdata:handle
ProgrammerPart(nothing): light_userdata:handle
Selection(nothing): light_userdata:handle
CurrentUser(nothing): light_userdata:handle
CurrentProfile(nothing): light_userdata:handle
CurrentEnvironment(nothing): light_userdata:handle
CurrentScreenConfig(nothing): light_userdata:handle
CurrentExecPage(nothing): light_userdata:handle
SelectedSequence(nothing): light_userdata:handle
GetCurrentCue(nothing): light_userdata:handle
SelectedTimecode(nothing): light_userdata:handle
SelectedLayout(nothing): light_userdata:handle
SelectedTimer(nothing): light_userdata:handle
GetSelectedAttribute(nothing): light_userdata:handle
SelectedFeature(nothing): light_userdata:handle
SelectedDrive(nothing): light_userdata:handle
GetExecutor(integer:executor): light_userdata:executor, light_userdata:page
LoadExecConfig(light_userdata:executor): nothing
SaveExecConfig(light_userdata:executor): nothing
SelectionTable(nothing): table of subfixture_index
ChannelTable(string:attribute_name or integer:attribute_index): table of ui_channel_index
SelectionFirst(nothing): integer:first_subfixture_index, integer:x, integer:y, integer:z
SelectionNext(integer:current_subfixture_index): integer:next_subfixture_index, integer:x, integer:y, integer:z
SelectionCount(nothing): integer:amount_of_selected_subfixtures
SelectionComponentX(nothing): integer:min, integer:max, integer:index, integer:block, integer:group
SelectionComponentY(nothing): integer:min, integer:max, integer:index, integer:block, integer:group
SelectionComponentZ(nothing): integer:min, integer:max, integer:index, integer:block, integer:group
GetSubfixtureCount(nothing): integer:subfixture_count
GetSubfixture(integer:subfixture_index): light_userdata:subfixture
GetUIChannelCount(nothing): integer:ui_channel_count
GetRTChannelCount(nothing): integer:rt_channel_count
GetAttributeCount(nothing): integer:attribute_count
GetUIChannels(integer:subfixture_index or light_userdata: subfixture_handle[, boolean:return_as_handles]): {integer:ui_channels} or {light_userdata:ui_channels}
GetRTChannels(integer:fixture index or light_userdata: reference_to_fixture_object[, boolean:return_as_handles]): {integer:rt_channels} or {light_userdata:rt_channels}
GetUIChannel(integer:ui_channel_index or light_userdata: subfixture_reference, integer:attribute_index or string:attribute_name): table:ui_channel_descriptor
GetRTChannel(integer:rt_channel_index): table:rt_channel_descriptor
GetAttributeByUIChannel(integer:ui channel index): light_userdata:reference_to_attribute
FirstDmxModeFixture(light_userdata:dmxmode): light_userdata:fixture
NextDmxModeFixture(light_userdata:fixture): light_userdata:fixture
GetAttributeIndex(string:attribute_name): integer:attribute_index
GetUIChannelIndex(integer:subfixture_index, integer:attribute_index): integer:ui_channel_index
GetChannelFunctionIndex(integer:ui_channel_index, integer:attribute_index): integer:channel_function_index
GetChannelFunction(integer:ui_channel_index, integer:attribute_index): light_userdata:handle
GetTokenName(string:short_name): string:full_name
GetTokenNameByIndex(integer:token_index): string:full_name
SetProgPhaser(integer:ui_channel_index, {['abs_preset'=light_userdata:handle], ['rel_preset'=light_userdata:handle], ['fade'=number:seconds], ['delay'=number:seconds], ['speed'=number:hz], ['phase'=number:degree], ['measure'=number:percent], ['gridpos'=integer:value], {['channel_function'=integer:value], ['absolute'=number:percent], ['absolute_value'=integer:value], ['relative'=number:percent], ['accel'=number:percent[, 'accel_type'=integer:enum_value(Enums.SplineType)]], ['decel'=number:percent[, 'decel_type'=integer:enum_value(Enums.SplineType)]], ['trans'=number:percent], ['width'=number:percent], ['integrated'=light_userdata:preset_handle]}}): nothing
SetProgPhaserValue(integer:ui_channel_index, integer:step, {['channel_function'=integer:value], ['absolute'=number:percent], ['absolute_value'=integer:value], ['relative'=number:percent], ['accel'=number:percent[, 'accel_type'=integer:enum_value(Enums.SplineType)]], ['decel'=number:percent[, 'decel_type'=integer:enum_value(Enums.SplineType)]], ['trans'=number:percent], ['width'=number:percent], ['integrated'=light_userdata:preset_handle]}): nothing
GetProgPhaser(integer:ui_channel_index, boolean:phaser_only): {['abs_preset'=light_userdata:handle], ['rel_preset'=light_userdata:handle], ['fade'=float:seconds], ['delay'=float:seconds], ['speed'=float:hz], ['phase'=float:degree], ['measure'=float:percent], ['gridpos'=integer:value], ['mask_active_phaser'=integer:bitmask], ['mask_active_value'=integer:bitmask], ['mask_individual'=integer:bitmask], {['channel_function'=integer:value], ['absolute'=float:percent], ['absolute_value'=integer:value], ['relative'=float:percent], ['accel'=float:percent[, 'accel_type'=integer:enum_value(Enums.SplineType)]], ['decel'=float:percent[, 'decel_type'=integer:enum_value(Enums.SplineType)]], ['trans'=float:percent], ['width'=float:percent], ['integrated'=light_userdata:preset_handle]}}
GetProgPhaserValue(integer:ui_channel_index, integer:step): {['channel_function'=integer:value], ['absolute'=number:percent], ['absolute_value'=number:value], ['relative'=number:percent], ['accel'=number:percent[, 'accel_type'=integer:enum_value(Enums.SplineType)]], ['decel'=number:percent[, 'decel_type'=integer:enum_value(Enums.SplineType)]], ['trans'=number:percent], ['width'=number:percent], ['integrated'=light_userdata:preset_handle]}
SetColor(string:color_model('RGB', 'xyY', 'Lab', 'XYZ', 'HSB'), float:tripel1, float:tripel2, float:tripel3, float:brightness, float:quality, boolean:const_brightness): integer:flag
GetPresetData(light_userdata:preset_handle[, boolean:phasers_only(default=false)[, boolean:by_fixtures(default=true)]]): table:phaser_data
ColMeasureDeviceDarkCalibrate(nothing): integer:flag
ColMeasureDeviceDoMeasurement(nothing): table:values
GetObject(string:address): light_userdata:handle
ObjectList(string:address[, {['selected_as_default'=boolean:enabled], ['reverse_order'=boolean:enabled]}): {light_userdata:handles}
FromAddr(string:address[, light_userdata:base_handle]): light_userdata:handle
ToAddr(light_userdata:handle, boolean:with_name[, boolean:use_visible_addr]): string:address
IntToHandle(integer:handle): light_userdata:handle
HandleToInt(light_userdata:handle): integer:handle
StrToHandle(string:handle(in H#... format)): light_userdata:handle
HandleToStr(light_userdata:handle): string:handle(in H#... format)
IsObjectValid(light_userdata:handle): boolean:valid
Export(string:file_name, table:export_data): boolean:success
Import(string:file_name): table:content
ExportJson(string:file_name, table:export_data): boolean:success
ExportCSV(string:file_name, table:export_data): boolean:success
HookObjectChange(function:callback, light_userdata:handle, light_userdata:plugin_handle[, light_userdata:target]): integer:hook_id
PrepareWaitObjectChange(light_userdata:handle[ ,integer:change_level_threshold]): boolean:true or nothing
Unhook(integer:hook_id): nothing
UnhookMultiple(function:callback(can be nil), light_userdata:handle to target(can be nil), light_userdata:handle to context (can be nil)): integer:amount of removed hooks
DumpAllHooks(nothing): nothing
GetPath(string:path_type or integer:path_type(Enums.PathType)[ ,boolean:create]): string:path
GetPathType(light_userdata:target_object[ ,integer:content_type (Enums.PathContentType)]): string:path_type_name
GetPathOverrideFor(string:path_type or integer:path_type(Enums.PathType), string:path[ ,boolean:create]): string:overwritten_path
GetPathSeparator(nothing): string:seperator
FileExists(string:path): boolean:result
CopyFile(string:source_path, string:destination_path): boolean:result
CreateDirectoryRecursive(string:path): boolean:result
SyncFS(nothing): nothing
DirList(string:path[ ,string:filter]): table of {name:string, size:int, time:int}
StartProgress(string:name): integer:progressbar_index
StopProgress(integer:progressbar_index): nothing
SetProgressText(integer:progressbar_index, string:text): nothing
SetProgressRange(integer:progressbar_index, integer:start, integer:end): nothing
SetProgress(integer:progressbar_index, integer:value): nothing
IncProgress(integer:progressbar_index[, integer:delta]): nothing
GetPropertyColumnId(light_userdata:handle, string:property_name): integer:column_id
GetAttributeColumnId(light_userdata:handle, light_userdata:attribute): integer:column_id
Keyboard(integer:display_index, string:type('press', 'char', 'release')[ ,string:char(for type 'char') or string:keycode, boolean:shift, boolean:ctrl, boolean:alt, boolean:numlock]): nothing
Mouse(integer:display_index, string:type('press', 'move', 'release')[ ,string:button('Left', 'Middle', 'Right' for 'press', 'release') or integer:abs_x, integer:abs_y)]): nothing
Touch(integer:display_index, string:type('press', 'move', 'release'), integer:touch_id, integer:abs_x, integer:abs_y): nothing
Time(nothing): integer:time
MouseObj(nothing): light_userdata:handle
TouchObj(nothing): light_userdata:handle
KeyboardObj(nothing): light_userdata:handle
Timer(function:timer_function, integer:delay_time, integer:max_count[, function:cleanup][, light_userdata:context object]): nothing
FindBestDMXPatchAddr(light_userdata:patch, integer:starting_address, integer:footprint): integer:absolute_address
CheckDMXCollision(light_userdata:dmx_mode, string:dmx_address[ ,integer:count[ ,integer:break_index]]): boolean:no_collision_found
CheckFIDCollision(integer:fid[, integer:count[, integer:type]]): boolean:no_collision_found
GetDMXValue(integer:address[ ,integer:universe, boolean:mode_percent]): integer:dmx_value
GetDMXUniverse(integer:universe[ ,boolean:modePercent]): {integer:dmx_values}
SetLED(light_userdata:usb_device_object_handle, table:led_values): nothing
GetButton(light_userdata:usb_device_object_handle): table of boolean:state
CreateUndo(string:undo_text): light_userdata:undo_handle
CloseUndo(light_userdata:undo_handle): boolean:closed (true if was closed, false - if it's still in use)
DeskLocked(nothing): boolean:desk_is_locked
RemoteCallRunning(nothing): boolean:remotecall_is_running
NeedShowSave(nothing): boolean:need_show_save
RefreshLibrary(light_userdata:handle): nothing
SelectionNotifyBegin(light_userdata:associated_context): nothing
SelectionNotifyObject(light_userdata:object_to_notify_about): nothing
SelectionNotifyEnd(light_userdata:associated_context): nothing
CreateMultiPatch({light_userdata:fixture_handles}, integer:count[ ,string:undo_text]): integer:amount_of_multi-patch_fixtures_created
GlobalVars(nothing): light_userdata:global_variables
UserVars(nothing): light_userdata:user_variables
PluginVars([string:plugin_name]): light_userdata:plugin_preferences
AddonVars(string:addon_name): light_userdata:addon_variables
SetVar(light_userdata:variables, string:varname, value): boolean:success
GetVar(light_userdata:variables, string:varname): value
GetVarVersion(light_userdata:variables, string:varname): integer:version
DelVar(light_userdata:variables, string:varname): boolean:success
GetApiDescriptor(nothing): table of {string:function_name, string:arguments, string:return_values}
GetObjApiDescriptor(nothing): table of {string:function_name, string:arguments, string:return_values}
GetTextScreenLine(nothing): integer:internal line number
GetTextScreenLineCount([integer:starting internal line number]): integer:line count
GetDebugFPS(nothing): float:fps
GetSample(string:type('MEMORY', 'CPU', 'CPUTEMP', 'GPUTEMP', 'SYSTEMP', 'FANRPM')): integer:current_value_in_percent
(crashes the console, see The patch: adding and deleting fixtures) AddFixtures({'mode'=light_userdata:dmx_mode, 'amount'=integer:amount[, 'undo'=string:undo_text][, 'parent'=light_userdata:handle][, 'insert_index'=integer:value][, 'idtype'=string:idtype][, 'cid'=string:cid][, 'fid'=string:fid][, 'name'=string:name][, 'layer'=string:layer][, 'class'=string:class][, 'patch'={table 1..8: string:address}]}): boolean:success or nothing
ClassExists(string:class_name): boolean:result
IsClassDerivedFrom(string:derived_name, string:base_name): boolean:result
GetClassDerivationLevel(string:class_name): integer:result or nothing
TextInput([string:title[, string:value[, integer:x[, integer:y]]]]): string:value
PopupInput({title:str, caller:handle, items:table:{{'str'|'int'|'lua'|'handle', name, type-dependent}...}, selectedValue:str, x:int, y:int, target:handle, render_options:{left_icon, number, right_icon}, useTopLeft:bool, properties:{prop:value}, add_args:{FilterSupport='Yes'/'No'}}): integer:selected_index, string:selected_value
Confirm([string:title [,string:message [,integer:display_index [,boolean:showCancel]]]]): boolean:result
GetDisplayByIndex(integer:display_index): light_userdata:display_handle
GetRemoteVideoInfo(nothing): integer:wingID, boolean:isExtension
GetUIObjectAtPosition(integer:display_index, {x=integer:x_position,y=integer:y_position}): light_userdata:handle to UI object or nil
DrawPointer(integer:display_index, {x=integer:x_position,y=integer:y_position}, integer:duration in ms)): nothing
WaitObjectDelete(light_userdata:handle to UIObject[, number:seconds to wait]): boolean:true on success, nil on timeout
GetFocus(nothing): light_userdata:display_handle
GetFocusDisplay(nothing): light_userdata:display_handle
GetDisplayCollect(nothing): light_userdata:handle to DisplayCollect
FindBestFocus([light_userdata:handle]): nothing
FindNextFocus([bool:backwards(false)[, int(Focus::Reason):reason(UserTabKey)]]): nothing
CloseAllOverlays(nothing): nothing
GetTopModal(nothing): light_userdata:handle to top modal overlay
GetTopOverlay(integer:display_index): light_userdata:handle to top overlay on the display
WaitModal([number:seconds to wait]): handle to modal overlay or nil on failure(timeout)
SetBlockInput(boolean:block[, boolean:show_info]): nothing
GetBlockInput(nothing): boolean:block_input
FindTexture(string:texture name): light_userdata:handle to texture found
GetScreenContent(light_userdata:handle to ScreenConfig): light_userdata:handle
MessageBox({title:string,[, string:backColor][, integer:timeout (ms)][, boolean:timeoutResultCancel][, integer:timeoutResultID][, string:icon][, string:titleTextColor][, string:messageTextColor] [, boolean:autoCloseOnInput] string:message[, integer:message_align_h(Enums.AlignmentH)][, integer:message_align_v(Enums.AlignmentV)][, integer|lightuserdata:display], commands:{array of {integer:value, string:name[, integer:order]}}, inputs:{array of {string:name, string:value, string:blackFilter, string:whiteFilter, string:vkPlugin, integer:maxTextLength[, integer:order]}}, states:{array of {string:name, boolean:state[, integer:order]}, selectors:{array of {name:string, integer:selectedValue, values:table[, type:integer 0-swipe, 1-radio][, integer:order]} }): {boolean:success, integer:result, inputs:{array of [string:name] = string:value}, states:{array of [string:name] = boolean:state}, selectors:{array of [string:name] = integer:selected-value}}
FSExtendedModeHasDots(light_userdata:handle to UIGrid (or derived), {r, c}:cell): boolean

==========================================
Object API
==========================================

ToAddr(light_userdata:handle,boolean:with_name[, boolean:use_visible_addr]): string:address
Dump(light_userdata:handle): string:information
Addr(light_userdata:handle[, light_userdata:base_handle[, boolean:force_parent-based_address[, boolean:force_commandline_index-based_address]]]): string:numeric_root_address
AddrNative(light_userdata:handle, light_userdata:base_handle[, boolean:escape_names]]): string:numeric_root_address
Index(light_userdata:handle): integer:index
Parent(light_userdata:handle): light_userdata:parent_handle
Count(light_userdata:handle): integer:child_count
MaxCount(light_userdata:handle): integer:child_count
Compare(light_userdata:handle, light_userdata:handle): boolean:is_equal, string:what_differs
Resize(light_userdata:handle, integer:size): nothing
Ptr(light_userdata:handle, integer:index(1-based)): light_userdata:child_handle
CmdlinePtr(light_userdata:handle, integer:index(1-based)): light_userdata:child_handle
Children(light_userdata:handle): {light_userdata:child_handles}
CmdlineChildren(light_userdata:handle): {light_userdata:child_handles}
CurrentChild(light_userdata:handle): light_userdata:current_child or nothing
Create(light_userdata:handle, integer:child_index(1-based)[, string:class[, light_userdata:undo]]): light_userdata:child_handle
Append(light_userdata:handle[, string:class[, light_userdata:undo[, integer:count]]]): light_userdata:child_handle
Acquire(light_userdata:handle[, string:class[, light_userdata:undo]]): light_userdata:child_handle
Aquire(light_userdata:handle[, string:class[, light_userdata:undo]]): light_userdata:child_handle
Delete(light_userdata:handle, integer:child_index(1-based)[, light_userdata:undo]): nothing
Insert(light_userdata:handle, integer:child_index(1-based)[, string:class[, light_userdata:undo[, integer:count]]]): light_userdata:child_handle
Remove(light_userdata:handle, integer:child_index(1-based)[, light_userdata:undo]): nothing
Copy(light_userdata:dst_handle, light_userdata:src_handle[, light_userdata:undo]): nothing
HasParent(light_userdata:handle, handle:object_to_check): nothing
Changed(light_userdata:handle, string:change_level_enum_name): nothing
IsEmpty(light_userdata:handle): boolean:object_is_empty
IsLocked(light_userdata:handle): boolean:object_is_locked
PrepareAccess(light_userdata:handle): nothing
Set(light_userdata:handle, string:property_name, string:property_value[, integer:override_change_level(Enums.ChangeLevel)]): nothing
SetChildren(light_userdata:handle_of_parent, string:property_name, string:property_value[, boolean:recursive (default: false)]): nothing
SetChildrenRecursive(light_userdata:handle_of_parent, string:property_name, string:property_value[, boolean:recursive (default: false)]): nothing
Get(light_userdata:handle, string:property_name[, integer:role(Enums.Roles)]): light:userdata:child or string:property (if 'role' provided - always string)
PropertyCount(light_userdata:handle): integer:property_count
PropertyName(light_userdata:handle, integer:property_index): string:property_name
PropertyType(light_userdata:handle, integer:property_index): string:property_type
PropertyInfo(light_userdata:handle, integer:property_index): {'ReadOnly'=boolean:read_only_flag, 'ExportIgnore'=boolean:export_ignore_flag, 'ImportIgnore'=boolean:import_ignore_flag, 'EnumCollection'=string:enum_collection_name}
IsValid(light_userdata:handle): boolean:result
IsClass(light_userdata:handle): boolean:result
GetClass(light_userdata:handle): string:class_name
GetChildClass(light_userdata:handle): string:class_name
GetAssignedObj(light_userdata:handle): light_userdata:handle
HasEditSettingUI(light_userdata:handle): boolean:result
HasEditUI(light_userdata:handle): boolean:result
GetUIEditor(light_userdata:handle): string:ui_editor_name
GetUISettings(light_userdata:handle): string:ui_settings_name
FindParent(light_userdata:search_start_handle, string:search_class_name): light_userdata:found_handle
Find(light_userdata:search_start_handle, string:search_name[, string:search_class_name]): light_userdata:found_handle
FindRecursive(light_userdata:search_start_handle, string:search_name[, string:search_class_name]): light_userdata:found_handle
FindWild(light_userdata:search_start_handle, string:search_name): light_userdata:found_handle
Import(light_userdata:handle, string:file_path, string:file_name): boolean:success
Export(light_userdata:handle, string:file_path, string:file_name): boolean:success
GetExportFileName(light_userdata:handle[, boolean:camel_case_to_file_name]): string:file_name
Load(light_userdata:handle, string:file_path, string:file_name): boolean:success
Save(light_userdata:handle, string:file_path, string:file_name): boolean:success
CommandCall(light_userdata:handle, light_userdata:dest_handle, boolean:focus_search_allowed(default:true)): nothing
CommandAt(light_userdata:handle): nothing
CommandDelete(light_userdata:handle): nothing
CommandStore(light_userdata:handle): nothing
CommandCreateDefaults(light_userdata:handle): nothing
SetFader(light_userdata:handle, {[float:value[0..100]], [boolean:faderEnabled], [string:token(Fader*)]}): nothing
GetFader(light_userdata:handle, {[string:token(Fader*)], [integer:index]}): float:value[0..100]
GetFaderText(light_userdata:handle, {[string:token(Fader*)], [integer:index]}): string:text
GetLineCount(light_userdata:handle): integer:count
GetLineAt(light_userdata:handle, integer:line_number): string:line_content
HasActivePlayback(light_userdata:handle): boolean:result
HasReferences(light_userdata:handle): boolean:result
HasDependencies(light_userdata:handle): boolean:result
GetReferences(light_userdata:handle): {light_userdata:handle}
GetDependencies(light_userdata:handle): {light_userdata:handle}
InputSetTitle(light_userdata:handle, string:name_value): nothing
InputSetValue(light_userdata:handle, string:value): nothing
InputSetEditTitle(light_userdata:handle, string:name_value): nothing
InputSetAdditionalParameter(light_userdata:handle, string:parameter name, string:parameter value): nothing
InputRun(light_userdata:handle): nothing
InputCallFunction(light_userdata:handle, string:function name[, ...parameters to function]): <depends on function>
InputHasFunction(light_userdata:handle, string:function name): true or nil
InputSetMaxLength(light_userdata:handle, integer:length): nothing
AddListStringItem(light_userdata:handle, string:name, string:value[, {[left={...}][right={...}]}:appearance]): nothing
AddListPropertyItem(light_userdata:handle, string:name, string:value, light_userdata:target handle[,{[left={...}][right={...}]}:appearance]): nothing
AddListNumericItem(light_userdata:handle, string:name, number:value[,light_userdata:base handle[, {[left={...}][right={...}]}:appearance]]): nothing
AddListLuaItem(light_userdata:handle, string:name, string:value/function name, lua_function:callback reference[, <any lua type>:argument to pass to callback[, {[left={...}][right={...}]}:appearance]]): nothing
AddListObjectItem(light_userdata:handle, light_userdata:target object[, (string: explicit name[, {[boolean:appearance],[left={...}][right={...}]}:appearance] | enum{Roles}: role [, :boolean: extended_name[, {[left={...}][right={...}]}:appearance],[string:postNameText])]): nothing
AddListStringItems(light_userdata:handle, table{item={[1]=name, [2]=value}, ...}): nothing
AddListPropertyItems(light_userdata:handle, table{item={[1]=name, [2]=property name, [3]=target handle}, ...}): nothing
AddListNumericItems(light_userdata:handle, table{item={[1]=name, [2]=integer:value}, ...}): nothing
AddListLuaItems(light_userdata:handle, table{item={[1]=name, [2]=value/function name, [3]=callback reference[, [4]=argument of any lua type to pass to callback]}, ...}): nothing
AddListChildren(light_userdata:handle, light_userdata:parent[, enum{Roles}:role]): nothing
AddListChildrenNames(light_userdata:handle, light_userdata:parent[, enum{Roles}:role]): nothing
AddListRecursiveNames(light_userdata:handle, light_userdata:parent[, enum{Roles}:role]): nothing
RemoveListItem(light_userdata:handle, string:name): nothing
ClearList(light_userdata:handle): nothing
SelectListItemByName(light_userdata:handle, string:name_value): nothing
SelectListItemByValue(light_userdata:handle, string:value): nothing
SelectListItemByIndex(light_userdata:handle, integer:index(1-based)): nothing
IsListItemEnabled(light_userdata:handle, integer:index): nothing
SetEnabledListItem(light_userdata:handle, integer:index[, bool:enable(default:true)]): nothing
IsListItemEmpty(light_userdata:handle, integer:index): nothing
SetEmptyListItem(light_userdata:handle, integer:index[, bool:empty(default:true)]): nothing
GetListItemValueStr(light_userdata:handle, integer:index): string:value
SetListItemValueStr(light_userdata:handle, integer:index, string:value): nothing
GetListItemValueI64(light_userdata:handle, integer:index): integer:value
GetListItemName(light_userdata:handle, integer:index): string:name
SetListItemName(light_userdata:handle, integer:index, string:name): nothing
GetListItemAppearance(light_userdata:handle, integer:index): {left={AppearanceData}, right={AppearanceData}}
SetListItemAppearance(light_userdata:handle, integer:index, {[left={...AppearanceData...}][right={...AppearanceData...}]}): nothing
GetListItemAdditionalInfo(light_userdata:handle, integer:index): string:value
SetListItemAdditionalInfo(light_userdata:handle, integer:index, string:value): nothing
GetListItemButton(light_userdata:handle, integer:index): light_userdata:button or nil if not visible
GetListSelectedItemIndex(light_userdata:handle): integer:1-based index
GetListItemsCount(light_userdata:handle): integer:amount of items in the list
FindListItemByValueStr(light_userdata:handle, string:value): integer:1-based index
FindListItemByName(light_userdata:handle, string:value): integer:1-based index
GridGetBase(light_userdata:handle to UIGrid (or derived)): light_userdata:handle to GridBase
GridGetData(light_userdata:handle to UIGrid (or derived)): light_userdata:handle to GridData
GridGetSelection(light_userdata:handle to UIGrid (or derived)): light_userdata:handle to GridSelection
GridMoveSelection(light_userdata:handle to UIGrid (or derived), x, y): nothing
GridGetSelectedCells(light_userdata:handle to UIGrid (or derived)): array of {r, c, r_UniqueId, r_GroupId, c_UniqueId, c_GroupId} cells in the selection
GridGetSettings(light_userdata:handle to UIGrid (or derived)): light_userdata:handle to GridSettings
GridGetDimensions(light_userdata:handle to UIGrid (or derived)): {r, c}
GridGetScrollOffset(light_userdata:handle to UIGrid (or derived)): {v = {index, offset}, h={index, offset}}
GridSetColumnSize(light_userdata:handle to UIGrid (or derived), integer: columnId, integer:size in pixels): nothing
GridGetScrollCell(light_userdata:handle to UIGrid (or derived)): {r, c}
GridGetCellData(light_userdata:handle to UIGrid (or derived), {r, c}:cell): {text, color={text, back}}
GridIsCellVisible(light_userdata:handle to UIGrid (or derived), {r, c}:cell): boolean
GridCellExists(light_userdata:handle to UIGrid (or derived), {r, c}:cell): boolean
GridIsCellReadOnly(light_userdata:handle to UIGrid (or derived), {r, c}:cell): boolean
GridScrollCellIntoView(light_userdata:handle to UIGrid (or derived), {r, c}:cell): nothing
GridGetCellDimensions(light_userdata:handle to UIGrid (or derived), {r, c}:cell): {x, y, w, h}
GridGetParentRowId(light_userdata:handle to UIGrid (or derived), integer: rowId): parent row id (integer) or nil (if there's no parent)
GridsGetExpandHeaderCell(light_userdata:handle to UIGrid (or derived)): {r, c} or nil
GridsGetExpandHeaderCellState(light_userdata:handle to UIGrid (or derived)): boolean or nil
GridsGetLevelButtonWidth(light_userdata:handle to UIGrid (or derived), {r, c}:cell): width in pixels or nil
GridsGetColumnById(light_userdata:handle to UIGrid (or derived), integer: columnId): column index or nil (if there's no such visible column)
GridsGetRowById(light_userdata:handle to UIGrid (or derived), integer: rowId): row index or nil (if there's no such visible row)
GetOverlay(light_userdata:handle to UIObject): light_userdata:overlay_handle
GetDisplay(light_userdata:handle to UIObject): light_userdata:display_handle
GetDisplayIndex(light_userdata:handle to UIObject): integer:display_index
GetScreen(light_userdata:handle to UIObject): light_userdata:handle
GetUIChildrenCount(light_userdata:handle to UIObject): integer:count
ClearUIChildren(light_userdata:handle to UIObject): nothing
GetUIChild(light_userdata:handle to UIObject, integer:index(1-based)): light_userdata:handle to UIObject
UIChildren(light_userdata:handle to UIObject): {light_userdata:child_handles}
WaitInit(light_userdata:handle to UIObject[, number:seconds to wait[, bool:force to re-init, default - false]]): boolean:true on success, nil on timeout or if object doesn't exist
WaitChildren(light_userdata:handle to UIObject, integer:expected amount of children[, number:seconds to wait]): boolean:true on success, nil on timeout or if object doesn't exist
HookDelete(light_userdata:handle to UIObject, function:callback to invoke on deletion[, any:argument to pass by]): boolean:true on success, nil on failure
IsVisible(light_userdata:handle to UIObject): bool:is visible
IsEnabled(light_userdata:handle to UIObject): bool:is enabled
ShowModal(light_userdata:handle, callback:function): nothing
SetPositionHint(light_userdata:handle, integer:x, integer:y): nothing
ScrollIsNeeded(light_userdata:handle, integer:scroll type (see 'ScrollType' enum)): boolean:true if scroll of the requested type is needed
ScrollDo(light_userdata:handle, integer:scroll type (see 'ScrollType' enum), integer:scroll entity (item or area, see 'ScrollParamEntity' enum), integer:value type (absolute or relative, see 'ScrollParamValueType' enum), number: value to scroll (items - 1-based), boolean: updateOpposite side): boolean:true scroll
ScrollGetInfo(light_userdata:handle, integer:scroll type (see 'ScrollType' enum)): {index(1-based), offset, visibleArea, totalArea, itemsCount, itemsOnPage} or nil
ScrollGetItemSize(light_userdata:handle, integer:scroll type (see 'ScrollType' enum), integer:1-based item idx): integer:size of the item of nil
ScrollGetItemOffset(light_userdata:handle, integer:scroll type (see 'ScrollType' enum), integer:1-based item idx): integer:offset of the item or nil
ScrollGetItemByOffset(light_userdata:handle, integer:scroll type (see 'ScrollType' enum), integer:offset): integer:1-based item index
SetContextSensHelpLink(light_userdata:handle to UIObject, string:topic name): nothing
UILGGetColumnWidth(light_userdata:handle to UILayoutGrid, integer:index): integer:size
UILGGetRowHeight(light_userdata:handle to UILayoutGrid, integer:index): integer:size
UILGGetColumnAbsXLeft(light_userdata:handle to UILayoutGrid, integer:index): integer:x
UILGGetColumnAbsXRight(light_userdata:handle to UILayoutGrid, integer:index): integer:x
UILGGetRowAbsYTop(light_userdata:handle to UILayoutGrid, integer:index): integer:y
UILGGetRowAbsYBottom(light_userdata:handle to UILayoutGrid, integer:index): integer:y
OverlaySetCloseCallback(light_userdata:handle to Overlay, callbackName:string[, ctx:anything]): nothing
FSExtendedModeHasDots(light_userdata:handle to UIGrid (or derived), {r, c}:cell): boolean
