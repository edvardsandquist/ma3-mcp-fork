# Adding and deleting fixtures

## Rows for the table of tools

| Tool | |
|---|---|
| `ma3_list_fixture_types` | Fixture types of the show with their modes and DMX addresses, and what the library has |
| `ma3_import_fixture_type` | Get a fixture type from the library into the show |
| `ma3_add_fixtures` | Add fixtures to the patch: type, amount, first ID, address. Never replaces anything |
| `ma3_delete_fixtures` | Delete fixtures, after telling which groups, presets and cues use them. **No undo** |

## What the operator should know

- All of this needs the setup permission (`SetGlobalVariable "MCP_SETUP" "yes"`). A dry run does not.
- **Deleted fixtures cannot be brought back**, not by the agent and not with Oops. The values in cues and presets and the places in
  groups are gone, also when the same fixture is added again. The show is saved right before (`save_show`), and loading that file is
  the only way back. Do not save over it.
- Adding can be undone as long as nobody has used or changed the new fixtures.
- Nobody may have the patch menu open: MA3 lets only one user at a time change the patch. The agent has it open for a moment only.
- Values in the programmer of anybody stop these tools. When the patch changes, MA3 activates more of them (see below). Store or clear
  them first. The agent can go on with `allow_live`, but then look at what you store next.
- New fixtures are at the origin of the 3D view, and in no group. Types with several DMX breaks can only be added without an address.
- Layouts are searched by the names of the fixtures, so another fixture with the same name counts as well.
- After fixtures were deleted, earlier changes of cues can often not be undone any more: the console numbers its channels anew, and
  the agent stops instead of writing to the wrong fixtures.

## What was measured on onPC 2.5.1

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
