"""Noticing the work of others, times and triggers, deleting, backups, and the change log."""

import json
from pathlib import Path

import pytest
from conftest import by_agent, call, change_log, edit_as_operator, error, in_the_next_frame, play, state, when_reading
from fake_ma3 import Value

from ma3_mcp import ma3_comm, server

RED = {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0}


# Every tool that changes an existing cue, with what the caller has to have read before.
EDITS = {
    "ma3_apply_preset_to_cue": (("4.2", "1", 2), {}, "values"),
    "ma3_set_cue_values": (("1", {"Dimmer": 5}, 2), {}, "values"),
    "ma3_program_cues": (([{"cue": 2, "looks": [{"fixtures": "1", "presets": ["4.2"]}]}],), {}, "values"),
    "ma3_store_cue": ((2,), {"merge": True}, "values"),
    "ma3_store_cue_part": ((2, 0), {}, "values"),
    "ma3_delete_cue": ((2,), {}, "values"),
    "ma3_set_cue_timing": ((2,), {"fade_in": 1}, "props"),
    "ma3_set_cue_trigger": ((2, "Follow"), {}, "props"),
}


@pytest.fixture(params=EDITS)
def edit(request, console):
    args, kwargs, needs = EDITS[request.param]
    if request.param.startswith("ma3_store"):
        call(server.ma3_select, "1")
        call(server.ma3_set_attribute, "Dimmer", 50)

    def run(**more):
        extra = {} if request.param == "ma3_program_cues" and "override" in more else more
        a = args
        if request.param == "ma3_program_cues" and more.get("override"):
            a = ([{**args[0][0], "override": True}],)
        return getattr(server, request.param)(*a, **kwargs, **extra)

    run.needs = needs
    return run


# ---- change detection ---------------------------------------------------------------------


def test_a_cue_has_to_be_read_first(console, edit):
    before = state(console)
    e = error(edit)
    assert (e.code, e.ran) == ("not_read", "no")
    assert "ma3_get_cue_" in str(e) and "override=True" in str(e)
    assert state(console) == before


def test_after_reading_it_can_be_changed(console, edit):
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    json.loads(edit())
    assert state(console) != before


def test_a_change_by_the_operator_stops_the_edit(console, edit):
    call(server.ma3_get_cue_values, 2)
    if edit.needs == "values":
        edit_as_operator(console)
    else:
        console.operator.cmd('Set Sequence 1 Cue 2 Part 0 Property "Name" "New name"')
    before = state(console)
    e = error(edit)
    assert (e.code, e.ran) == ("changed", "no")
    assert "Somebody changed cue 2 in sequence 1" in str(e)
    assert ("stored values" if edit.needs == "values" else "name, timing, trigger or command") in str(e)
    assert state(console) == before


def test_override_goes_on_anyway(console, edit):
    before = state(console)
    json.loads(edit(override=True))
    assert state(console) != before


def test_reading_again_is_enough(console, edit):
    call(server.ma3_get_cue_values, 2)
    edit_as_operator(console)
    error(edit) if edit.needs == "values" else None
    call(server.ma3_get_cue_values, 2)
    json.loads(edit())


@pytest.mark.parametrize("change", [
    'Set Sequence 1 Cue 2 Part 0 Property "Name" "X"', 'Set Sequence 1 Cue 2 Part 0 Property "CueInFade" "9"',
    'Set Sequence 1 Cue 2 Property "TrigType" "Follow"', 'Set Sequence 1 Cue 2 Part 0 Property "Command" "Go+ Macro 1"',
])
def test_every_part_of_a_cue_is_watched(console, change):
    call(server.ma3_get_cue_values, 2)
    assert console.operator.cmd(change) == "OK"
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 2).code == "changed"


def test_a_small_change_of_one_value_is_noticed(console):
    call(server.ma3_get_cue_values, 1)
    console.sequence(1).cue(1).part(0).values[console.ui(7, "Dimmer")].level = 80.2
    assert error(server.ma3_delete_cue, 1).code == "changed"


def test_a_new_link_to_a_preset_is_noticed(console):
    call(server.ma3_get_cue_values, 2)
    part = console.sequence(1).cue(2).part(0)
    part.values[console.ui(1, "ColorRGB_R")].preset = None
    assert error(server.ma3_delete_cue, 2).code == "changed"


def test_changes_to_other_cues_do_not_matter(console):
    call(server.ma3_get_cue_values, 2)
    edit_as_operator(console, 3)
    call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)


def test_the_same_number_in_another_sequence_does_not_count(console):
    call(server.ma3_get_cue_values, 1, sequence=5)
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 1, sequence=1)
    assert e.code == "not_read"


def test_the_selected_sequence_can_change(console):
    """sequence=0 means another sequence now, and the cue there was never read."""
    call(server.ma3_get_cue_values, 1)
    console.agent.profile.selected_sequence = console.sequence(5)
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 1).code == "not_read"


def test_our_own_changes_do_not_count(console):
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    call(server.ma3_set_cue_timing, 2, fade_in=1)
    call(server.ma3_set_cue_trigger, 2, "Time", 3)
    call(server.ma3_set_cue_values, "2", {"Dimmer": 10}, 2)
    call(server.ma3_delete_cue, 2, dry_run=True)
    call(server.ma3_delete_cue, 2)
    assert console.sequence(1).cue(2) is None


def test_a_cue_that_was_made_here_counts_as_read(console):
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    call(server.ma3_apply_preset_to_cue, "4.2", "2", 10)


def test_a_deleted_cue_is_forgotten(console):
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_delete_cue, 2)
    console.sequence(1).add_cue(2, {(1, "Dimmer"): 5}, "From the operator")
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 2).code == "not_read"


def test_another_client_changed_it(console):
    call(server.ma3_get_cue_values, 2)
    other = ma3_comm.Connection("other")
    other.request("cue.props", {"cue": 2000, "sequence": 1, "timing": {"fade_in": 8}, "override": True}, changes=True)
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 2).code == "changed"


@pytest.mark.parametrize("read", [lambda: call(server.ma3_get_sequence_overview), lambda: call(server.ma3_get_cue_contents, 3)], ids=["overview", "contents"])
def test_what_is_enough_for_times_but_not_for_values(console, read):
    """It shows how many values there are, but not which. An overwrite would take away what the agent never saw."""
    read()
    call(server.ma3_set_cue_timing, 3, fade_in=1)
    for tool, args in ((server.ma3_apply_preset_to_cue, ("4.2", "1", 3)), (server.ma3_set_cue_values, ("1", {"Pan": 1}, 3, 0, 0, "", "overwrite")), (server.ma3_delete_cue, (3,))):
        e = error(tool, *args)
        assert e.code == "not_read" and "you have not read its values yet" in str(e) and "ma3_get_cue_values" in str(e)


def test_one_part_is_not_the_whole_cue(console):
    console.sequence(1).cue(2).add_part(1).values = {console.ui(101, "Dimmer"): Value(20, None, False)}
    call(server.ma3_get_cue_values, 2, part=1)
    assert error(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 2, mode="overwrite").code == "not_read"
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 2, mode="overwrite")


def test_a_cue_without_values_has_nothing_more_to_read(console):
    console.sequence(1).add_cue(7, {}, "Marker")
    call(server.ma3_get_cue_contents, 7)
    call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 7)


@pytest.mark.parametrize("moment", ["^Copy Sequence 1", "^At Preset"])
def test_a_change_while_the_edit_is_prepared(console, moment):
    """The operator stores the same cue between our check and our store."""
    call(server.ma3_get_cue_values, 2)
    console.after(moment, lambda: edit_as_operator(console))
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2, override=False)
    assert (e.code, e.ran) == ("changed", "no")
    assert console.cue_values(1, 2)[(9, "Dimmer")] == 33 and console.cue_values(1, 2)[(1, "ColorRGB_R")] == 100


def test_a_new_cue_of_the_operator_is_not_overwritten(console):
    """The cue did not exist when we looked, but the operator creates it before we store."""
    console.after("^At Preset", lambda: edit_as_operator(console, 10))
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 10)
    assert (e.code, e.ran) == ("changed", "no")
    assert console.cue_values(1, 10) == {(9, "Dimmer"): 33}


def test_a_cue_that_is_deleted_meanwhile_is_not_created_again(console):
    call(server.ma3_get_cue_values, 2)
    console.after("^At Preset", lambda: console.operator.cmd("Delete Sequence 1 Cue 2 /NoConfirmation"))
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 2).code == "changed"
    assert console.sequence(1).cue(2) is None


def test_somebody_stores_into_the_cue_right_after_the_edit_did(console):
    """The edit goes on with the times. Their values must not count as ours: the agent never saw them."""
    call(server.ma3_get_cue_values, 3)
    console.after("^Set Sequence 1 Cue 3 .*CueInFade", lambda: edit_as_operator(console, 3))
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3, fade_in=4)
    assert "Something else changed in cue 3 in sequence 1 at the same moment (values)" in " ".join(r["warnings"])
    assert console.cue_values(1, 3)[(9, "Dimmer")] == 33
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 12}, 3, mode="overwrite")
    assert (e.code, e.ran) == ("changed", "no")
    assert error(server.ma3_undo_change, r["cues"][0]["change_id"]).code == "changed"
    assert console.cue_values(1, 3)[(9, "Dimmer")] == 33


@pytest.mark.parametrize("command, field, now", [
    ('Label Sequence 1 Cue 2 Part 0 "Operator"', "name", lambda c: c.name == "Operator"),
    ('Set Sequence 1 Cue 2 Property "TrigType" "Follow"', "trigger_type", lambda c: c.trigger == "Follow"),
    ('Set Sequence 1 Cue 2 Part 0 Property "CueInFade" "9"', "fade_in", lambda c: c.part(0).times["cueinfade"] == 9),
], ids=["name", "trigger", "time"])
def test_somebody_changes_a_name_or_time_right_after_the_store(console, command, field, now):
    """An undo of the edit must not take it back."""
    call(server.ma3_get_cue_values, 2)
    console.after("^Store Sequence 1 Cue 2", lambda: console.operator.cmd(command))
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert f"at the same moment ({field})" in " ".join(r["warnings"]) and now(console.sequence(1).cue(2))
    assert error(server.ma3_set_cue_timing, 2, fade_in=1).code == "changed"
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert now(console.sequence(1).cue(2)) and console.cue_values(1, 2)[(1, "ColorRGB_R")] == 100


def test_somebody_stores_into_the_cue_before_it_is_checked(console):
    """Nobody can tell where that value comes from, so the edit reports it. The undo asks before it takes it away."""
    call(server.ma3_get_cue_values, 2)
    console.after("^Store Sequence 1 Cue 2", lambda: edit_as_operator(console))
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert (e.code, e.ran) == ("stored_wrong", "yes") and "1 values are in it that do not belong to this edit" in str(e)
    assert f'ma3_undo_change("{e.change_id}", override=True)' in str(e)
    assert error(server.ma3_undo_change, e.change_id).code == "changed"
    assert console.cue_values(1, 2)[(9, "Dimmer")] == 33
    call(server.ma3_undo_change, e.change_id, override=True)
    assert console.cue_values(1, 2) == {(f, a): v for f in range(1, 11) for a, v in RED.items()}


@pytest.mark.parametrize("cue", [1, 2])
def test_somebody_starts_the_same_new_sequence(console, cue):
    """Both begin with sequence 50. The operator was faster, and runs a cue of it already."""
    def operator():
        console.operator.cmd("Fixture 9 At 33")
        console.operator.cmd(f'Store Sequence 50 Cue {cue} /CueOnly "Off" /NoConfirmation')
        console.operator.cmd("ClearAll")
        console.operator.cmd(f"Goto Sequence 50 Cue {cue}")

    console.after("^At Preset", operator)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 1, sequence=50)
    assert (e.code, e.ran, e.retry_safe) == ("changed", "no", True) and "Somebody created sequence 50 just now" in str(e)
    assert state(console, 50).keys() == {cue * 1000} and console.cue_values(50, cue) == {(9, "Dimmer"): 33}
    assert by_agent(console) == []


@pytest.mark.parametrize("moment", ["before", "while it is prepared"])
def test_a_cue_that_somebody_deleted_does_not_come_back(console, moment):
    """The agent wants to add Pan to cue 3. There would be a cue 3 again, with nothing but Pan in it."""
    def delete():
        console.operator.cmd("Delete Sequence 1 Cue 3 /NoConfirmation")

    call(server.ma3_get_cue_values, 3)
    delete() if moment == "before" else when_reading(console, delete, cue=3)
    e = error(server.ma3_set_cue_values, "1 Thru 5", {"Pan": 20}, 3)
    assert (e.code, e.ran) == ("changed", "no") and console.sequence(1).cue(3) is None
    if moment == "before":
        assert "Somebody deleted cue 3 in sequence 1 since you last read it" in str(e)
        plan = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, dry_run=True)
        assert "Somebody deleted cue 3" in plan["cues"][0]["would_stop"]
        call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, override=True)


@pytest.mark.parametrize("read, knows", [
    (lambda: error(server.ma3_get_cue_values, 3), {3}), (lambda: call(server.ma3_get_sequence_overview, 1, 3, 4), {3}),
    (lambda: call(server.ma3_get_sequence_overview, 1, to_cue=2), {2}), (lambda: call(server.ma3_get_sequence_overview), {2, 3}),
    (lambda: call(server.ma3_get_sequence_overview, 5), set()),
], ids=["the cue", "from 3 to 4", "up to 2", "the whole list", "another sequence"])
def test_a_deleted_cue_can_be_created_when_the_agent_knows_that_it_is_gone(console, read, knows):
    for cue in (2, 3):
        call(server.ma3_get_cue_values, cue)
        console.operator.cmd(f"Delete Sequence 1 Cue {cue} /NoConfirmation")
    read()
    for cue in (2, 3):
        if cue in knows:
            call(server.ma3_set_cue_values, "1", {"Pan": 20}, cue)
        else:
            assert error(server.ma3_set_cue_values, "1", {"Pan": 20}, cue).code == "changed"


@pytest.mark.parametrize("tool, args, kwargs", [
    (server.ma3_set_cue_timing, (2,), {"fade_in": 1}), (server.ma3_set_cue_trigger, (2, "Go"), {}), (server.ma3_delete_cue, (2,), {}),
])
def test_an_edit_of_a_cue_that_somebody_deleted(console, tool, args, kwargs):
    call(server.ma3_get_cue_values, 2)
    console.operator.cmd("Delete Sequence 1 Cue 2 /NoConfirmation")
    e = error(tool, *args, **kwargs)
    assert (e.code, e.ran) == ("not_found", "no") and "Done so far" not in str(e)


@pytest.mark.parametrize("tool, args", [(server.ma3_set_cue_timing, (2, 0, 9)), (server.ma3_set_cue_trigger, (2, "Time", 3))])
def test_somebody_stores_while_a_time_is_changed(console, tool, args):
    """Times and values do not get in each other's way, but the agent does not know the new values."""
    call(server.ma3_get_cue_values, 2)
    console.after("^Set Sequence 1 Cue 2", lambda: edit_as_operator(console))
    r = call(tool, *args)
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 2).code == "changed"
    call(server.ma3_undo_change, r["change_id"])
    assert console.cue_values(1, 2)[(9, "Dimmer")] == 33


def test_a_preset_that_was_updated_does_not_change_the_cue(console):
    """The cue only says "red". What red is may change under it, that is what presets are for."""
    call(server.ma3_get_cue_values, 2)
    console.update_preset("4.1", {"ColorRGB_R": 90, "ColorRGB_G": 5, "ColorRGB_B": 0})
    call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 2)
    values = console.cue_values(1, 2)
    assert (values[(1, "Dimmer")], values[(1, "ColorRGB_R")], len(values)) == (10, 90, 31)


# ---- cues that cannot be read ------------------------------------------------------------------


@pytest.fixture
def unreadable(console):
    """The console says that cues hold values, but does not hand them out."""
    console.quirks.values_unreadable = True
    for cue in (2, 3):
        call(server.ma3_get_cue_values, cue)
    return console


@pytest.mark.parametrize("tool, args, kwargs", [
    (server.ma3_delete_cue, (2,), {}), (server.ma3_apply_preset_to_cue, ("4.2", "1", 2), {}),
    (server.ma3_set_cue_values, ("1", {"Dimmer": 5}, 2), {"mode": "overwrite"}),
])
def test_a_cue_that_cannot_be_read_is_not_changed(unreadable, tool, args, kwargs):
    """Nobody can tell what would be lost, or whether somebody changed it since."""
    before = state(unreadable)
    e = error(tool, *args, **kwargs)
    assert (e.code, e.ran) == ("unreadable", "no")
    assert state(unreadable) == before
    plan = call(tool, *args, **kwargs, dry_run=True)
    assert "does not hand them out" in (plan.get("would_stop") or plan["cues"][0]["would_stop"])
    # Times are no problem: they can be read.
    call(server.ma3_set_cue_timing, 2, fade_in=1)


def test_a_cue_that_cannot_be_read_can_be_brought_back(unreadable):
    before = state(unreadable)
    r = call(server.ma3_delete_cue, 2, override=True)
    assert unreadable.sequence(1).cue(2) is None and r["backup"]["sequence"] == 9900
    assert "the copy could not be checked" in " ".join(r["warnings"])
    u = call(server.ma3_undo_change, r["change_id"])
    assert "I could not check that they are the old ones" in " ".join(u["warnings"])
    assert state(unreadable) == before


@pytest.mark.parametrize("tool, args", [(server.ma3_delete_cue, (2,)), (server.ma3_set_cue_values, ("1", {"Zoom": 5}, 2))])
@pytest.mark.usefixtures("careful")
def test_a_cue_that_cannot_be_read_could_track_into_the_running_one(unreadable, tool, args):
    unreadable.operator.cmd("Goto Sequence 1 Cue 3")
    before = state(unreadable)
    e = error(tool, *args, override=True)
    assert e.code == "would_change_stage"
    assert state(unreadable) == before


# ---- timing and trigger ----------------------------------------------------------------------


def test_timing(console):
    call(server.ma3_get_cue_contents, 2)
    r = call(server.ma3_set_cue_timing, 2, fade_in=1.5, fade_out=0, delay_in=0.25, delay_out=2, snap_delay=0.1, name="Slow")
    assert console.sequence(1).cue(2).part(0).times == {
        "cueinfade": 1.5, "cueoutfade": 0, "cueindelay": 0.25, "cueoutdelay": 2, "snapdelay": 0.1}
    assert (r["fade_in"], r["fade_out"], r["delay_in"], r["delay_out"], r["snap_delay"], r["name"]) == (1.5, 0, 0.25, 2, 0.1, "Slow")


READOUTS = [("Seconds", "10d11h23m45"), ("30 fps", "10d11h23m45"), ("25 fps", "10.11:23:45"), ("Seconds", "251:23:45"), ("24 fps", "251h23m45")]


@pytest.mark.parametrize("frames, style", READOUTS)
def test_times_are_understood_however_the_console_shows_them(console, frames, style):
    """The user profile decides: 1m15.50, 1m15:15, 1:15.50 or 1:15:12, and days only when it is set so."""
    console.agent.profile._props.update(framereadout=frames, timedisplayformat=style)
    call(server.ma3_get_cue_values, 2)
    long = 13 * 3600 + 53 * 60 + 20.5
    r = call(server.ma3_set_cue_timing, 2, fade_in=75.5, delay_in=long, fade_out=0.04)
    assert (r["fade_in"], r["delay_in"], r["fade_out"]) == pytest.approx((75.5, long, 0.04), abs=0.05)
    r = call(server.ma3_set_cue_trigger, 2, "Time", 45000)
    assert r["trigger_time"] == 45000
    part = console.sequence(1).cue(2).part(0)
    assert (part.times["cueinfade"], part.times["cueindelay"]) == (75.5, long)
    # Reading the time again gives the same, so nobody seems to have changed the cue.
    call(server.ma3_set_cue_timing, 2, fade_in=3)


@pytest.mark.parametrize("frames, style", READOUTS)
def test_times_of_more_than_a_day(console, frames, style):
    """1d2h3m4, 1.02:03:04, 26:03:04 or 26h3m4. Somebody can have set it at the console."""
    console.agent.profile._props.update(framereadout=frames, timedisplayformat=style)
    seconds = 26 * 3600 + 3 * 60 + 4
    console.sequence(1).cue(2).part(0).times["cueinfade"] = seconds
    assert call(server.ma3_get_cue_contents, 2)["fade_in"] == seconds


def test_timing_that_does_not_stick_is_an_error(console):
    console.quirks.ignore_set = "always"
    e = error(server.ma3_set_cue_timing, 2, fade_in=1.5, override=True)
    assert (e.code, e.ran) == ("not_applied", "yes")


@pytest.mark.parametrize("kwargs", [{"fade_in": -1}, {"fade_in": 1e9}, {}, {"part": 7, "fade_in": 1}])
def test_bad_timing(console, kwargs):
    assert error(server.ma3_set_cue_timing, 2, override=True, **kwargs).ran == "no"


def test_a_cue_that_does_not_exist(console):
    for e in (error(server.ma3_set_cue_timing, 99, fade_in=1), error(server.ma3_set_cue_trigger, 99, "Go"),
              error(server.ma3_delete_cue, 99), error(server.ma3_set_cue_timing, 1, sequence=99, fade_in=1)):
        assert (e.code, e.ran) == ("not_found", "no")


@pytest.mark.parametrize("kind, time, expected", [
    ("time", 4, ("Time", 4)), ("Follow", 1.5, ("Follow", 1.5)), ("Follow", 0, ("Follow", 0)), ("go", 0, ("Go", 0)), ("BPM", 0, ("BPM", 0)),
])
def test_trigger(console, kind, time, expected):
    call(server.ma3_get_cue_contents, 2)
    r = call(server.ma3_set_cue_trigger, 2, kind, time)
    assert (console.sequence(1).cue(2).trigger, console.sequence(1).cue(2).trigger_time) == expected
    assert (r["trigger_type"], r["trigger_time"]) == expected


def test_bad_trigger(console):
    assert error(server.ma3_set_cue_trigger, 2, "whenever").code == "bad_argument"
    assert error(server.ma3_set_cue_trigger, 2, "Time", -1).code == "bad_argument"


# ---- deleting --------------------------------------------------------------------------------


def test_delete_shows_first_what_would_happen(console):
    r = call(server.ma3_delete_cue, 2, dry_run=True)
    assert (r["name"], r["values"], r["dry_run"]) == ("Verse", 30, True)
    assert r["tracks_into"] == {"from_cue": 3, "to_cue": 4.5, "cues": 2}
    assert "not read" in r["would_stop"]
    assert console.sequence(1).cue(2)


def test_delete_makes_a_backup(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_delete_cue, 2)
    assert r["deleted"] is True
    backup = console.sequence(r["backup"]["sequence"])
    assert backup.name == "MCP Backup"
    assert len(backup.cue(r["backup"]["cue"]).part(0).values) == 30


def test_the_operator_stops_the_agent_right_after_a_delete(console):
    """The answer has to say what is needed to bring the cue back."""
    before = state(console)
    call(server.ma3_get_cue_values, 2)

    def stop():
        console.operator.cmd('SetGlobalVariable "MCP_MODE" "read"')

    in_the_next_frame(console, "^Delete", stop)
    r = call(server.ma3_delete_cue, 2)
    assert r["deleted"] is True and console.sequence(1).cue(2) is None
    assert error(server.ma3_undo_change, r["change_id"]).code == "locked"
    console.operator.cmd('SetGlobalVariable "MCP_MODE" "program"')
    call(server.ma3_undo_change, r["change_id"])
    assert state(console) == before


@pytest.mark.parametrize("cue, stops", [(1, False), (2, True), (3, True), (4.5, False)])
@pytest.mark.usefixtures("careful")
def test_delete_while_the_sequence_runs(console, cue, stops):
    """Runs in cue 3: the colors of cue 2 are on stage, the dimmers of cue 1 are not."""
    play(console, "Goto Sequence 1 Cue 3")
    call(server.ma3_get_cue_values, cue)
    if stops:
        e = error(server.ma3_delete_cue, cue)
        assert (e.code, e.ran) == ("would_change_stage", "no")
    else:
        call(server.ma3_delete_cue, cue)
    assert console.stage_changes == []


@pytest.mark.usefixtures("careful")
def test_deleting_the_next_cue_can_start_the_one_behind_it(console):
    play(console, "Goto Sequence 1 Cue 2")
    console.sequence(1).cue(4.5).trigger = "Time"
    call(server.ma3_get_cue_values, 3)
    e = error(server.ma3_delete_cue, 3)
    assert e.code == "would_change_stage" and "starts by itself" in str(e)


# ---- backups --------------------------------------------------------------------------------------


def test_a_bad_backup_stops_the_edit(console):
    console.quirks.copy_drops = True
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert (e.code, e.ran) == ("backup_failed", "no")
    assert state(console) == before
    call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, backup=False)


def test_a_backup_that_holds_the_values_but_no_recipe(console):
    """It is not known whether Copy keeps recipes. The values are the same, so the edit goes on, with a warning."""
    console.quirks.copy_bakes = True
    for v in console.sequence(1).cue(2).part(0).values.values():
        v.cooked = True
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert "not every detail" in r["warnings"][0]
    u = call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert "not every detail" in u["warnings"][0]
    assert state(console) == before


def test_the_cue_only_setting_of_the_user_does_not_count(console):
    """It is also there for a copy over a cue, so without the options of our commands the next cue would get values."""
    console.agent.profile.StorePreferences._props["cueonly"] = "On"
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_set_cue_values, "1", {"Zoom": 40}, 2)
    deleted = call(server.ma3_delete_cue, 2, override=True)
    assert state(console)[3000] == before[3000] and "next_cue" not in deleted
    for change in (deleted["change_id"], r["cues"][0]["change_id"]):
        call(server.ma3_undo_change, change)
    assert state(console) == before


def test_backups_go_into_one_sequence(console):
    for cue in (1, 2, 3):
        call(server.ma3_get_cue_values, cue)
    r = call(server.ma3_program_cues, [{"cue": c, "looks": [{"fixtures": "1", "presets": ["2.1"]}]} for c in (1, 2, 3)])
    assert [c["backup"] for c in r["cues"]] == [{"sequence": 9900, "cue": n} for n in (2, 3, 4)]
    names = [c.name for c in console.sequence(9900).cues[1:]]
    assert [n[:11] for n in names] == ["Seq 1 Cue 1", "Seq 1 Cue 2", "Seq 1 Cue 3"]
    status = call(server.ma3_status)
    assert (status["backup_sequence"], status["backups"]) == (9900, 3)


def test_a_backup_sequence_is_found_by_name(console):
    console.add_sequence(9900, "Of the operator")
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert r["cues"][0]["backup"]["sequence"] == 9901
    assert console.sequence(9900).cues == []


def test_a_cue_without_values_is_backed_up_too(console):
    """It can still hold a command, times and a name."""
    console.sequence(1).add_cue(7, {}, "Marker").part(0).command = "Go+ Macro 5"
    call(server.ma3_get_cue_values, 7)
    backup = call(server.ma3_delete_cue, 7)["backup"]
    assert console.sequence(backup["sequence"]).cue(backup["cue"]).part(0).command == "Go+ Macro 5"


def test_new_cues_need_no_backup(console):
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 10)
    assert "backup" not in r["cues"][0]
    assert console.sequence(9900) is None


# ---- change log ----------------------------------------------------------------------------------------


def test_the_change_log(console):
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    call(server.ma3_set_cue_timing, 2, fade_in=4)
    console.quirks.ignore_set = "always"
    error(server.ma3_set_cue_timing, 2, fade_in=6)
    r = call(server.ma3_get_change_log)
    assert [(c["summary"], c["state"]) for c in r["changes"]] == [
        ("Set fade_in 6 in sequence 1 cue 2", "failed"),
        ("Set fade_in 4 in sequence 1 cue 2", "done"),
        ("Stored preset 4.2 on 1 Thru 5 in sequence 1 cue 2", "done"),
    ]
    assert r["changes"][0]["client"] == "test agent"
    assert len(call(server.ma3_get_change_log, 1)["changes"]) == 1

    lines = change_log(console)
    assert [line["state"] for line in lines] == ["started", "done", "started", "done", "started", "failed"]
    target = lines[3]["targets"][0]
    assert (target["before"]["props"]["parts"][0]["fade_in"], target["after"]["props"]["parts"][0]["fade_in"]) == (2, 4)


def test_a_long_change_log(console):
    """After a restart of onPC only the file knows the changes. Decoding all of it took 14 seconds."""
    path = Path(console.global_vars.data["MCP_IPC_DIR"]) / "mcp_changes.log"
    call(server.ma3_get_cue_values, 2)
    first = call(server.ma3_set_cue_timing, 2, fade_in=4)["change_id"]
    undo = call(server.ma3_undo_change, first)["change_id"]
    redo = call(server.ma3_undo_change, undo)["change_id"]
    line = json.dumps({"by": "x", "id": "260101-120000-%d", "kind": "cue", "note": "x" * 700, "state": "done", "summary": "Old"}, separators=(",", ":"))
    with path.open("a") as f:
        f.writelines(line.replace("%d", str(i)) + "\n" for i in range(3000))
        f.write(f'{{"by":"x","id":"{redo}","sta\n')  # a line that was cut off. The one before still counts
    console.kill()
    console.wait(lambda: not console.calls)
    console.lua.execute("MCP_SERVER_STATE = nil")
    console.load_plugin()
    console.call()
    call(server.ma3_status)
    frames = console.frames
    r = call(server.ma3_get_change_log, 5)
    assert [c["id"] for c in r["changes"]] == [f"260101-120000-{i}" for i in range(2999, 2994, -1)] and r["total"] == 3003
    assert console.frames - frames < 60
    assert error(server.ma3_undo_change, undo).code == "already_undone"  # by the redo
    assert error(server.ma3_undo_change, "260101-120000-7").code == "cannot_undo"
    assert error(server.ma3_undo_change, "260101-120000").code == "not_found"
    call(server.ma3_undo_change, redo)
    assert console.sequence(1).cue(2).part(0).times["cueinfade"] == 2


def test_changes_that_are_refused_are_not_in_the_log(console):
    error(server.ma3_delete_cue, 2)
    error(server.ma3_apply_preset_to_cue, "9.9", "1", 2)
    assert change_log(console) == []


def test_an_interrupted_edit_is_in_the_log(console, impatient):
    call(server.ma3_get_cue_values, 2)
    console.after("^Store Sequence 1", console.kill)
    error(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    console.wait(lambda: not console.calls)
    console.call()
    change = call(server.ma3_get_change_log)["changes"][0]
    assert change["state"] == "started"
    call(server.ma3_recover)
    e = error(server.ma3_undo_change, change["id"])
    assert e.code == "interrupted"
    call(server.ma3_undo_change, change["id"], override=True)
    assert console.cue_links(1, 2) == {"4.1"}


def test_the_operator_sees_the_changes_in_the_system_monitor(console):
    call(server.ma3_list_fixtures)
    call(server.ma3_apply_preset_to_cue, "4.2", "1", 10)
    error(server.ma3_delete_cue, 2)
    assert console.messages[-2] == "MCP: test agent: Stored preset 4.2 on 1 in sequence 1 cue 10"
    assert console.messages[-1].startswith("MCP: test agent: deleting failed: Cue 2 in sequence 1 exists and you have not read")
    assert not [m for m in console.messages if "fix.list" in m or "the list" in m]
