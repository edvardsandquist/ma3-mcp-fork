# MA3-MCP

An MCP server that lets an AI agent work in a grandMA3 show **next to the person who is programming it**.

This is a fork of [Pahegi/ma3-mcp](https://github.com/Pahegi/ma3-mcp). The tools kept their names and
arguments. What changed is how they work: an agent builds cues without touching the stage, checks what was
really stored, and stops before it gets in the way of the operator.

> ⚠️ **Not tried in a session with several stations yet, and not with real DMX output.** It was tested on grandMA3 onPC 2.5.1, with an operator and an
> agent as two users of one station. Do the [live check](#check-it-on-your-console-first) on a rig that nobody needs
> before you program a real show with it. It is made for programming, not for running a show: start the plugin when you
> program, and stop it after that. Use it at your own risk.

## How the show is protected

| What could go wrong | What happens |
|---|---|
| An edit is visible on stage | Cues are built in Preview, which has a programmer without output. The live programmer is not used. |
| The agent starts something | It is told to run playback and move faders only when you ask for it. You can also [lock them](#at-the-console). |
| "Cue stored", but the cue is empty | Every cue is read back and compared with what it should hold, links to presets included. |
| MA3 does not answer | The error says whether the command was never sent or may still run, and `ma3_check_command` finds out what became of it. No command runs twice, and nothing runs that was written before the plugin was started. |
| The agent overwrites your work | It has to read a cue before it changes it. If you changed the cue since then, the edit stops. |
| You both set the same channel | MA3 keeps only one value per channel, for all users together, and throws the other one away. The agent's tools stop before that happens, in the live programmer and in Preview. |
| You step through the cues while the agent works | That stops nothing. When an edit reaches the cue you are in, also by tracking, you see it on stage, and the answer of the agent says so. |
| The agent takes away the cue you are in | A cue is not deleted, replaced or moved to another place while a sequence is in it. The agent does the rest first. New numbers in the same order are fine. |
| The edit was a mistake | Before values change or a cue is deleted, the old cue is copied to the sequence "MCP Backup". Old names, times and triggers are in the change log. `ma3_undo_change` takes back what the change did and nothing else. It stops if you worked on the same things after that. |
| Values are left behind | The Preview programmer is cleared after every edit, also after an error. If the console stops in the middle, the next edit waits for `ma3_recover`. |
| Two agents work at the same time | They take turns, and only one of them can use the live programmer. |
| The plugin runs at your station by mistake | It runs on one station only, and it stops changing things when somebody else logs in there. |
| The rig is changed by accident | The agent is told to change the patch and to clone only when you asked for it, and to show you a dry run first. Before fixtures are added or deleted and before cloning, the show is saved. You can also [lock all of this](#at-the-console). |
| Values in your programmer get lost | Adding and deleting fixtures stops while anybody has values in the programmer, because MA3 can change which of them are active. |
| A preset, group or sequence is deleted that something uses | The agent is told what uses it. Presets and groups move to a free slot as "MCP Backup", sequences are copied, so an undo can bring them back. |
| Another show is opened | The next change is refused, and the agent is told which show is open now. What it had read before does not count any more. |

## Set up

### 1. A user for the agent

Agents work as the user who is logged in at the station where the plugin runs. Give that station a user of its own
**with a user profile of its own** ([manual](https://help.malighting.com/grandMA3/2.5/HTML/user_create.html)). The users
that come with a new show all have the same profile.

Programmer, selection and Preview belong to the profile. With a shared one, an agent would clear and store what somebody
else is working on. In a session it therefore cannot program anything, or send raw commands, while another user has the
same profile. If you are certain that nobody works as that other user, you can allow it:

```text
SetGlobalVariable "MCP_SHARED_PROFILE" "yes"
```

### 2. The plugin

1. Copy it into the folders of grandMA3 on that station:

   ```bash
   cp .env.example .env     # only needed when the paths are not the usual ones
   ./deploy.sh --copy
   ```

   By hand: `plugin/mcp_server.lua` and `plugin/MCP Server.xml` go to
   `MALightingTechnology/gma3_library/datapools/plugins/mcp_server/`, and `MCP Server.xml` also to
   `.../datapools/plugins/`.

2. Import it into the show, once, as a user with Admin or Setup rights. Take any free number instead of 1, or edit an
   empty field of the plugin pool and tap *Import*.

   ```text
   Import Plugin Library "MCP Server.xml" At Plugin 1
   ```

   The command line may answer "Failed" although it worked. Look into the plugin pool.

3. Start it at the station of the agent, logged in as the agent's user, and not at your own station. Do this again
   whenever the show was loaded.

   ```text
   Plugin "MCP Server"
   ```

4. Make yourself a stop button. This stores four macros from number 901 on, one for each [mode](#at-the-console). They
   work on every station. Take another number if these are not free.

   ```text
   Plugin "MCP Server" "macros=901"
   ```

### 3. The MCP server

It needs Python 3.11 or newer and [Poetry](https://python-poetry.org).

```bash
poetry install --without dev
```

Put the name of the agent's user into `.env`. If somebody starts the plugin at the wrong station, nothing is run:

```bash
MA3_USER=MCP
```

**Claude Code**

```bash
claude mcp add grandMA3 -- poetry -C /path/to/ma3-mcp-fork run ma3-mcp
```

**Claude Desktop**, in `claude_desktop_config.json`

```json
{
  "mcpServers": {
    "grandMA3": {
      "command": "poetry",
      "args": ["-C", "/path/to/ma3-mcp-fork", "run", "ma3-mcp"]
    }
  }
}
```

**VS Code**: open this folder, the settings are included.

Then ask the agent to call `ma3_status` and `ma3_whoami`. They show the mode, and the user, station and show file it
works with.

### When the console is another computer

Server and plugin talk through files in one folder: `/Users/Shared/MA3` on a Mac, `C:/ProgramData/MA3` on Windows.
Share that folder on the station that runs the plugin, connect to it where the MCP server runs, and name it in `.env`:

```bash
MA3_IPC_DIR=/Volumes/MA3
```

Whoever can write to that folder can control the console within the current mode, so do not share it with everybody.

## At the console

Starting the plugin gives agents the permission for everything, so there is nothing to type after it. You can take some
of it away until the next start, and they cannot raise it themselves. This works on every station in the session, also while
an agent is working:

| Mode | Command | Agents may |
|---|---|---|
| off | `SetGlobalVariable "MCP_MODE" "off"` | do nothing. A running edit stops and cleans up. |
| read | `SetGlobalVariable "MCP_MODE" "read"` | look at everything |
| program | `SetGlobalVariable "MCP_MODE" "program"` | also change cues, sequences, groups, presets and positions, use their own programmer and assign free executors |
| full | `SetGlobalVariable "MCP_MODE" "full"` | also run playback, move faders and send any command. **Every start of the plugin sets this.** |

**Changes to the rig** can be locked on their own: DMX addresses, DMX inverts and offsets, adding and deleting fixtures,
fixture types and cloning. A dry run still works then, and in the mode "full" raw commands can still change addresses.

```text
SetGlobalVariable "MCP_SETUP" "no"
SetGlobalVariable "MCP_SETUP" "yes"
```

In every mode they can clear their own live programmer, so that nothing of theirs has to stay on stage.

At the station of the agent:

| Command | |
|---|---|
| `Plugin "MCP Server" "status"` | version, mode, user, last change |
| `Plugin "MCP Server" "stop"` | stops the plugin |
| `Plugin "MCP Server" "dir=<folder>"` | starts it with another exchange folder |

- For every edit that station switches to Preview for a moment, and for every picture it shows the 3D view.
  Do not work there by hand meanwhile. If `Oops` answers
  "Not possible at the moment", an edit is running: try again when it is done.
- All changes are printed in the command line history and written to `mcp_changes.log` in the exchange folder.
- The copies in "MCP Backup" (sequence 9900 or the next free number) add up. You can delete the sequence at any time;
  changes from before that cannot be undone any more. The same goes for groups, presets and appearances from number 9001
  on, and for sequences called "MCP Backup of ...". Do not delete a preset there that cues still use.
- If the agent says that it needs `ma3_recover`, an edit was interrupted. Its values are in the Preview programmer of
  the agent's user and do nothing on stage.

## What MA3 2.5.1 does

All of this was measured on onPC 2.5.1. It also matters when no agent is around.

- **Copying a cue can stop all playback.** This happens when one part of a cue has the absolute value of a channel and
  another part the relative one, for example a position in part 0 and a movement in part 1. After a few copies of such a
  cue as a whole (`Copy Cue 5 At 6`), nothing that sequences play reaches the stage any more, until onPC is started again.
  Copying part by part is safe (`Copy Cue 5 Part 0 At Cue 6 Part 0`). This server only does that, and it refuses raw
  commands that would copy such a cue as a whole.
- **A channel belongs to whoever set it last.** If you set the dimmer of a fixture that somebody else has in their
  programmer, theirs is gone, also after you clear yours. This includes attributes that go along, like tilt with pan.
- **`Oops` takes back the whole cue.** After an edit by the agent, `Oops` at its station puts the cue back as it was
  before, and what you stored in it since then is lost without a word. `ma3_undo_change` stops in that case.
- **Tracking breaks make MA3 write into cues.** When a cue changes, the old values go into the next cue with a tracking
  break, and sometimes into a cue in front of it. After copying a cue MA3 does not do that, so the break does not help then.
- **`SaveShow /NoConfirmation` saves another show.** MA3 takes the option for the name, and you go on working in a new show
  called "NoConfirmation". `SaveShow "name of the show" /NoConfirmation` is right.
- **A wrong DMX address unpatches the fixture.** `Set Fixture 1 Property "Patch" "1.513"` answers "Illegal value", and the old
  address is gone. MA3 also puts two fixtures on one address without a word.
- **Moving a cue to a number that is taken** answers OK and pushes the other cue to the next thousandth (3 becomes 3.001).
- **`AddFixtures` of the Lua API can crash the console.** This matters if you write plugins. This server does not use it.

## Tools

Agents get the rules for these tools from the server: read first, prefer presets, build cues in Preview, leave the live
programmer alone. `sequence=0` means the sequence that is selected at the station of the agent.

**Change cues without touching the stage**

| Tool | |
|---|---|
| `ma3_apply_preset_to_cue` | Put a preset into a cue. The cue stays linked to the preset. |
| `ma3_set_cue_values` | Put attribute values into a cue. |
| `ma3_program_cues` | Build several cues, or one with several looks or parts, in one go. |
| `ma3_set_cue_timing` | Times and name. |
| `ma3_set_cue_trigger` | Go, Time, Follow, Sound or BPM. |
| `ma3_delete_cue` | Delete a cue, with a backup. |
| `ma3_get_change_log` | What was changed through this server. |
| `ma3_undo_change` | Take back one of these changes. This works for an undo, too. |

With `dry_run=True` a change is only checked: the result shows what would happen, and which later cues would look
different because of tracking. With `allow_live=False` it stops when it would change the stage now. With `cue_only=True` the first three keep the next cue as it is, and with it the ones
behind it. If one of those looks different all the same, for example because of a tracking distance, the result says so.

**Effects**

| Tool | |
|---|---|
| `ma3_get_recipes` | The recipe lines of a cue or a preset: group, preset, and how the values are spread. |
| `ma3_set_recipe` | Add a recipe line to a cue or change one: phase, speed, delay, fade, wings, blocks, groups, MAtricks. |
| `ma3_delete_recipe` | Delete a recipe line and the values that it makes. |
| `ma3_store_phaser` | Store an effect as a new universal phaser preset. |
| `ma3_list_matricks` | The MAtricks in the pool. |

An effect that the agent builds is an ordinary recipe, so you can change it in the recipe editor. A new line takes the place
of values that were stored in the cue by hand. The answer says how many, and an undo brings them back.

**Sequences and the order of cues**

| Tool | |
|---|---|
| `ma3_move_cues` | Move cues to another place, or give them new numbers ("1 Thru" in steps of 5). |
| `ma3_copy_cues` | Copy cues, also into another sequence. |
| `ma3_create_sequence` | An empty sequence, or a copy of another one. |
| `ma3_set_sequence` | Name and settings: tracking, wrap around, priority, restart mode, speed master and so on. |
| `ma3_delete_sequence` | Delete a sequence. A complete copy stays. |

Macros and commands that name a cue by its number are not changed. The answer lists them. After a move, older changes of that
cue can only be undone once the move is undone.

**Groups and presets**

| Tool | |
|---|---|
| `ma3_store_group` | Create a group, or add, replace or remove fixtures. It keeps their order. |
| `ma3_store_preset` | Create a preset or change its values, in Preview. Lists the cues that follow it. |
| `ma3_label_object` | Name and color of a group or a preset. |
| `ma3_copy_object` | Copy a group or a preset. |
| `ma3_delete_object` | Take a group or a preset out of its place. An undo brings it back with all links. |

Every cue follows a changed preset, also the one on stage at that moment, and so do values in a programmer.

**Patch and positions**

| Tool | |
|---|---|
| `ma3_get_patch` | Names, types, modes, addresses, inverts, offsets, layers and notes. How full each universe is, and which fixtures overlap. |
| `ma3_find_addresses` | The next free addresses where fixtures fit one after the other. |
| `ma3_set_patch` | Names, notes, addresses, inverts and offsets of fixtures that exist. Can swap addresses. |
| `ma3_list_fixture_types` | Fixture types of the show with their modes, and what the library has. |
| `ma3_import_fixture_type` | Get a fixture type from the library into the show. |
| `ma3_add_fixtures` | Add fixtures: type, amount, first ID, address. Never replaces anything. |
| `ma3_delete_fixtures` | Delete fixtures, after telling what uses them. **No undo.** |
| `ma3_get_positions` | Where fixtures are in the 3D space, and how they are turned. |
| `ma3_set_positions` | Move or turn fixtures, to a value or by an amount. |
| `ma3_arrange_fixtures` | Place fixtures in a line, a grid, a circle or an arc. |
| `ma3_clone` | Give fixtures the same programming as others, in groups, worlds, presets and cues. |

- Close the patch menu on all stations. MA3 lets only one user at a time change the patch, and the tools stop while it is open.
- After fixtures or types were added or deleted, MA3 may not show in layouts which fixture an element belongs to, until the show
  is loaded again. The layouts themselves keep it.
- **Deleted fixtures cannot be brought back**, not even with Oops. The show is saved under its own name right before, and
  loading it is the only way back, so do not save over it. Their multipatch fixtures go along. Adding fixtures and cloning also save the show first.
- A new address counts at once, also for fixtures that are on stage. They can jump or go dark then.
- Moving a fixture changes the 3D picture, and the light only where fixtures are aimed by XYZ values.
- Only fixtures with an ID can be moved. Positions in a grouping fixture, like a truss, are relative to it.
- A clone keeps what the target has already, unless the agent asks for something else. It can only be undone as long as
  it is the last thing that was done at the station of the agent. After that the saved show is the way back.

**See the light**

| Tool | |
|---|---|
| `ma3_look` | A picture of the 3D view: a cue, or the stage as it is now. |
| `ma3_record` | A film of the 3D view as MP4, with an overview picture: cues one after the other, or the stage as it is now. |

More about these [below](#pictures-and-films-of-the-3d-view).

**State**

| Tool | |
|---|---|
| `ma3_status` | Is the console there, which mode, does something need attention? |
| `ma3_whoami` | User, profile, station, session, and who shares the profile. |
| `ma3_check_command` | What became of a command after a timeout. |
| `ma3_recover` | Clean up after an interrupted edit. |

**Read the show**

| Tool | |
|---|---|
| `ma3_get_sequence_overview` | The cues of a sequence, or a range of them. |
| `ma3_get_cue_values` | The fixture values stored in a cue, on request with everything that tracks in. |
| `ma3_get_cue_contents` | Name, times, trigger, command and parts of a cue. |
| `ma3_get_sequence_status`, `ma3_get_current_cue` | Is it running, and in which cue? |
| `ma3_list_presets`, `ma3_get_preset_usage` | Presets, and the cues that use one. |
| `ma3_list_groups`, `ma3_list_fixtures`, `ma3_list_attributes` | What there is to work with. |
| `ma3_get_attribute`, `ma3_get_fixture_value`, `ma3_get_fixture_status` | Programmer values and DMX output of a fixture. |
| `ma3_list_executors` | What is on the executors of a page. |
| `ma3_query`, `ma3_get_property`, `ma3_get_all_properties`, `ma3_list_children` | Any other object. |

**Live programmer: visible on stage at once**

| Tool | |
|---|---|
| `ma3_select`, `ma3_get_selection` | Select fixtures. |
| `ma3_set_attribute`, `ma3_set_attribute_single`, `ma3_set_color`, `ma3_set_position` | Set values. |
| `ma3_list_programmer`, `ma3_list_programmer_detailed` | Every value in it, whether the fixture is selected or not. |
| `ma3_store_cue`, `ma3_store_cue_part` | Store it, then read the cue back. |
| `ma3_clear_programmer` | Clear it. |

**Executors and playback**

| Tool | |
|---|---|
| `ma3_assign_to_executor`, `ma3_label_executor` | Stops when something else is on the executor. A label renames the sequence itself. |
| `ma3_playback`, `ma3_goto_cue`, `ma3_executor_go`, `ma3_executor_fader` | Only when you ask for it. Need the mode "full". |
| `ma3_command` | Raw commands. Selecting, `At` and `ClearAll` always work, everything else needs the mode "full". |

## Pictures and films of the 3D view

The agent can look at what it has built. There is nothing to set up: the plugin does it at the station of the agent.

1. It remembers what is on the screen of that station, and opens a 3D view there.
2. It puts the cue into Preview, so the stage does not change, and waits until the fade is complete.
3. MA3 itself takes the picture, and the plugin puts the old view back. A picture takes one to five seconds, mostly for
   the fade of the cue. Your own station does not show any of this.

- The fixtures need their positions in the patch. Without them the 3D view cannot show what the light looks like.
- Cameras: `front`, `front left`, `left`, `back`, `top` and so on fit the rig into the picture by themselves. Or name a
  camera from the pool of the agent's user, for example from the seat of the operator.
- A cue is shown with everything that tracks in, but alone: not together with other sequences that are running. Without a
  cue number the picture shows the stage as it is, with everything.
- Screen 1 of that station has to be open. With `screen=2` it uses another one.
- The mode has to be "program" or "full".

**Films** are saved to `~/Movies/MA3 MCP` (`~/Videos/MA3 MCP` on Windows and Linux), or to `MA3_VIDEO_DIR`. They stay there until you
delete them. MA3 delivers 10 to 15 pictures per second, which is enough for fades, movement and most effects, but not
for fast strobes. All cues together can take 60 seconds.

Not every AI model can watch a video. The one that builds the cues gets the overview, nine pictures from the film, and can
hand the MP4 to another model that watches it. This was tried with GPT-6.3 Astra in Codex, which recognized three
cues in a clip and when they changed. You can ask for it like this:

> Record cues 2 and 4, then let Astra watch the video and tell you what the light does.

The picture comes from the renderer of MA3. It is good for checking positions, colors, timing and what is dark, but it is
not a photo of your stage.

## Settings

Environment variables, or a file `.env` in this folder ([example](.env.example)):

| Name | Default | |
|---|---|---|
| `MA3_IPC_DIR` | `/Users/Shared/MA3`, `C:/ProgramData/MA3` | Exchange folder, as seen from the MCP server |
| `MA3_USER` | | The MA3 user that agents work as. With any other user nothing is run. |
| `MA3_TIMEOUT` | `5` | Seconds without a sign of life from the console before a tool gives up |
| `MA3_VIDEO_DIR` | `~/Movies/MA3 MCP`, `~/Videos/MA3 MCP` | Where `ma3_record` saves its films |
| `MA3_CLIENT_NAME` | name of the MCP client | Name in the change log |
| `MA3_PLUGIN_DIR`, `MA3_LIBRARY_DIR` | in `~/MALightingTechnology`, newest version | For `deploy.sh`: where the plugin is copied to |
| `MA3_PLUGIN_NAME` | `MCP Server` | For `deploy.sh`: its name in the plugin pool |
| `MA3_OSC_HOST`, `MA3_OSC_PORT` | `127.0.0.1`, `8000` | For `deploy.sh`: OSC input of the station that runs it |

## Check it on your console first

This was measured on one computer with onPC 2.5.1: Preview does not reach the stage or the operator's programmer, and
cues come back as they were stored. Recipes, sequences, groups, presets, the patch, positions and cloning were tried there one
after the other, with undo. More than 150 random edits, each with undo and redo, did what the tools said, except
where MA3 itself [damaged values](#what-it-cannot-do). These things were not tried:

- a session with two stations, where the operator and the agent sit at different ones. Every picture is stored in the show
  for a moment, so a film may cause traffic in the session,
- pictures of a large rig, and from a console instead of onPC,
- real fixtures and DMX output. That onPC had no parameters, so new addresses and inverts were only read back from the patch,
- large shows: reading a big patch, cloning or finding out what uses a preset can take many seconds there,
- a server that reaches the exchange folder over the network,
- other versions of MA3.

The live check asks for the name of the show before it starts. Then it puts a few dimmers into Preview, and stops if
anything on stage follows. From there on it works in a sequence of its own (9990, which must be free), looks before and
after every step where the output of each channel comes from, and deletes its cues at the end. Release, tracking
distances and tracking breaks are only tried in the [mode](#at-the-console) "full". With `--operator` it also tells the
person at the other station what to type.

```bash
poetry run python -m ma3_mcp.test_endpoints                       # explains the options, does nothing
poetry run python -m ma3_mcp.test_endpoints --live                # step by step
poetry run python -m ma3_mcp.test_endpoints --live --operator     # with somebody at the other station
```

The results are in `ma3_live_check.json`, with the raw data that is needed to adapt the plugin if your console behaves
differently. The file contains names from your show.

## What it cannot do

- **Always say whose values are in the live programmer.** MA3 only tells that while a value is on stage. In Blind, or
  under a playback with a higher priority, it is marked "unknown".
- **Notice every change of a cue.** It compares values, presets, name, times, trigger, command, and how the values
  track, but not notes, for example.
- **Foresee everything that reaches the stage.** It follows tracking, but not Move in Black: an edit to a later cue can
  still move dark fixtures now, and the answer does not tell it. Where it cannot know what the console will do, it says that
  the edit "could" change something. A tracking break with a filter that has rules is such a case.
  In rare combinations, for example a tracking distance that has ended and a new first cue with Cue Only, the forecast
  misses a later cue. The answer after the edit names it.
- **Notice a cue that you start in the very moment in which it is deleted.** MA3 only shows the start a moment later.
- **Always take back what MA3 wrote into other cues.** With Cue Only or a tracking break MA3 writes old values into a later
  cue. An undo takes them out again. If MA3 damages other values of that cue on the way, which can happen in cues with
  several parts, the cue is put back as it was, and the answer says that these values are still there.
- **Change every kind of effect.** Phaser presets are only ever new and universal. The recipe lines inside a preset and the
  MAtricks in the pool can be read but not changed.
- **Undo everything.** Raw commands, executors, labels of executors and deleted fixtures cannot be undone, and a clone only right after
  it. After fixtures were deleted, earlier changes to cues can often not be undone any more.
- **Do everything in the patch.** Types with several DMX breaks are added without an address, fixtures without an ID cannot be
  changed, and multipatch fixtures cannot be created or moved in 3D.
- **Check raw commands.** They are not verified, backed up or logged.

## Updating

Install the plugin and the server together: copy the plugin again (`./deploy.sh --copy`), import it, and start it. Since
0.3.0 the server needs one more package, so run `poetry lock` and `poetry install --without dev` in this folder. It brings
its own ffmpeg, nothing else has to be installed.

**Since 0.5.0** every start of the plugin sets the mode "full" and unlocks the setup, and edits go on when they reach the cue
on stage. Macros that did this before are not needed any more. `ma3_delete_sequence` has no `allow_live` any more.

## Coming from the original version

- Install the plugin and the server together. Each of them refuses to work with an old counterpart.
- In a folder where the original version was installed, run `poetry lock` before `poetry install`.
- The old plugin has no stop command. Delete it from the pool, import the new one, save the show, load it again, then
  start the plugin.
- Agents cannot program in a session while their user shares a profile with [another user](#1-a-user-for-the-agent).
- Existing cues must be read before they are changed, or the call needs `override=True`.
- An argument that a tool does not have is refused. Before, it was ignored.
- Without a sequence number, `ma3_get_cue_contents`, `ma3_get_sequence_status` and `ma3_get_sequence_overview` now use the
  selected sequence like all other tools. That was sequence 1 before. `ma3_playback` still uses sequence 1.
- Problems are errors now, not texts that look like a result.
- In Python, `cmd()` is still there and raises `MA3Error`. `send()` is gone.

## Development

```
ma3_mcp/
├── server.py           the tools
├── ma3_comm.py         requests, answers, and the lock between several clients
├── pictures.py         makes PNG and MP4 files of what MA3 exports
├── render.py           puts values into a readable form
├── config.py           settings
├── errors.py           MA3Error
└── test_endpoints.py   the live check
plugin/
├── mcp_server.lua      runs inside grandMA3 and does the work
└── MCP Server.xml      for the import
tests/
├── fake_ma3.py         the simulated console
├── area_*.py           how it behaves for groups, recipes, positions, the patch, sequences and clones
└── test_*.py
```

```bash
poetry install
poetry run pytest                   # never talks to a console
MA3_LUA=5.4 poetry run pytest       # with the Lua of earlier console versions
```

The tests run the real plugin in Lua against `fake_ma3.py`, which has several users, programmers, Preview, tracking,
playback and stage output. It behaves like onPC 2.5.1 in more than 30,000 recorded edits.

`./deploy.sh` copies the plugin, reloads all plugins over OSC and starts it again. That interrupts every plugin in the
show, so ask first. It only works for a plugin that is set to *Installed*
([forum](https://forum.malighting.com/forum/thread/68211-grandma3-vscode-workflow/)).

### How server and plugin talk

| File in the exchange folder | |
|---|---|
| `mcp_command.txt` | One request, with its length and a checksum. The plugin takes it and empties the file. If nobody takes it in time, the server removes it, so that it does not run later. |
| `mcp_response.txt` | The answer. During a long edit it shows every second that the plugin is still working. |
| `mcp_client.lock` | The MCP client whose turn it is. |
| `mcp_frame_*.xml`, `mcp_view.xml` | Pictures and the 3D view, only for a moment. |
| `mcp_plugin.txt` | The station that runs the plugin. |
| `mcp_state.json` | Not empty while an edit is in Preview, for `ma3_recover`. |
| `mcp_changes.log` | One line of JSON before and after every change. |

Notes about the Lua API and traps of the console are in
[.github/copilot-instructions.md](.github/copilot-instructions.md).

## License

[GNU Affero General Public License v3.0 or later](LICENSE), like the
[original](https://github.com/Pahegi/ma3-mcp) by Paul Hermann.

If you run a modified version of this software to provide a service over a network, you must make the complete
corresponding source code available to the users of that service.
