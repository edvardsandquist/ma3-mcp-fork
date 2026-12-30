"""What agents may do, how the operator controls it, and playback."""

import pytest
from conftest import build_show, call, change_log, error, play
from fake_ma3 import Console

from ma3_mcp import server
from ma3_mcp.errors import MA3Error


def set_mode(console, mode):
    """From the station of the operator, for example with a macro."""
    assert console.operator.cmd(f'SetGlobalVariable "MCP_MODE" "{mode}"') == "OK"


READING = [
    (server.ma3_whoami, ()), (server.ma3_list_fixtures, ()), (server.ma3_get_cue_values, (1,)), (server.ma3_get_sequence_overview, ()),
    (server.ma3_list_programmer, ()), (server.ma3_get_change_log, ()),
]
PROGRAMMING = [
    (server.ma3_select, ("1",)), (server.ma3_set_attribute, ("Dimmer", 50)), (server.ma3_apply_preset_to_cue, ("4.1", "1", 10)),
    (server.ma3_set_cue_timing, (1, 0, 2)), (server.ma3_assign_to_executor, ("Sequence", 1, 1, 201)), (server.ma3_command, ("Fixture 1",)),
    (server.ma3_undo_change, ("unknown",)), (server.ma3_recover, ()),
]
PLAYBACK = [
    (server.ma3_goto_cue, (2,)), (server.ma3_playback, ("go",)), (server.ma3_executor_go, (1, 201)), (server.ma3_executor_fader, (1, 201, 50)),
    (server.ma3_command, ("Go+ Sequence 1",)), (server.ma3_command, ("LoadShow \"other\"",)),
]


@pytest.fixture
def ready(console):
    """Everything that the tools above need."""
    console.operator.cmd("Assign Sequence 5 At Page 1.201")
    console.sequence(5).start(None)
    call(server.ma3_get_sequence_overview)
    console.commands.clear()
    console.stage_changes.clear()
    return console


# ---- modes ------------------------------------------------------------------------------


@pytest.mark.parametrize("mode, reading, programming, playback", [
    ("off", False, False, False), ("read", True, False, False), ("program", True, True, False), ("full", True, True, True),
    ("", True, False, False), ("Fulll", True, False, False),
])
def test_modes(ready, mode, reading, programming, playback):
    call(server.ma3_assign_to_executor, "Sequence", 1, 1, 201, override=True)
    set_mode(ready, mode)
    ready.commands.clear()
    ready.stage_changes.clear()
    for tools, allowed in ((READING, reading), (PROGRAMMING, programming), (PLAYBACK, playback)):
        for tool, args in tools:
            if tool is server.ma3_whoami or "LoadShow" in str(args) and allowed:
                continue  # whoami always works; the fake console cannot load a show
            if allowed:
                try:
                    call(tool, *args)
                except MA3Error as e:
                    assert e.code == "not_found", tool.__name__
            else:
                e = error(tool, *args)
                assert (e.code, e.ran) == ("locked", "no"), tool.__name__
                assert 'Only the person at the console can change this: SetGlobalVariable "MCP_MODE" "' in str(e)
    if not programming:
        assert ready.sent() == []
    if not playback:
        assert [c for c in ready.stage_changes if not c.startswith("SetProgPhaser")] == []


def test_status_and_whoami_work_in_every_mode(console):
    set_mode(console, "off")
    r = call(server.ma3_status)
    assert (r["mode"], r["allowed"]) == ("off", "agents are switched off; only ma3_clear_programmer works")
    assert call(server.ma3_whoami)["user"] == "MCP"


@pytest.mark.parametrize("mode", ["off", "read", "", "program", "full"])
@pytest.mark.parametrize("tool, args", [(server.ma3_clear_programmer, ()), (server.ma3_command, ("ClearAll",)), (server.ma3_command, (" clearall ",))])
def test_clearing_works_in_every_mode(console, mode, tool, args):
    """An agent that was stopped can still take its values off the stage."""
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    assert console.agent.live == {(1, "Dimmer"): 50}
    set_mode(console, mode)
    call(tool, *args)
    assert console.agent.live == {}


def in_the_middle(console, action):
    """Runs action when some of the ten dimmers are set, but not all of them."""
    def look():
        if 3 <= len(console.agent.live) < 10 and look in console.on_frame:
            console.on_frame.remove(look)
            action()

    console.seconds_per_read = 0.01
    console.on_frame.append(look)


def test_the_operator_stops_the_agent_while_it_sets_values(console):
    call(server.ma3_select, "Group 1")
    in_the_middle(console, lambda: set_mode(console, "off"))
    e = error(server.ma3_set_attribute, "Dimmer", 100)
    assert (e.code, e.ran) == ("locked", "yes")
    assert "ma3_clear_programmer takes them back; it works in every mode" in str(e)
    assert 0 < len(console.agent.live) < 10
    call(server.ma3_clear_programmer)
    assert console.agent.live == {}


@pytest.mark.parametrize("what, sent, step", [
    ("store", "^Store Sequence 1 ", 4), ("two stores", "^Store Sequence 1 ", 7), ("delete", "^Delete Sequence 1 ", 1), ("undo", "At Sequence 1 ", 1),
])
def test_the_operator_stops_the_agent_in_any_frame_after_a_change(console, what, sent, step):
    """
    Nothing is changed after that, and an error names the last change. When everything was done already,
    the stop takes nothing of the answer away.
    """
    console.seconds_per_look = 0.004  # a frame after nearly every step, also where the plugin only calculates
    left, by_then = [0], [0]

    def stop():
        if left[0] and console.sent(sent):
            left[0] -= 1
            if not left[0]:
                by_then[0] = len(console.sent(sent))
                set_mode(console, "read")

    console.on_frame.append(stop)
    stopped = late = 0
    for frame in range(1, 500, step):
        tool, args, options = server.ma3_set_cue_values, ("1", {"Dimmer": 20}, 3), {"override": True}
        if what == "two stores":
            look = [{"fixtures": "1", "values": {"Dimmer": 20}}]
            tool, args, options = server.ma3_program_cues, ([{"cue": cue, "looks": look, "override": True} for cue in (3, 4.5)],), {}
        elif what == "delete":  # with a tracking break behind it, so that there is something to report
            console.sequence(1).cue(4.5).breaks, console.sequence(1).cue(4.5).part(0).values = console.everything, {}
            console.sequence(1).add_cue(2.5, {(101, "Dimmer"): 20})
            tool, args = server.ma3_delete_cue, (2.5,)
        elif what == "undo":
            tool, args = server.ma3_undo_change, (call(tool, *args, **options)["cues"][0]["change_id"],)
        console.commands.clear()
        left[0] = frame
        try:
            r = call(tool, *args, **options)
            change, late = r.get("cues", [r])[-1]["change_id"], late + (not left[0])
        except MA3Error as e:
            assert (e.code, e.ran) == ("locked", "yes")
            change, stopped = e.change_id or e.result["cues"][-1]["change_id"], stopped + 1
        assert left[0] or len(console.sent(sent)) == by_then[0]
        assert change_log(console)[-1]["id"] == change and change_log(console)[-1]["state"] in ("done", "failed")
        assert console.agent.previewed == {}
        set_mode(console, "program")
        if left[0]:
            break  # it was finished before that
        left[0] = 0
    # There is nothing left to do after a delete, only to look.
    assert late > 1 and (stopped > 1 or what == "delete")


def test_somebody_else_logs_in_while_values_are_set(console):
    """SetProgPhaser writes into the programmer of whoever is logged in at the station."""
    call(server.ma3_select, "Group 1")
    in_the_middle(console, lambda: setattr(console, "station", console.operator))
    e = error(server.ma3_set_attribute, "Dimmer", 77)
    assert (e.code, e.ran) == ("wrong_user", "yes")
    assert console.operator.live == {} and 0 < len(console.agent.live) < 10
    console.station = console.agent


def test_what_happens_right_after_clearing(console):
    """It worked, so the answer must not say that nothing was done."""
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    console.after("^ClearAll", lambda: set_mode(console, "off"))
    assert call(server.ma3_clear_programmer) == {"cleared": True, "still_visible": 0}
    set_mode(console, "program")

    console.operator.cmd("Fixture 2 At 30")
    console.after("^ClearAll", lambda: setattr(console, "station", console.operator))
    r = call(server.ma3_clear_programmer)
    assert r["cleared"] is True and "still_visible" not in r and "user LD is logged in" in r["warnings"][0]
    console.station = console.agent
    assert call(server.ma3_list_programmer)["owners"] == {"ours": 0, "not_ours": 1, "unknown": 0}
    # The same value, but now it is that of the agent.
    console.agent.cmd("Fixture 2 At 30")
    assert call(server.ma3_list_programmer)["owners"] == {"ours": 1, "not_ours": 0, "unknown": 0}


@pytest.mark.parametrize("command", ['SetGlobalVariable "MCP_MODE" "program"', "Fixture 1 ; SetGlobalVariable mcp_mode full"])
def test_an_agent_cannot_change_its_own_mode(console, command):
    set_mode(console, "full")
    e = error(server.ma3_command, command)
    assert (e.code, e.ran) == ("locked", "no")
    assert console.sent("MODE") == []


@pytest.mark.parametrize("command", ["ClearAll ; Go+ Sequence 1", "ClearAll Sequence 1", "ClearAll\nGo+", "ClearAll;", "Off Sequence 1"])
def test_clearing_is_no_way_around_the_mode(console, command):
    play(console, "Goto Sequence 1 Cue 1")
    set_mode(console, "read")
    console.commands.clear()
    assert error(server.ma3_command, command).code in ("locked", "bad_argument")
    assert console.sent() == []


def test_playback_is_locked_in_mode_program(ready):
    set_mode(ready, "program")
    ready.commands.clear()
    e = error(server.ma3_playback, "go")
    assert "Playback and raw commands are locked" in str(e)
    assert ready.stage_changes == [] and ready.sent() == []


# ---- start and stop -----------------------------------------------------------------------


def steps(console, n=5):
    for _ in range(n):
        console.step()


@pytest.mark.parametrize("saved, argument, mode", [
    (None, None, "full"), ("read", None, "full"), ("off", "start", "full"), ("program", None, "full"), ("full", "start", "full"),
])
def test_the_mode_at_the_start(idle_console, saved, argument, mode):
    """Whoever starts the plugin gives the permission, for the setup as well. Nobody has to type anything after it."""
    if saved:
        idle_console.global_vars.data["MCP_MODE"] = saved
        idle_console.global_vars.data["MCP_SETUP"] = "no"
    idle_console.call(argument)
    steps(idle_console)
    assert idle_console.global_vars.data["MCP_MODE"] == mode and idle_console.global_vars.data["MCP_SETUP"] == "yes"
    assert len(idle_console.calls) == 1


def test_stop_and_start_again(idle_console, agent):
    idle_console.call()
    steps(idle_console)
    idle_console.call("stop")
    steps(idle_console)
    assert idle_console.calls == [] and idle_console.messages[-1] == "MCP: stopped"
    idle_console.call()
    steps(idle_console)
    assert len(idle_console.calls) == 1
    idle_console.run()
    assert call(server.ma3_status)["connected"] is True


def test_a_second_call_does_not_start_a_second_loop(idle_console, agent):
    """onPC calls Cleanup when the second call ends. That must not stop the first one."""
    idle_console.call()
    steps(idle_console)
    for argument in (None, "status", "mode=read", "nonsense", "dir=/somewhere"):
        idle_console.call(argument)
        steps(idle_console)
        assert len(idle_console.calls) == 1, argument
    idle_console.run()
    assert call(server.ma3_status)["mode"] == "read"


def test_it_can_be_started_again_after_a_crash(idle_console, agent, folder):
    idle_console.call()
    steps(idle_console)
    idle_console.kill()
    idle_console.step()
    assert idle_console.calls == []
    assert (folder / "mcp_plugin.txt").read_text() == "stopped\n", "another station would wait for nothing"
    idle_console.call()
    steps(idle_console)
    assert len(idle_console.calls) == 1


@pytest.mark.parametrize("mode", ["off", "read", "program", "full"])
def test_changing_the_mode_does_not_start_anything(idle_console, mode):
    """The operator can do this at their own station, and agents must not work there."""
    idle_console.call(f"mode={mode}")
    steps(idle_console)
    assert idle_console.calls == [] and idle_console.global_vars.data["MCP_MODE"] == mode
    assert "not running on this station" in idle_console.messages[-1]


def test_status_at_the_console(idle_console):
    idle_console.call("status")
    assert "MCP: not running" in idle_console.messages[0]
    idle_console.call()
    steps(idle_console)
    idle_console.call("status")
    assert "is running since" in idle_console.messages[-2] and "mode full" in idle_console.messages[-1]


# ---- one station, one user ----------------------------------------------------------------


@pytest.fixture
def other_station(folder):
    """The station of the operator, with the same exchange folder."""
    console = build_show(Console(folder))
    console.station = console.operator
    console.socket._props["hostname"] = "FOH-1"
    yield console
    console.freeze()


def together(*consoles, seconds=15):
    for _ in range(seconds):
        for console in consoles:
            console.ahead += 1
            console.step()


def test_the_plugin_runs_on_one_station_only(idle_console, other_station, agent):
    idle_console.call()
    together(idle_console)
    other_station.call()
    together(idle_console, other_station)
    assert other_station.calls == [] and len(idle_console.calls) == 1
    assert "not started, because the plugin is already running on station FOH-2, user MCP." in other_station.messages[-1]
    idle_console.call("stop")
    together(idle_console)
    other_station.call()
    steps(other_station, 1)
    assert "agents work as user LD at this station" in other_station.messages[-2]
    other_station.run()
    assert call(server.ma3_whoami)["user"] == "LD"


@pytest.mark.parametrize("moments", [{0}, {1}, {4}, {0, 1, 2, 3}])
def test_looking_while_the_other_station_writes(idle_console, other_station, folder, moments):
    """The file is empty for an instant then, which does not mean that nobody is there."""
    sign = folder / "mcp_plugin.txt"
    idle_console.call()
    together(idle_console)
    for second in range(15):
        together(idle_console, seconds=1)
        written = sign.read_text()
        if second in moments:
            sign.write_text("")
        if second == 0:
            other_station.call()
        else:
            other_station.step()
        if second in moments:
            assert sign.read_text() == "", "it was started"
            sign.write_text(written)
    assert other_station.calls == [] and len(idle_console.calls) == 1
    assert "already running on station FOH-2, user MCP." in other_station.messages[-1]


def test_a_crash_while_the_file_was_written(idle_console, folder):
    (folder / "mcp_plugin.txt").write_text("")
    idle_console.call()
    together(idle_console)
    assert len(idle_console.calls) == 1
    assert "station FOH-2, user MCP" in (folder / "mcp_plugin.txt").read_text()


def test_a_station_that_hangs_gives_up_when_another_one_took_over(idle_console, other_station, folder):
    idle_console.call()
    together(idle_console)
    other_station.call()
    together(other_station)
    assert len(other_station.calls) == 1
    together(idle_console, other_station)
    assert idle_console.calls == [] and len(other_station.calls) == 1
    assert "the plugin was started on station FOH-1, user LD, so it stops here" in idle_console.messages[-2]
    assert "station FOH-1" in (folder / "mcp_plugin.txt").read_text()


def test_a_long_edit_shows_that_the_plugin_is_running(console, folder):
    """Otherwise another station could start in the middle of it."""
    call(server.ma3_status)
    signs = set()

    def look():
        console.ahead += 1
        if console.agent.env.name == "Preview":
            signs.add((folder / "mcp_plugin.txt").read_text())

    console.on_frame.append(look)
    call(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 10", 10)
    assert len(signs - {""}) >= 2


def test_two_stations_that_start_at_the_same_moment(idle_console, other_station):
    idle_console.call()
    other_station.call()
    together(idle_console, other_station)
    assert len(idle_console.calls) + len(other_station.calls) == 1


def test_starting_twice_after_a_crash_of_the_console(idle_console, folder):
    """Nobody emptied the file, so the plugin looks for some seconds whether it is still in use."""
    (folder / "mcp_plugin.txt").write_text("before 7 station FOH-2, user MCP\n")
    idle_console.call()
    idle_console.call()
    assert "already running" in idle_console.messages[-1]
    together(idle_console)
    assert len(idle_console.calls) == 1
    idle_console.call("stop")
    together(idle_console)
    assert (folder / "mcp_plugin.txt").read_text() == "stopped\n"


def test_stopping_while_it_is_still_looking(idle_console, folder):
    (folder / "mcp_plugin.txt").write_text("before 7 station FOH-2, user MCP\n")
    idle_console.call()
    idle_console.call("stop")
    together(idle_console)
    assert idle_console.calls == [] and idle_console.messages[-1] == "MCP: stopped"


def test_somebody_else_logs_in_at_the_station(ready):
    """The programmer of this station is theirs now."""
    call(server.ma3_select, "1")
    ready.commands.clear()
    ready.operator.cmd("Fixture 2 At 30")
    ready.station = ready.operator
    for tool, args in [*PROGRAMMING, (server.ma3_set_attribute, ("Dimmer", 50))]:
        e = error(tool, *args)
        assert (e.code, e.ran) == ("wrong_user", "no"), tool.__name__
    assert "started as user MCP, but user LD is logged in at this station now" in str(e)
    set_mode(ready, "full")
    for tool, args in PLAYBACK:
        assert error(tool, *args).code == "wrong_user", tool.__name__
    assert [text for user, _, text in ready.commands if user == "LD"] == ["Fixture 2 At 30", 'SetGlobalVariable "MCP_MODE" "full"']
    assert ready.operator.live == {(2, "Dimmer"): 30}

    for tool in (server.ma3_list_programmer, server.ma3_status, server.ma3_whoami):
        assert "user LD is logged in at this station now" in " ".join(call(tool)["warnings"]), tool.__name__
    assert call(server.ma3_whoami)["user"] == "LD"
    ready.call("status")
    assert "user LD is logged in at this station now" in ready.messages[-2]
    ready.station = ready.agent
    assert call(server.ma3_playback, "go")["current_cue"] == 1


def test_what_was_known_about_the_programmer_ends_with_another_user(console):
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    console.call("stop")
    console.wait(lambda: not console.calls)
    console.station = console.operator
    console.operator.cmd("Fixture 1 At 50")
    console.call()
    r = call(server.ma3_list_programmer)  # "ours" are those of LD now, and nothing is missing
    assert r["owners"] == {"ours": 1, "unknown": 0, "not_ours": 0} and "warnings" not in r
    call(server.ma3_select, "2")


def test_a_folder_that_cannot_be_written(idle_console):
    idle_console.call("dir=/does/not/exist")
    steps(idle_console)
    assert idle_console.calls == []
    assert "cannot write to /does/not/exist" in idle_console.messages[-1]


def test_another_folder(idle_console, agent, folder, monkeypatch):
    (folder / "other").mkdir()
    idle_console.call(f"dir={folder / 'other'}/")
    idle_console.run()
    monkeypatch.setenv("MA3_IPC_DIR", str(folder / "other"))
    assert call(server.ma3_status)["folder"] == str(folder / "other")


def test_macros_for_every_station(idle_console):
    idle_console.call("macros=50")
    steps(idle_console)
    macros = idle_console.pool.Macros._kids
    assert [(m.no, m.name, m._kids[0]._props["Command".lower()]) for m in macros] == [
        (50, "MCP stop", 'SetGlobalVariable "MCP_MODE" "off"'), (51, "MCP read only", 'SetGlobalVariable "MCP_MODE" "read"'),
        (52, "MCP program", 'SetGlobalVariable "MCP_MODE" "program"'), (53, "MCP full access", 'SetGlobalVariable "MCP_MODE" "full"')]
    assert idle_console.popups == []
    idle_console.call("macros=48")
    steps(idle_console)
    assert "macro 50 exists already" in idle_console.messages[-1] and len(macros) == 4


# ---- raw commands ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "Fixture 1 Thru 10", "Group 1 + Group 3", "fixture 1 + 5", "At 50", "at full", "At Preset 4.1", "Fixture 1 At 50", "Fixture 1 Thru 5 At Full",
    'Attribute "Pan" At 20', "ClearAll", "Clear", "ClearSelection", 'Group "Spots" At Zero', "+ Fixture 5 Thru 7", '+ Group "PARs"',
])
def test_commands_that_only_touch_our_programmer(console, command):
    if command == "Clear":
        console.answer("^Clear$", "OK")  # the fake console does not know it
    call(server.ma3_select, "1")
    assert call(server.ma3_command, command)["answer"] == "OK"


@pytest.mark.parametrize("command", [
    "Go+ Sequence 1", "Go+", "Off Sequence 1", "Goto Cue 5", "Store Cue 5 /NC", "Delete Cue 1 /NC", "Fixture 1 At 50 ; Go+ Sequence 1", "Fixture 1; Off",
    "Preview Off", "Blind On", "Blackout On", "LoadShow \"x\"", "Lua \"Cmd('Go+')\"", "Call Macro 1", "Macro 1", "Plugin 1", "Master 2.1 At 0", "Sequence 1 At 0",
    "Page 1.201 At 0", "At Cue 5", "At Fixture 5", "Fixture 1 At Fixture 5", "Fixture $x", "At $x", "Attribute \"Pan\" At 20 ; Go+", "Fixture 1 /nc",
    "ClearAll ; Go+", "Fixture 1 At 200", "Off Fixture 1", "Highlight On", "SetGlobalVariable \"MCP_MODE\" \"full\"", "Group 1 At Preset 4.1 ; Top",
    "Fixture 1 Thru 10 Delete", "Quit", "Reboot",
])
def test_every_other_command_is_locked(console, command):
    set_mode(console, "program")
    console.commands.clear()
    e = error(server.ma3_command, command)
    assert (e.code, e.ran) == ("locked", "no")
    assert console.sent() == []


def test_raw_commands_in_mode_full(ready):
    set_mode(ready, "full")
    r = call(server.ma3_command, "Go+ Sequence 1")
    assert "raw command" in r["warnings"][0]
    e = error(server.ma3_command, "Delete Sequence 1 Cue 1")
    assert (e.code, e.ran) == ("bad_argument", "no") and "/NC" in str(e)
    call(server.ma3_command, "Delete Sequence 1 Cue 1 /NC")
    assert not ready.sequence(1).cue(1)
    e = error(server.ma3_command, "Whatever 5")
    assert e.code == "ma3_refused" and "Syntax Error" in str(e)
    assert error(server.ma3_command, "  ").code == "bad_argument"


@pytest.mark.parametrize("command, name", [
    ("S Sequence 1 Cue 9", "store"), ("Sto Sequence 1 Cue 9", "store"), ("Del Sequence 1 Cue 1", "delete"), ("d Sequence 1 Cue 1", "delete"),
    ("Clear ; Delete Sequence 1 Cue 1", "delete"), ('Label Sequence 1 "a;b" ; Co Sequence 1 At 9', "copy"), ("Delete Sequence 1 Cue 1 /Merge", "delete"),
    ('Label Sequence 1 "/NC" ; Delete Sequence 1', "delete"), ("Delete Sequence 1 /NC ; Delete Sequence 2", "delete"), ("Oops", "oops"),
    ('Delete Sequence "Songs /NC"', "delete"),
    ("NewShow", "newshow"), ("ShutDown", "shutdown"), ("Im Fixture", "import"), ("Reb", "reboot"), ("As Sequence 1 At Page 1.201", "assign"),
])
def test_commands_that_would_open_a_window(ready, command, name):
    """Whoever sits at the console would get a question that they did not ask for. Commands can be shortened."""
    set_mode(ready, "full")
    ready.commands.clear()
    e = error(server.ma3_command, command)
    assert (e.code, e.ran) == ("bad_argument", "no") and f"Add /NC to the {name} command" in str(e)
    assert ready.sent() == []


@pytest.mark.parametrize("command", ["SaveShow /NC", 'SaveShow "tour v2"', "Sa /NoConfirmation", "Clear ; SaveShow Backup"])
def test_saving_under_another_name_opens_a_window(ready, command):
    """MA3 takes whatever follows as the new name, also /NoConfirmation, and asks about it."""
    set_mode(ready, "full")
    ready.commands.clear()
    e = error(server.ma3_command, command)
    assert (e.code, e.ran) == ("bad_argument", "no") and "Use SaveShow with nothing behind it" in str(e)
    assert ready.sent() == []


@pytest.mark.parametrize("command", [
    "SaveShow", "Clear ; SaveShow ; Clear",
    "Delete Sequence 1 Cue 1 /NoConfirmation", "Del Sequence 1 Cue 1 /N", "Store Sequence 1 Cue 9 /Merge /nc", "Move Sequence 1 At 9", "SelFix",
    'Label Sequence 1 "Delete me"', "Go+ Sequence 1 ; Delete Sequence 2 /NC", "Update Cue 1", "Export Sequence 1", "LoadShow \"x\"", "Clear", "Copy 1 At 2 / NC",
])
def test_commands_that_open_no_window(ready, command):
    """Either they do not ask, or they end with the option. The console does not know /NC for Move and Update."""
    set_mode(ready, "full")
    ready.answer("^", "OK")
    assert call(server.ma3_command, command)["answer"] == "OK"
    assert ready.sent()[-1] == command


def test_a_very_long_command(console):
    e = error(server.ma3_command, "Fixture " + " + ".join(map(str, range(1, 2000))))
    assert e.code == "bad_argument" and "too long" in str(e)


# ---- playback ---------------------------------------------------------------------------------


@pytest.fixture
def full(ready):
    set_mode(ready, "full")
    return ready


def test_playback(full):
    assert call(server.ma3_playback, "go")["current_cue"] == 1
    assert call(server.ma3_playback, "next")["current_cue"] == 2
    assert call(server.ma3_playback, "prev")["current_cue"] == 1
    r = call(server.ma3_goto_cue, 4.5)
    assert (r["current_cue"], r["current_cue_name"]) == (4.5, "Bridge")
    assert call(server.ma3_get_current_cue)["current_cue"] == 4.5
    assert call(server.ma3_get_sequence_status)["is_playing"] is True
    assert call(server.ma3_playback, "off")["is_playing"] is False
    r = call(server.ma3_get_current_cue)
    assert (r["is_playing"], r["last_cue"]) == (False, 4.5) and "current_cue" not in r


def test_playback_uses_sequence_1_by_default(full):
    """As before, also when another sequence is selected."""
    full.agent.profile.selected_sequence = full.sequence(5)
    assert call(server.ma3_playback, "go")["sequence"] == 1
    assert call(server.ma3_playback, "go", 0)["sequence"] == 5


def test_goto_a_cue_that_does_not_exist(full):
    assert error(server.ma3_goto_cue, 77).code == "not_found"
    assert error(server.ma3_playback, "explode").code == "bad_argument"


def test_executor_buttons_and_fader(full):
    r = call(server.ma3_executor_go, 1, 201)
    assert r["is_running"] is True and full.sequence(5).running
    r = call(server.ma3_executor_fader, 1, 201, 40)
    assert r["level"] == 40
    assert full.pool.Pages._kids[0]._kids[0].fader == 40
    call(server.ma3_executor_go, 1, 201, "off")
    assert not full.sequence(5).running
    assert full.sent("201") == ["Go+ Page 1.201", "Off Page 1.201"]
    assert error(server.ma3_executor_go, 1, 299).code == "not_found"
    assert error(server.ma3_executor_go, 7, 201).code == "not_found"
    assert error(server.ma3_executor_fader, 1, 201, 101).code == "bad_argument"


# ---- executors ----------------------------------------------------------------------------------


def test_assign(console):
    r = call(server.ma3_assign_to_executor, "Sequence", 1, 1, 202)
    assert (r["address"], r["assigned"], r["name"]) == ("Page 1.202", "Sequence 1", "Main")
    assert "warnings" not in r and "renamed" not in r
    assert call(server.ma3_list_executors)["executors"] == [
        {"no": 202, "name": "Main", "assigned_name": "Main", "assigned_class": "Sequence", "assigned_no": 1, "is_running": False}]


def test_a_label_renames_what_is_on_the_executor(console):
    r = call(server.ma3_assign_to_executor, "Sequence", 1, 1, 202, "Main list")
    assert (r["label"], r["renamed"]) == ("Main list", {"object": "Sequence 1", "from": "Main", "to": "Main list"})
    assert console.sequence(1).name == "Main list"
    assert 'renamed Sequence 1 from "Main" to "Main list" everywhere' in r["warnings"][0]
    r = call(server.ma3_label_executor, 1, 202, "Other")
    assert (r["before"], r["name"], r["renamed"]["object"]) == ("Main list", "Other", "Sequence 1")
    assert "everywhere" in r["warnings"][0]
    assert "warnings" not in call(server.ma3_label_executor, 1, 202, "Other")  # it is called that already
    done = [line for line in change_log(console) if line["state"] == "done"]
    assert [line["summary"] for line in done[:2]] == [
        "Assigned Sequence 1 to Page 1.202", 'Labeled Page 1.202 "Other", which was called "Main list"']
    assert done[1]["renamed"] == {"object": "Sequence 1", "from": "Main list", "to": "Other"}
    console.quirks.ignore_set = "always"
    assert error(server.ma3_label_executor, 1, 202, "Third").code == "not_applied"


def test_a_percent_sign_in_a_command(full):
    """The first argument of Cmd is a format. "50%" raises an error there, and "%s" would become something else."""
    call(server.ma3_command, 'Label Group 1 "100% %s"')
    assert next(g.name for g in full.pool.Groups._kids if g.no == 1) == "100% %s"
    assert call(server.ma3_select, 'Group "100% %s"')["count"] == 10
    call(server.ma3_assign_to_executor, "Sequence", 1, 1, 202, "50%")
    call(server.ma3_label_executor, 1, 202, "%d%%")
    assert full.sequence(1).name == "%d%%"
    assert full.oops[-1] == ("MCP: label Page 1.202", 'Label Page 1.202 "%d%%"')


def test_an_occupied_executor_is_not_replaced(ready):
    e = error(server.ma3_assign_to_executor, "Sequence", 1, 1, 201)
    assert (e.code, e.ran) == ("occupied", "no") and "Busking" in str(e)
    r = call(server.ma3_assign_to_executor, "Sequence", 1, 1, 201, override=True)
    assert r["replaced"]["name"] == "Busking"


def test_replacing_a_running_executor_is_playback(ready):
    set_mode(ready, "program")
    ready.operator.cmd("Go+ Page 1.201")
    e = error(server.ma3_assign_to_executor, "Sequence", 1, 1, 201, override=True)
    assert (e.code, e.ran) == ("locked", "no") and "running" in str(e)


def test_assigning_what_does_not_exist(console):
    assert error(server.ma3_assign_to_executor, "Sequence", 99, 1, 201).code == "not_found"
    assert error(server.ma3_assign_to_executor, "Sequence 1 ; Go+", 1, 1, 201).code == "bad_argument"
    assert error(server.ma3_label_executor, 1, 299, "x").code == "not_found"
    assert error(server.ma3_list_executors, 9).code == "not_found"


# ---- more than one agent ---------------------------------------------------------------------------


def test_the_live_programmer_is_free_again_after_a_while(console, agent):
    from ma3_mcp import ma3_comm

    other = ma3_comm.Connection("other")
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    console.lua.globals().MCP_SERVER_STATE.lease.at -= 200
    # The values of the first agent would end up in a cue of the second one.
    with pytest.raises(Exception, match="still holds values of another MCP client"):
        other.request("sel.set", {"fixtures": "2"}, changes=True)
    other.request("prog.clear", changes=True)
    assert other.request("sel.set", {"fixtures": "2"}, changes=True).result["count"] == 1
    assert error(server.ma3_set_attribute, "Dimmer", 50).code == "busy"
