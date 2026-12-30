"""Sequences and the order of cues."""

import pytest
from conftest import by_agent, call, change_log, edit_as_operator, error, look_of, play, state

from ma3_mcp import server


def numbers(console, sequence=1):
    return [c.no / 1000 for c in console.sequence(sequence).cues]


def read(sequence=1):
    call(server.ma3_get_sequence_overview, sequence)
    for cue in call(server.ma3_get_sequence_overview, sequence)["cues"]:
        call(server.ma3_get_cue_values, cue["cue"], sequence)


def undo(change, **options):
    return call(server.ma3_undo_change, change["change_id"], **options)


# ---- moving ---------------------------------------------------------------------------


def test_move_and_undo_and_redo(console):
    read()
    before = state(console)
    r = call(server.ma3_move_cues, 2, 5)
    assert numbers(console) == [1, 3, 4.5, 5]
    assert r["moved"] == [{"name": "Verse", "from": "2", "to": "5"}]
    assert state(console)[5000] == before[2000]
    assert r["tracks_into"] == {"from_cue": 3, "to_cue": 5, "cues": 3}  # 3 and 4.5 without the color, 5 with the pan of 4.5
    assert (4, "ColorRGB_R") not in look_of(console, 3)
    back = undo(r)
    assert state(console) == before
    undo(back)
    assert numbers(console) == [1, 3, 4.5, 5]
    assert by_agent(console) == []


def test_a_dry_run_moves_nothing(console):
    before = state(console)
    r = call(server.ma3_move_cues, "1 + 3 Thru", 20, dry_run=True)
    assert [m["to"] for m in r["moved"]] == ["20", "22", "23.5"]
    assert "read" in r["would_stop"].lower()
    r = call(server.ma3_copy_cues, "1 + 3 Thru", 3, dry_run=True, to_sequence=5)
    assert [c["to"] for c in r["copied"]] == ["3", "5", "6.5"]
    assert state(console) == before and change_log(console) == []
    console.global_vars.data["MCP_MODE"] = "read"
    assert error(server.ma3_move_cues, 1, 20, override=True).code == "locked"


def test_renumbering_changes_no_look(console):
    read()
    looks = [look_of(console, c) for c in numbers(console)]
    play(console, "Goto Sequence 1 Cue 2")
    r = call(server.ma3_move_cues, "1 Thru", 5, 5)
    assert numbers(console) == [5, 10, 15, 20] and "tracks_into" not in r
    assert [look_of(console, c) for c in numbers(console)] == looks
    assert console.sequence(1).current.no == 10000 and by_agent(console) == []
    r = call(server.ma3_move_cues, "1 Thru", 10, 5)  # known by their new numbers, and the new places are taken by each other
    assert numbers(console) == [10, 15, 20, 25]
    undo(r)
    assert numbers(console) == [5, 10, 15, 20]


def test_a_number_that_is_taken(console):
    before = state(console)
    for override in (False, True):
        e = error(server.ma3_move_cues, 1, 3, override=override)
        assert e.code in ("occupied", "not_read", "changed") and state(console) == before
    assert error(server.ma3_move_cues, 1, 3, override=True).code == "occupied"
    call(server.ma3_move_cues, "2 Thru 3", 3, override=True)
    assert numbers(console) == [1, 3, 4, 4.5]


@pytest.mark.usefixtures("careful")
def test_a_move_that_changes_the_stage(console):
    play(console, "Goto Sequence 1 Cue 3")
    before = state(console)
    e = error(server.ma3_move_cues, 2, 5, override=True)
    assert e.code == "would_change_stage" and "running in cue 3" in str(e)
    e = error(server.ma3_move_cues, 4.5, 2.5, override=True)
    assert e.code == "would_change_stage"
    e = error(server.ma3_copy_cues, 1, 4)
    assert e.code == "would_change_stage" and "cue 4 would be the next" in str(e)
    assert state(console) == before and by_agent(console) == []
    r = call(server.ma3_move_cues, 2, 5, override=True, allow_live=True)
    assert numbers(console) == [1, 3, 4.5, 5] and console.sequence(1).running
    assert error(server.ma3_undo_change, r["change_id"]).code == "would_change_stage"
    undo(r, allow_live=True)
    assert state(console) == before


def test_other_values_track_into_a_moved_cue(console):
    """The color of cue 2, in this case. And cue 2 misses its dimmers."""
    r = call(server.ma3_move_cues, 1, 10, override=True, dry_run=True)
    assert r["tracks_into"] == {"from_cue": 2, "to_cue": 10, "cues": 2}
    play(console, "Goto Sequence 1 Cue 1")
    e = error(server.ma3_move_cues, 1, 10, override=True)
    assert e.code == "would_change_stage" and numbers(console) == [1, 2, 3, 4.5]


def test_the_client_forgets_the_old_numbers(console):
    read()
    call(server.ma3_move_cues, 2, 7)
    call(server.ma3_copy_cues, 3, 2)  # another cue has the number now, and nobody has read it
    assert error(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 2).code == error(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 1, sequence=5).code
    call(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 7)  # it is still known under its new number


def test_somebody_changed_the_cue(console):
    read()
    edit_as_operator(console)
    e = error(server.ma3_move_cues, "1 Thru 3", 10)
    assert e.code == "changed" and numbers(console) == [1, 2, 3, 4.5]
    r = call(server.ma3_move_cues, "1 Thru 3", 10, override=True)
    edit_as_operator(console, 11, what="Fixture 8 At 3")
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "changed" and "cue 11" in str(e)
    undo(r, override=True)
    assert numbers(console) == [1, 2, 3, 4.5] and console.cue_values(1, 2)[8, "Dimmer"] == 3
    r = call(server.ma3_move_cues, 1, 10, override=True)
    edit_as_operator(console, 1)
    assert error(server.ma3_undo_change, r["change_id"], override=True).code == "occupied"


def test_the_undo_of_an_older_change_does_not_hit_another_cue(console):
    old = call(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 2, override=True)["cues"][0]
    moved = call(server.ma3_move_cues, 2, 7, override=True)
    call(server.ma3_copy_cues, 3, 2)
    before = state(console)
    e = error(server.ma3_undo_change, old["change_id"], override=True)
    assert e.code == "moved" and moved["change_id"] in str(e) and "cue 7" in str(e)
    assert state(console) == before
    call(server.ma3_move_cues, 2, 8, override=True)
    undo(moved)
    undo(old)
    assert (1, "Dimmer") not in console.cue_values(1, 2)


def test_what_names_the_old_numbers(console):
    console.operator.cmd("Store Macro 1 /NoConfirmation")
    console.operator.cmd("Store Macro 1.1 /NoConfirmation")
    console.pool.Macros._kids[0]._kids[0]._props["command"] = "Goto Sequence 1 Cue 2"
    console.sequence(1).cue(3).part(0).tracking_distance = "4"
    r = call(server.ma3_move_cues, "2 Thru", 12, dry_run=True)
    assert r["named_in_commands"] == ["Macro 1 line 1: goto sequence 1 cue 2"]
    assert "tracking distance" in " ".join(r["warnings"])


# ---- copying --------------------------------------------------------------------------


def test_copy_into_another_sequence(console):
    r = call(server.ma3_copy_cues, "2 Thru 3", 2, from_sequence=1, to_sequence=5)
    now = state(console, 5)
    assert now[2000] == state(console)[2000] and now[3000] == state(console)[3000]
    assert r["sequence"] == 5 and r["from_sequence"] == 1
    assert len(call(server.ma3_get_change_log)["changes"]) == 1
    back = undo(r)
    assert numbers(console, 5) == [1]
    undo(back)
    assert state(console, 5) == now
    assert by_agent(console) == []


def test_copy_a_split_cue(console):
    """Copying it as a whole stops the playback of the real console. The console fixture notices that."""
    cue = console.sequence(1).cue(3)
    ui = console.ui(1, "Pan")
    cue.allow_duplicates = True
    cue._kids[0].values[ui] = type(next(iter(cue.own.values())))(20.0, active=False)
    cue.add_part(1).values[ui + 0.5] = type(next(iter(cue.own.values())))(5.0, active=False)
    call(server.ma3_copy_cues, 3, 9)
    assert console.sequence(1).cue(9).is_split


def test_copy_over_a_cue(console):
    before = state(console)
    e = error(server.ma3_copy_cues, 2, 4.5)
    assert e.code == "occupied" and state(console) == before
    r = call(server.ma3_copy_cues, 2, 4.5, override=True)
    assert r["replaced"] == ["4.5"] and state(console)[4500] == before[2000]
    edit_as_operator(console, 4.5)
    assert error(server.ma3_undo_change, r["change_id"]).code == "changed"
    undo(r, override=True)
    assert state(console) == before
    assert error(server.ma3_copy_cues, "1 Thru 3", 3, override=True).code == "bad_argument"


# ---- sequences ------------------------------------------------------------------------


def test_create_an_empty_sequence(console):
    console.operator.cmd("Fixture 1 At 50")
    r = call(server.ma3_create_sequence, name="Ballad", settings={"tracking": False, "Priority".lower(): "high"})
    s = console.sequence(6)
    assert (r["sequence"], s.name, s.cues, s.tracking, s._props["priority"]) == (6, "Ballad", [], "No", "High")
    call(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 1, sequence=6)
    assert error(server.ma3_undo_change, r["change_id"]).code == "changed"
    undo(r, override=True)
    assert console.sequence(6) is None


def test_create_a_copy(console):
    r = call(server.ma3_create_sequence, 20, copy_from=1)
    assert state(console, 20) == state(console) and console.sequence(20).name == "Main copy"
    back = undo(r)
    assert console.sequence(20) is None
    undo(back)
    assert state(console, 20) == state(console) and console.sequence(20).name == "Main copy"


@pytest.mark.parametrize("arguments, code", [
    ({"sequence": 1}, "occupied"), ({"name": "Main"}, "occupied"), ({"copy_from": 77}, "not_found"), ({"settings": {"appearance": 1}}, "bad_argument"),
    ({"settings": {"priority": "Best"}}, "bad_argument"), ({"name": '"'}, "bad_argument"),
])
def test_create_refuses(console, arguments, code):
    assert error(server.ma3_create_sequence, **arguments).code == code
    assert [s.no for s in console.pool.Sequences._kids] == [1, 5]


def test_settings(console):
    r = call(server.ma3_set_sequence, 1, dry_run=True)
    assert r["settings"]["tracking"] == "Yes" and "HTP" in r["choices"]["priority"]
    r = call(server.ma3_set_sequence, 1, "Show", {"tracking": False, "restart_mode": "next cue", "speed_master": "Speed 3", "note": "Act 1"})
    s = console.sequence(1)
    assert (s.name, s.tracking, s._props["restartmode"], s._props["speedmaster"], s._props["note"]) == ("Show", "No", "Next Cue", "Speed3", "Act 1")
    assert r["tracks_into"]["from_cue"] == 2
    s._props["note"] = "Act 2"
    assert error(server.ma3_undo_change, r["change_id"]).code == "changed"
    back = undo(r, override=True)
    assert (s.name, s.tracking, s._props["restartmode"], s._props["note"]) == ("Main", "Yes", "First Cue", "")
    undo(back)
    assert (s.name, s.tracking) == ("Show", "No")


@pytest.mark.usefixtures("careful")
def test_settings_of_a_running_sequence(console):
    play(console, "Goto Sequence 1 Cue 2")
    call(server.ma3_set_sequence, 1, settings={"restart_mode": "Next Cue"})
    assert error(server.ma3_set_sequence, 1, settings={"tracking": False}).code == "would_change_stage"
    assert console.sequence(1).tracking == "Yes" and by_agent(console) == []
    r = call(server.ma3_set_sequence, 1, settings={"tracking": False}, allow_live=True)
    assert error(server.ma3_undo_change, r["change_id"]).code == "would_change_stage"


def test_a_locked_sequence(console):
    console.sequence(1)._locked = True
    for tool, args in ((server.ma3_move_cues, (1, 9)), (server.ma3_copy_cues, (1, 9)), (server.ma3_set_sequence, (1, "X")), (server.ma3_delete_sequence, (1,))):
        assert "locked" in str(error(tool, *args)).lower()
    assert numbers(console) == [1, 2, 3, 4.5]


def test_delete_and_undo(console):
    before, s = state(console, 5), console.sequence(5)
    s._props["wraparound"] = "No"
    console.operator.cmd("Assign Sequence 5 At Page 1.201")
    e = error(server.ma3_delete_sequence, 5)
    assert e.code == "in_use" and "Page 1.201" in str(e)
    r = call(server.ma3_delete_sequence, 5, dry_run=True)
    assert r["executors"] == ["Page 1.201"] and console.sequence(5) is s
    play(console, "Go+ Sequence 5")
    assert error(server.ma3_delete_sequence, 5, override=True).code == "would_change_stage"
    play(console, "Off Sequence 5")
    r = call(server.ma3_delete_sequence, 5, override=True)
    assert console.sequence(5) is None and by_agent(console) == []
    back = undo(r)
    s = console.sequence(5)
    assert state(console, 5) == before and (s.name, s._props["wraparound"]) == ("Busking", "No")
    assert console.pool.Pages._kids[0]._kids[0].target is s
    undo(back, override=True)
    assert console.sequence(5) is None


def test_a_sequence_comes_back_when_its_name_is_taken(console):
    console.operator.cmd("Assign Sequence 5 At Page 1.201")
    r = call(server.ma3_delete_sequence, 5, override=True)
    console.sequence(1).name = "Busking"
    back = undo(r)
    assert console.sequence(5).name == "Busking#2" and "Sequence 1 is called" in str(back["warnings"])
    assert console.pool.Pages._kids[0]._kids[0].target is console.sequence(5)


def test_a_backup_that_ma3_worked_out_again(console):
    """It writes Color1 into every cue that is linked to a preset that was touched."""
    from fake_ma3 import Value
    with console.lock:
        console.add_fixture(50, attributes=["Dimmer", "Color1"])
    r = call(server.ma3_delete_sequence, 5, override=True)
    part = console.sequence(r["backup"]["sequence"]).cue(1).part(0)
    with console.lock:
        part.values[console.ui(50, "Color1")] = Value(0, active=False, preset=console._find("Preset 4.1"))
    undo(r)
    assert console.sequence(5)


def test_delete_needs_the_cues_read(console):
    assert error(server.ma3_delete_sequence, 5).code == error(server.ma3_move_cues, 1, 9).code
    read(5)
    call(server.ma3_delete_sequence, 5)
    assert console.sequence(5) is None


def test_the_backup_was_changed(console):
    r = call(server.ma3_delete_sequence, 5, override=True)
    edit_as_operator(console, 1, r["backup"]["sequence"])
    assert error(server.ma3_undo_change, r["change_id"]).code == "no_backup"
    assert console.sequence(5) is None


@pytest.mark.parametrize("tool, args", [
    (server.ma3_move_cues, ("x", 5)), (server.ma3_move_cues, ("3 Thru 1", 5)), (server.ma3_move_cues, (1, 0)), (server.ma3_move_cues, (1, 5, 0)),
    (server.ma3_move_cues, (2, 2)), (server.ma3_move_cues, ("1 Thru", 999999)), (server.ma3_copy_cues, ("", 5)), (server.ma3_delete_sequence, (0,)),
    (server.ma3_set_sequence, (1,)), (server.ma3_set_sequence, (1, "", {"note": 'a"b'})), (server.ma3_set_sequence, (1, "", {"speed_master": "Speed99"})),
])
def test_bad_arguments(console, tool, args):
    assert error(tool, *args).code == "bad_argument"
    assert numbers(console) == [1, 2, 3, 4.5] and change_log(console) == []


def test_a_cue_that_does_not_exist(console):
    assert error(server.ma3_move_cues, "1 + 7", 9, override=True).code == "not_found"
    assert error(server.ma3_copy_cues, 1, 9, to_sequence=77).code == "not_found"


@pytest.mark.parametrize("tool, args", [
    (server.ma3_move_cues, ("2 Thru 3", 7)), (server.ma3_copy_cues, ("2 Thru 3", 4.5)), (server.ma3_delete_sequence, (1,)),
    (server.ma3_create_sequence, (7, "", 1)),
])
def test_the_console_ends_the_plugin(console, impatient, tool, args):
    """Wherever that happens, everything can be taken back."""
    before, options = state(console), {} if tool is server.ma3_create_sequence else {"override": True}
    console.commands.clear()
    tool(*args, **options)
    sent = [c for c in console.sent() if not c.startswith("Preview")]
    call(server.ma3_undo_change, call(server.ma3_get_change_log)["changes"][0]["id"], override=True)
    for nth in range(len(sent)):
        left = [nth]

        def count():
            left[0] -= 1
            console.kill() if left[0] < 0 else console.after("^(Move|Copy|Set|Assign|Delete|Label)", count)

        console._after.clear()
        console.after("^(Move|Copy|Set|Assign|Delete|Label)", count)
        try:
            tool(*args, **options)
        except server.MA3Error as e:
            assert e.ran == "unknown", sent[nth]
        console._after.clear()
        if left[0] < 0:  # the first time it also creates the sequence for the backups, with more commands
            console.wait(lambda: not console.calls)
            console.call()
        call(server.ma3_status)
        newest = call(server.ma3_get_change_log)["changes"][0]
        if not newest.get("undone_by") and not newest["summary"].startswith("Undid"):
            try:
                call(server.ma3_undo_change, newest["id"], override=True)
            except server.MA3Error as e:
                assert e.code in ("cannot_undo", "occupied", "not_found"), sent[nth]  # nothing of it was done yet
        assert state(console) == before and console.sequence(7) is None, sent[nth]


def test_names_are_no_numbers(console):
    console.sequence(5).name = "7"
    change = call(server.ma3_set_sequence, 5, "07")["change_id"]
    call(server.ma3_undo_change, change)
    assert console.sequence(5).name == "7"
