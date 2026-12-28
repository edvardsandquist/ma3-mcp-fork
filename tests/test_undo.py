"""Taking changes back, and what happens to newer work then."""

import pytest
from conftest import call, edit_as_operator, error, look_of, spots, state, when_reading
from fake_ma3 import Value

from ma3_mcp import ma3_comm, server
from ma3_mcp.errors import MA3Error

CHANGES = {
    "new cue": lambda: call(server.ma3_apply_preset_to_cue, "4.1", "1", 10, name="New"),
    "merge": lambda: call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, fade_in=7, name="Changed"),
    "overwrite": lambda: call(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 2, mode="overwrite", fade_out=1),
    "new part": lambda: call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, part=1),
    "cue only": lambda: call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True),
    "timing": lambda: call(server.ma3_set_cue_timing, 2, fade_in=9, fade_out=1, delay_in=3, name="Other"),
    "new out time": lambda: call(server.ma3_set_cue_timing, 3, fade_out=4, delay_out=1),
    "trigger": lambda: call(server.ma3_set_cue_trigger, 2, "Follow", 3),
    "delete": lambda: call(server.ma3_delete_cue, 2),
    "delete with a part": lambda: call(server.ma3_delete_cue, 6),
}


@pytest.mark.parametrize("keeps_props, keeps_flags", [(True, True), (False, True), (False, False)],
                         ids=["copy-keeps-times", "copy-brings-all", "copy-brings-times"])
@pytest.mark.parametrize("change", CHANGES)
def test_undo_puts_everything_back(console, change, keeps_props, keeps_flags):
    console.quirks.copy_keeps_props, console.quirks.copy_keeps_flags = keeps_props, keeps_flags
    main = console.sequence(1)
    main.cue(2).trigger, main.cue(2).trigger_time = "Time", 75
    main.cue(2).part(0).command = 'Go+ Macro "Haze"'
    main.cue(2).part(0).times["cueindelay"] = 95.5
    main.cue(2).release = main.cue(2).breaks = True
    part = main.add_cue(6, {(1, "Dimmer"): 10}, "Two parts", CueInFade=3700).add_part(1)
    part.values, part.name, part.tracking_distance = {console.ui(2, "Dimmer"): Value(25, None, False)}, "Slow", "Δ+2.5"
    main.cue(6).asserts = True
    for cue in (2, 3, 6):
        call(server.ma3_get_cue_values, cue)
    before = state(console)
    r = CHANGES[change]()
    assert state(console) != before
    change_id = r.get("change_id") or r["cues"][0]["change_id"]
    u = call(server.ma3_undo_change, change_id)
    assert state(console) == before
    assert u["undone"] == change_id and "warnings" not in u
    assert error(server.ma3_undo_change, change_id).code == "already_undone"
    # What was restored counts as read, so the work can go on.
    if change != "new cue":
        call(server.ma3_set_cue_timing, 6 if "part" in change and "delete" in change else 2, fade_in=1)


@pytest.mark.parametrize("word", ["No", "None", "", "something else"])
def test_undo_of_a_copy_that_brings_a_release_along(console, word):
    """The operator took the release away since the backup was made. It is not known how to unset it with a command."""
    main = console.sequence(1)
    main.cue(2).release = True
    call(server.ma3_get_cue_values, 2)
    first = call(server.ma3_delete_cue, 2)["change_id"]
    second = call(server.ma3_undo_change, first)["change_id"]
    main.cue(2).release = False
    call(server.ma3_get_cue_values, 2)
    without = state(console)
    third = call(server.ma3_delete_cue, 2)
    # As if the copy had been made while the release was still there.
    main_backup = console.sequence(9900).cue(third["backup"]["cue"])
    main_backup.release = True
    console.quirks.unset_flag = word
    u = call(server.ma3_undo_change, third["change_id"])
    if word == "something else":
        assert u["warnings"] == ["Not everything about cue 2 could be put back. Please check: release."]
    else:
        assert "warnings" not in u and state(console) == without
    assert second != first


@pytest.mark.parametrize("word", ["None", "CueTiming", "something else"])
def test_undo_of_an_out_time_that_was_not_set_before(console, word):
    """The manual calls it "None", the console shows "CueTiming". It is not known which of them it takes."""
    console.quirks.unset_word = word
    before = state(console)
    r = call(server.ma3_set_cue_timing, 3, fade_out=4, delay_out=1, override=True)
    u = call(server.ma3_undo_change, r["change_id"])
    if word == "something else":
        assert u["warnings"] == ["Not everything about cue 3 could be put back. Please check: delay_out, fade_out."]
    else:
        assert "warnings" not in u and state(console) == before


@pytest.mark.parametrize("command", ["Go+ Macro 5", 'Go+ Macro "Haze"', "Go+ Macro $last", 'SetUserVariable "a" "$b"'])
def test_undo_brings_the_command_back_as_it_was(console, command):
    """The command line would replace $last by its content, and a quote would end the text."""
    console.sequence(1).cue(2).part(0).command = command
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_delete_cue, 2)
    console.sequence(9900).cue(r["backup"]["cue"]).part(0).command = ""  # in case Copy does not bring it along
    call(server.ma3_undo_change, r["change_id"])
    assert console.sequence(1).cue(2).part(0).command == command
    assert console.sent(r"\$") == []


def test_undo_does_not_touch_newer_work(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    edit_as_operator(console)
    before = state(console)
    e = error(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert (e.code, e.ran) == ("changed", "no")
    assert state(console) == before
    call(server.ma3_undo_change, r["cues"][0]["change_id"], override=True)
    assert (9, "Dimmer") not in console.cue_values(1, 2)


def test_undo_while_the_sequence_runs(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    console.operator.cmd("Goto Sequence 1 Cue 2")
    console.stage_changes.clear()
    e = error(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert console.stage_changes == []


def test_undo_that_would_start_the_next_cue(console):
    """The sequence runs in cue 1. Cue 2 comes back with its old trigger, or cue 2 goes and cue 3 is next."""
    for cue in (2, 3):
        console.sequence(1).cue(cue).trigger = "Follow"
        call(server.ma3_get_cue_values, cue)
    changes = [call(server.ma3_set_cue_trigger, 2, "Go")["change_id"], call(server.ma3_delete_cue, 2)["change_id"],
               call(server.ma3_apply_preset_to_cue, "4.1", "1", 1.5)["cues"][0]["change_id"]]
    console.operator.cmd("Goto Sequence 1 Cue 1")
    console.stage_changes.clear()
    e = error(server.ma3_undo_change, changes[2])
    assert e.code == "would_change_stage" and "cue 3 would be next, and it starts by itself (trigger Follow)" in str(e)
    console.operator.cmd("Off Sequence 1")
    call(server.ma3_undo_change, changes[2])
    call(server.ma3_undo_change, changes[1])
    console.operator.cmd("Goto Sequence 1 Cue 1")
    console.stage_changes.clear()
    e = error(server.ma3_undo_change, changes[0])
    assert (e.code, e.ran) == ("would_change_stage", "no") and "cue 2 is next and would start by itself (trigger Follow)" in str(e)
    assert console.stage_changes == []


def test_undo_of_a_delete_that_would_start_the_cue(console):
    console.sequence(1).cue(2).trigger = "Time"
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_delete_cue, 2)
    console.operator.cmd("Goto Sequence 1 Cue 1")
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("would_change_stage", "no") and "cue 2 would be next, and it starts by itself (trigger Time)" in str(e)
    assert console.sequence(1).cue(2) is None


def test_undo_that_brings_the_first_cue_back(console):
    """Cue 1 was deleted, and the show started with cue 2. The dimmers of cue 1 would track into it."""
    call(server.ma3_get_cue_values, 1)
    r = call(server.ma3_delete_cue, 1)
    console.operator.cmd("Goto Sequence 1 Cue 2")
    console.stage_changes.clear()
    assert "where this would change 10 values by tracking" in call(server.ma3_undo_change, r["change_id"], dry_run=True)["live_effect"]
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert console.sequence(1).cue(1) is None and console.stage_changes == []


@pytest.mark.parametrize("keeps_flags", [True, False], ids=["the copy releases", "the release comes later"])
def test_undo_that_brings_a_release_back(console, keeps_flags):
    """Everything that tracks into the running cue 3 would go away with it."""
    console.quirks.copy_keeps_flags = keeps_flags
    console.sequence(1).add_cue(2.5, {(1, "Dimmer"): 40}, "Clean").release = True
    call(server.ma3_get_cue_values, 2.5)
    r = call(server.ma3_delete_cue, 2.5)
    console.operator.cmd("Goto Sequence 1 Cue 3")
    console.stage_changes.clear()
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("would_change_stage", "no") and "would change 30 values by tracking" in str(e)
    assert console.stage_changes == [] and console.sequence(1).cue(2.5) is None


@pytest.mark.parametrize("flag, attribute, would", [
    ("release", "Dimmer", "could change 30 values"), ("release", "Tilt", "would change 1 value (perhaps 31)"), ("distance", "Tilt", "could change 1 value")])
def test_undo_that_may_lose_a_release_for_a_moment(console, flag, attribute, would):
    """
    A copy may come without the release or the tracking distance. They would be set right behind it, but
    until then something else tracks into the running cue 3.
    """
    console.quirks.copy_keeps_flags = False
    cue = console.sequence(1).add_cue(2.5, {(1, attribute): 40}, "Clean")
    if flag == "release":
        cue.release = True
    else:
        cue.part(0).tracking_distance = "2.5"
    call(server.ma3_get_cue_values, 2.5)
    r = call(server.ma3_set_cue_values, "1", {attribute: 50}, 2.5, mode="overwrite")["cues"][0]
    console.operator.cmd("Goto Sequence 1 Cue 3")
    console.stage_changes.clear()
    before = state(console)
    said = call(server.ma3_undo_change, r["change_id"], dry_run=True)["live_effect"]
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("would_change_stage", "no") and said in str(e) and f"where this {would} by tracking" in said
    assert state(console) == before and console.stage_changes == []


@pytest.mark.parametrize("runs", [3, 4.5])
def test_undo_with_cue_only_while_a_later_cue_runs(console, runs):
    """
    Cue 3 holds the old colors for the cues behind it. They look the same before and after the undo,
    but not when cue 3 lost these colors and cue 2 does not have its own back yet.
    """
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    console.operator.cmd(f"Goto Sequence 1 Cue {runs}")
    console.stage_changes.clear()
    if runs == 4.5:
        call(server.ma3_undo_change, r["change_id"])
        assert console.cue_values(1, 2) == spots(range(1, 11), {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0})
    else:  # cue 3 itself is running, and values are taken out of it
        assert error(server.ma3_undo_change, r["change_id"]).code == "would_change_stage"
        call(server.ma3_undo_change, r["change_id"], allow_live=True)
    assert console.stage_changes == []


def test_go_in_the_middle_of_an_undo_with_cue_only(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    console.operator.cmd("Goto Sequence 1 Cue 1")
    look = look_of(console, 3)
    console.after("^Copy Sequence 9900 ", lambda: console.operator.cmd("Goto Sequence 1 Cue 3"))
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "would_change_stage" and "The undo is not complete" in str(e)
    assert look_of(console, 3) == look


@pytest.mark.parametrize("runs", [2, 3, 4.5])
def test_undo_of_an_undo_with_cue_only_while_the_sequence_runs(console, runs):
    """Now cue 3 needs its colors first. Cue 2 on its own would change what tracks behind it."""
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    after = state(console)
    u = call(server.ma3_undo_change, r["change_id"])
    console.operator.cmd(f"Goto Sequence 1 Cue {runs}")
    console.stage_changes.clear()
    if runs == 4.5:
        call(server.ma3_undo_change, u["change_id"])
        assert state(console) == after
    else:
        assert error(server.ma3_undo_change, u["change_id"]).code == "would_change_stage"
        call(server.ma3_undo_change, u["change_id"], allow_live=True)
    assert len(console.stage_changes) == (1 if runs == 2 else 0)


@pytest.mark.parametrize("action, code", [
    (lambda c: edit_as_operator(c, 3), "changed"), (lambda c: c.operator.cmd("Goto Sequence 1 Cue 3"), "would_change_stage"),
], ids=["stores", "goes"])
def test_the_operator_does_something_with_the_second_cue_of_an_undo(console, action, code):
    """Right before the first step. Then this one must not be done either."""
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    after = state(console)
    console.after("^Copy Sequence 1 Cue 3 At Sequence 9900 ", lambda: action(console))
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == (code, "no") and "not complete" not in str(e)
    assert state(console)[2000] == after[2000]
    assert (console.cue_values(1, 3).get((9, "Dimmer")) == 33) == (code == "changed")


def test_undo_with_cue_only_that_needs_preview_while_it_is_in_use(console):
    """Cue 3 was empty before. That can only be brought back in Preview, so cue 2 must not be put back either."""
    console.quirks.shared_preview = True
    console.sequence(1).cue(3).part(0).values = {}
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    after = state(console)
    for text in ("Preview On", "Fixture 8 At 12"):
        console.operator.cmd(text)
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("preview_in_use", "no") and state(console) == after


def test_the_operator_takes_a_value_out_of_the_next_cue(console):
    """While cue 2 is stored with cue_only, which writes into cue 3. The undo must not bring that value back."""
    call(server.ma3_get_cue_values, 2)
    console.after("^Store Sequence 1 Cue 2 ", lambda: console.sequence(1).cue(3).part(0).values.pop(console.ui(9, "Dimmer")))
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("changed", "no") and "cue 3" in str(e)
    assert (9, "Dimmer") not in console.cue_values(1, 3)


def test_the_operator_sets_a_trigger_while_a_part_is_taken_out(console):
    """The undo only has to delete that part. Nothing else about the cue is its business."""
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_set_cue_values, "101", {"Dimmer": 40}, 2, part=1)["cues"][0]
    console.after("^Delete Sequence 1 Cue 2 Part 1 ", lambda: console.operator.cmd('Set Sequence 1 Cue 2 Property "TrigType" "Follow"'))
    call(server.ma3_undo_change, r["change_id"])
    assert console.sequence(1).cue(2).trigger == "Follow" and console.sequence(1).cue(2).part(1) is None


def in_the_next_frame(console, pattern, action):
    """Does something once, in the frame after the next matching command of the plugin."""
    console.commands.clear()

    def look():
        if console.sent(pattern):
            console.on_frame.remove(look)
            action()

    console.on_frame.append(look)


@pytest.mark.parametrize("change, command", [
    ("values", "^Copy Sequence 9900 "), ("first values", "^Store Sequence 1 "), ("a part", "^Delete Sequence 1 "),
])
def test_the_operator_sets_a_trigger_right_after_a_command_of_an_undo(console, change, command):
    """That is no trace of the undo, so it stays, and taking the undo back does not touch it either."""
    cue = console.sequence(1).cue(2)
    if change == "first values":
        cue.part(0).values = {}
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 40}, 2, part=1 if change == "a part" else 0)["cues"][0]
    in_the_next_frame(console, command, lambda: console.operator.cmd('Set Sequence 1 Cue 2 Property "TrigType" "Follow"'))
    u = call(server.ma3_undo_change, r["change_id"])
    assert cue.trigger == "Follow" and "Something else changed in cue 2 at the same moment (trigger_time, trigger_type)" in u["warnings"][0]
    assert "warnings" not in call(server.ma3_undo_change, u["change_id"])
    assert cue.trigger == "Follow"


def test_the_operator_sets_the_time_of_a_trigger_that_an_undo_takes_back(console):
    """Type and time belong together, so both stay."""
    cue = console.sequence(1).cue(2)
    call(server.ma3_get_cue_values, 2)
    look = {"cue": 2, "looks": [{"fixtures": "1", "values": {"Dimmer": 40}}], "trigger_type": "Time", "trigger_time": 5}
    r = call(server.ma3_program_cues, [look])["cues"][0]
    in_the_next_frame(console, "^Copy Sequence 9900 ", lambda: console.operator.cmd('Set Sequence 1 Cue 2 Property "TrigTime" "8"'))
    u = call(server.ma3_undo_change, r["change_id"])
    assert (cue.trigger, cue.trigger_time) == ("Time", 8) and "(trigger_time, trigger_type)" in u["warnings"][0]
    e = error(server.ma3_undo_change, u["change_id"])  # it would set the time to 5
    assert e.code == "changed" and "trigger_time, trigger_type" in str(e)


def test_a_console_that_takes_a_moment_to_copy(console):
    """Name and trigger of the backup get into the cue one frame after its values. That was nobody else."""
    cue = console.sequence(1).cue(2)
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 40}, 2)["cues"][0]
    console.operator.cmd('Set Sequence 1 Cue 2 Property "TrigType" "Follow"')

    def copy():
        backup = console.sequence(9900).cue(r["backup"]["cue"])
        cue.part(0).name, cue.trigger = backup.name, backup.trigger
        assert (cue.name, cue.trigger) != ("Verse", "Follow")

    in_the_next_frame(console, "^Copy Sequence 9900 ", copy)
    assert "warnings" not in call(server.ma3_undo_change, r["change_id"])
    assert (cue.name, cue.trigger) == ("Verse", "Follow")


@pytest.mark.parametrize("trigger", [("Time", 5), ("Follow", 2)], ids=["only the time", "only the type"])
def test_undo_of_half_a_trigger(console, trigger):
    """MA3 forgets the time when the type changes, so they belong together."""
    cue = console.sequence(1).cue(3)
    cue.trigger, cue.trigger_time = "Time", 2.0
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_set_cue_trigger, 3, *trigger)
    assert (cue.trigger, cue.trigger_time) == trigger
    assert "warnings" not in call(server.ma3_undo_change, r["change_id"])
    assert (cue.trigger, cue.trigger_time) == ("Time", 2)


def test_undo_in_a_cue_with_a_release_while_a_later_one_runs(console):
    """It only takes a part out again. The release is still there, so nothing new gets into cue 4.5."""
    console.sequence(1).cue(3).release = True
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_set_cue_values, "1", {"Pan": 40}, 3, part=1)["cues"][0]
    console.operator.cmd("Goto Sequence 1 Cue 4.5")
    console.stage_changes.clear()
    call(server.ma3_undo_change, r["change_id"])
    assert console.stage_changes == [] and console.sequence(1).cue(3).part(1) is None


def test_undo_with_cue_only_that_stored_a_foreign_value(console):
    """The value of the operator went into cue 2, and what it replaced there into cue 3. Both go away again."""
    console.quirks.store_foreign = True
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    console.operator.cmd("Fixture 9 At 33")
    console.operator.cmd('Attribute "ColorRGB_R" At 20')
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)
    assert e.code == "stored_wrong" and console.cue_values(1, 3)[(9, "ColorRGB_R")] == 100
    assert f'ma3_undo_change("{e.change_id}", override=True)' in str(e)
    console.quirks.store_foreign = False
    call(server.ma3_undo_change, e.change_id, override=True)
    assert state(console) == before


def test_undo_that_needs_preview_while_it_is_in_use(console):
    """Cue 3 was empty, and no copy of nothing brings that back. It is emptied in Preview, but somebody works there."""
    console.sequence(1).cue(4.5).part(0).values = {}
    for cue in (2, 4.5):
        call(server.ma3_get_cue_values, cue)
    r = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 4.5)["cues"][0]
    console.agent.cmd("Preview On")
    before = state(console)
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("in_preview", "no") and state(console) == before
    console.agent.cmd("Preview Off")
    call(server.ma3_undo_change, r["change_id"])
    assert console.cue_values(1, 4.5) == {}


def test_undo_with_cue_only_that_did_not_change_the_next_cue(console):
    """Cue 3 has dimmers of its own, so there was nothing to keep. Then it has nothing to do with this change."""
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 2, cue_only=True)["cues"][0]
    assert r["next_cue"] == {"cue": 3, "changed": False} and state(console)[3000] == before[3000]
    edit_as_operator(console, 3)
    console.operator.cmd("Goto Sequence 1 Cue 3")
    console.stage_changes.clear()
    call(server.ma3_undo_change, r["change_id"])
    assert console.cue_values(1, 3)[(9, "Dimmer")] == 33 and state(console)[2000] == before[2000]
    assert console.stage_changes == []


@pytest.mark.parametrize("runs", [1, 2])
def test_undo_of_a_part_while_its_values_are_on_stage(console, runs):
    """
    The dimmers of cue 1 went to a part of their own, for another fade time. When that part is deleted
    before they are back in the main part, the lights go out.
    """
    call(server.ma3_get_cue_values, 1)
    before = state(console)
    r = call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 80}, 1, part=1, fade_in=10)["cues"][0]
    assert console.cue_values(1, 1) == {}
    console.operator.cmd(f"Goto Sequence 1 Cue {runs}")
    console.stage_changes.clear()
    if runs == 1:  # it can be fading in right now
        assert error(server.ma3_undo_change, r["change_id"]).code == "would_change_stage"
    call(server.ma3_undo_change, r["change_id"], allow_live=runs == 1)
    assert console.stage_changes == [] and state(console) == before


def test_undo_when_the_backup_is_gone(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    backup = r["cues"][0]["backup"]
    console.operator.cmd(f"Delete Sequence {backup['sequence']} Cue {backup['cue']} /NoConfirmation")
    before = state(console)
    e = error(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert (e.code, e.ran) == ("no_backup", "no")
    assert state(console) == before


def test_undo_when_the_backup_was_changed(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    backup = r["cues"][0]["backup"]
    edit_as_operator(console, backup["cue"], backup["sequence"])
    assert error(server.ma3_undo_change, r["cues"][0]["change_id"]).code == "no_backup"


def test_undo_without_a_backup(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, backup=False)
    assert "backup" not in r["cues"][0]
    assert error(server.ma3_undo_change, r["cues"][0]["change_id"]).code == "no_backup"


def test_undo_of_a_cue_that_held_no_values(console):
    console.sequence(1).add_cue(7, {}, "Marker", CueInFade=1)
    call(server.ma3_get_cue_values, 7)
    before = state(console)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 7)
    assert len(console.cue_values(1, 7)) == 3
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == before


def test_undo_after_a_restart_of_the_plugin(console):
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    console.kill()
    console.wait(lambda: not console.calls)
    console.lua.execute("MCP_SERVER_STATE = nil")
    console.load_plugin()
    console.call()
    call(server.ma3_status)
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == before


def test_undo_of_something_unknown(console):
    assert error(server.ma3_undo_change, "nonsense").code == "not_found"


def test_undo_of_an_undo(console):
    """An undo is a change like any other. After it is undone, the first change can be undone again."""
    empty = state(console)
    first = call(server.ma3_apply_preset_to_cue, "4.1", "1", 10)["cues"][0]["change_id"]
    full = state(console)
    second = call(server.ma3_undo_change, first)["change_id"]
    assert state(console) == empty
    third = call(server.ma3_undo_change, second)["change_id"]
    assert state(console) == full
    assert error(server.ma3_undo_change, second).code == "already_undone"
    call(server.ma3_undo_change, first)
    assert state(console) == empty
    # Before the third change the cue did not exist either, so there is nothing left to do.
    assert call(server.ma3_undo_change, third)["does"] == []
    assert state(console) == empty


# ---- newer work of others -------------------------------------------------------------------------

PROPERTIES = {
    "time": lambda: call(server.ma3_set_cue_timing, 2, fade_in=9),
    "name": lambda: call(server.ma3_set_cue_timing, 2, name="Renamed"),
    "trigger": lambda: call(server.ma3_set_cue_trigger, 2, "Time", 3),
}


@pytest.mark.parametrize("change", PROPERTIES)
def test_undo_of_a_property_leaves_the_values_alone(console, change):
    """The operator stored into the cue since. That is not what this change was about."""
    call(server.ma3_get_cue_values, 2)
    before = state(console)[2000]
    r = PROPERTIES[change]()
    edit_as_operator(console)
    values = console.cue_values(1, 2)
    assert (9, "Dimmer") in values
    console.commands.clear()
    u = call(server.ma3_undo_change, r["change_id"])
    assert console.cue_values(1, 2) == values and "warnings" not in u
    now = state(console)[2000]
    assert (now[:5], now[5][0][:4]) == (before[:5], before[5][0][:4])
    assert console.sent("Store|Copy|Delete") == []


def test_undo_only_puts_back_what_was_changed(console):
    """The operator gave the cue another name and another delay in the meantime."""
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_set_cue_timing, 2, fade_in=9)
    for name, value in (("Name", "Drop"), ("CueInDelay", "4")):
        assert console.operator.cmd(f'Set Sequence 1 Cue 2 Part 0 Property "{name}" "{value}"') == "OK"
    u = call(server.ma3_undo_change, r["change_id"])
    assert u["does"] == ["set fade_in of cue 2 back"]
    part = console.sequence(1).cue(2).part(0)
    assert (part.name, part.times["cueinfade"], part.times["cueindelay"]) == ("Drop", 2, 4)


def test_undo_stops_when_the_same_time_was_changed_again(console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_set_cue_timing, 2, fade_in=9, fade_out=8)
    assert console.operator.cmd('Set Sequence 1 Cue 2 Part 0 Property "CueInFade" "4"') == "OK"
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("changed", "no")
    assert "Somebody changed it since (fade_in)." in str(e)
    times = console.sequence(1).cue(2).part(0).times
    assert (times["cueinfade"], times["cueoutfade"]) == (4, 8)
    u = call(server.ma3_undo_change, r["change_id"], override=True)
    assert (times["cueinfade"], times["cueoutfade"]) == (2, 5)
    # The time of the operator is not lost.
    call(server.ma3_undo_change, u["change_id"])
    assert (times["cueinfade"], times["cueoutfade"]) == (4, 8)


@pytest.mark.parametrize("change", ["merge", "overwrite", "new part", "cue only"])
def test_newer_work_can_be_brought_back(console, change):
    """override=True takes the work of the operator away. The undo can be undone."""
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_get_cue_values, 3)
    before = state(console)
    r = CHANGES[change]()["cues"][0]
    edit_as_operator(console)
    with_their_work = state(console)
    e = error(server.ma3_undo_change, r["change_id"])
    assert (e.code, e.ran) == ("changed", "no") and "Somebody changed it since (values)." in str(e)
    assert state(console) == with_their_work
    u = call(server.ma3_undo_change, r["change_id"], override=True)
    assert state(console) == before
    call(server.ma3_undo_change, u["change_id"])
    assert state(console) == with_their_work


def test_undo_of_a_new_cue_that_the_operator_went_on_with(console):
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1", 10)["cues"][0]
    edit_as_operator(console, 10, what="Fixture 1 Thru 10 At 55")
    with_their_work = state(console)
    assert error(server.ma3_undo_change, r["change_id"]).code == "changed"
    assert state(console) == with_their_work
    u = call(server.ma3_undo_change, r["change_id"], override=True)
    assert console.sequence(1).cue(10) is None
    call(server.ma3_undo_change, u["change_id"])
    assert state(console) == with_their_work


def test_undo_of_a_delete_when_somebody_made_a_new_cue_there(console):
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_delete_cue, 2)
    edit_as_operator(console)
    new = state(console)
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "changed" and "somebody created it again" in str(e)
    assert state(console) == new
    u = call(server.ma3_undo_change, r["change_id"], override=True)
    assert state(console) == before
    call(server.ma3_undo_change, u["change_id"])
    assert state(console) == new


def test_undo_when_somebody_deleted_the_cue(console):
    for cue in (2, 3):
        call(server.ma3_get_cue_values, cue)
    values = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)["cues"][0]["change_id"]
    time = call(server.ma3_set_cue_timing, 3, fade_in=9)["change_id"]
    for cue in (2, 3):
        console.operator.cmd(f"Delete Sequence 1 Cue {cue} /NoConfirmation")
    assert "Somebody deleted it since." in str(error(server.ma3_undo_change, values))
    call(server.ma3_undo_change, values, override=True)
    assert console.cue_values(1, 2)[(1, "ColorRGB_R")] == 100
    # There is nothing left that a time could be put back to.
    assert error(server.ma3_undo_change, time).code == "changed"
    e = error(server.ma3_undo_change, time, override=True)
    assert (e.code, e.ran) == ("not_found", "no")


@pytest.mark.parametrize("change", ["merge", "timing", "delete"])
def test_a_preset_that_was_updated_is_no_newer_work(console, change):
    """The cue follows the preset, before and after the undo."""
    call(server.ma3_get_cue_values, 2)
    r = CHANGES[change]()
    console.update_preset("4.1", {"ColorRGB_R": 90, "ColorRGB_G": 5, "ColorRGB_B": 0})
    u = call(server.ma3_undo_change, r.get("change_id") or r["cues"][0]["change_id"])
    assert "warnings" not in u
    values = console.cue_values(1, 2)
    assert len(values) == 30 and values[(1, "ColorRGB_R")] == 90 and console.cue_links(1, 2) == {"4.1"}


def test_undo_in_another_show(console):
    """The cue has the same number there, but it is another one."""
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)["cues"][0]
    console.socket._props["showfile"] = "other_show"
    edit_as_operator(console, 7, what="Fixture 5 At 80")
    assert error(server.ma3_undo_change, r["change_id"]).code == "plugin_restarted"
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "changed" and "It was made in the show tour_2026, and this is other_show." in str(e)
    entry = call(server.ma3_get_change_log)["changes"][0]
    assert entry["showfile"] == "tour_2026"


# ---- somebody works while the undo runs ---------------------------------------------------------------


def test_the_operator_stores_while_an_undo_is_prepared(console):
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3)["cues"][0]
    console.after("^Copy Sequence 1 Cue 3", lambda: edit_as_operator(console, 3))
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "changed" and "Somebody changed cue 3 in sequence 1 just now" in str(e)
    values = console.cue_values(1, 3)
    assert (values[(9, "Dimmer")], values[(1, "Dimmer")]) == (33, 10)


@pytest.mark.parametrize("nth", [1, 2, 3, 4])
@pytest.mark.parametrize("change", ["merge", "overwrite", "delete"])
def test_the_operator_starts_the_cue_while_an_undo_is_prepared(console, change, nth):
    """At any moment: right after cue 2, or the backup of it with the same number, was read."""
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = CHANGES[change]()
    r = r.get("change_id") or r["cues"][0]["change_id"]
    console.operator.cmd("Goto Sequence 1 Cue 1")
    after, pressed = state(console), []

    def go():
        console.operator.cmd("Go+ Sequence 1")
        console.stage_changes.clear()
        pressed.append(True)

    when_reading(console, go, cue=2, nth=nth)
    try:
        call(server.ma3_undo_change, r)
    except MA3Error as e:
        assert pressed and e.code == "would_change_stage", str(e)
        if e.ran == "no":
            assert state(console) == after
        else:  # the values were back already, but changing the time could disturb the fade
            assert "The undo is not complete" in str(e) and change != "delete"
        assert console.stage_changes == []
        call(server.ma3_undo_change, r, override=True, allow_live=True)
    else:
        assert console.stage_changes == [] or not pressed
    assert state(console) == before


def test_the_operator_starts_a_cue_while_an_undo_empties_it(console):
    console.sequence(1).add_cue(7, {}, "Marker", CueInFade=1)
    call(server.ma3_get_cue_values, 7)
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)["cues"][0]

    def go():
        console.operator.cmd("Goto Sequence 1 Cue 7")
        console.stage_changes.clear()

    console.after("^Preview On", go)
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "would_change_stage"
    assert console.stage_changes == [] and console.cue_values(1, 7) == {(1, "Dimmer"): 10}
    assert console.agent.env.name == "Normal"


# ---- the undo itself --------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", CHANGES)
def test_dry_run_of_an_undo(console, change):
    console.sequence(1).add_cue(6, {(1, "Dimmer"): 10}, "Two parts").add_part(1).values = {console.ui(2, "Dimmer"): Value(25, None, False)}
    for cue in (2, 3, 6):
        call(server.ma3_get_cue_values, cue)
    r = CHANGES[change]()
    r = r.get("change_id") or r["cues"][0]["change_id"]
    after = state(console)
    console.commands.clear()
    plan = call(server.ma3_undo_change, r, dry_run=True)
    assert plan["dry_run"] is True and plan["does"] and "would_stop" not in plan and "change_id" not in plan
    assert console.sent() == [] and state(console) == after
    assert call(server.ma3_get_change_log)["changes"][0]["id"] == r
    assert call(server.ma3_undo_change, r)["does"] == plan["does"]


def test_dry_run_of_an_undo_that_would_stop(console):
    call(server.ma3_get_cue_values, 2)
    r = CHANGES["merge"]()["cues"][0]["change_id"]
    edit_as_operator(console)
    console.operator.cmd("Goto Sequence 1 Cue 2")
    plan = call(server.ma3_undo_change, r, dry_run=True)
    assert "would lose newer work" in plan["would_stop"]
    plan = call(server.ma3_undo_change, r, dry_run=True, override=True)
    assert "would_stop" not in plan and "running in cue 2" in plan["live_effect"]


def test_undo_of_a_cue_that_only_holds_a_command(console):
    """It has no values, but deleting it is not harmless."""
    cue = console.sequence(1).add_cue(3.5, {}, "Clock", CueInFade=4)
    cue.part(0).command = "Go+ Macro 12"
    call(server.ma3_get_cue_values, 3.5)
    before = state(console)
    r = call(server.ma3_delete_cue, 3.5)
    assert r["backup"]["sequence"] == 9900
    call(server.ma3_undo_change, r["change_id"])
    assert state(console) == before


def test_undo_of_one_of_two_parts(console):
    """Both were changed in one call. Each change has a backup of its own."""
    console.sequence(1).cue(2).add_part(1).values = {console.ui(2, "Dimmer"): Value(44, None, False)}
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_program_cues, [
        {"cue": 2, "looks": [{"fixtures": "1", "values": {"Dimmer": 20}}]},
        {"cue": 2, "part": 1, "looks": [{"fixtures": "2", "values": {"Dimmer": 30}}]},
    ])
    first, second = [c["change_id"] for c in r["cues"]]
    call(server.ma3_undo_change, second)
    assert console.cue_values(1, 2, 1) == {(2, "Dimmer"): 44} and console.cue_values(1, 2)[(1, "Dimmer")] == 20
    call(server.ma3_undo_change, first)
    assert state(console) == before


def test_undo_of_a_new_cue_with_several_parts(console):
    """One call, one change: undoing any part of a new cue means to delete it."""
    before = state(console)
    looks = [{"fixtures": "1 Thru 5", "values": {"Dimmer": 80}}], [{"fixtures": "3", "values": {"Dimmer": 80}}], [{"fixtures": "4", "presets": ["4.1"]}]
    r = call(server.ma3_program_cues, [
        {"cue": 8, "looks": looks[0]}, {"cue": 8, "part": 1, "looks": looks[1], "fade_in": 10},
        {"cue": 8, "part": 2, "looks": looks[2], "name": "Color"}, {"cue": 9, "looks": looks[0]},
    ])
    first, second, third, other = [c["change_id"] for c in r["cues"]]
    assert first == second == third != other
    entry = call(server.ma3_get_change_log)["changes"][1]
    assert entry["id"] == first
    assert entry["summary"] == "Stored Dimmer 80 on 1 Thru 5 in sequence 1 cue 8, and Dimmer 80 on 3 in cue 8 part 1, and preset 4.1 on 4 in cue 8 part 2"
    after = state(console)
    u = call(server.ma3_undo_change, first)
    assert u["does"] == ["delete cue 8"] and state(console).keys() - before.keys() == {9000}
    call(server.ma3_undo_change, u["change_id"])
    assert state(console) == after


@pytest.mark.parametrize("exists", [False, True])
def test_parts_of_a_new_cue_with_another_cue_in_between(console, exists):
    """Cue 7 also writes into cue 8 (cue_only). As one change with part 1, neither of them could be undone."""
    def item(cue, level, **more):
        return {"cue": cue, "looks": [{"fixtures": "11" if cue == 8 else "1", "values": {"Dimmer": level}}], **more}

    console.add_fixture(11)
    if exists:
        console.sequence(1).add_cue(7, {(2, "Dimmer"): 10}, "Seven")
        call(server.ma3_get_cue_values, 7)
    states = [state(console)]
    r = call(server.ma3_program_cues, [item(8, 80), item(7, 70, cue_only=True), item(8, 20, part=1), item(8, 30, part=2)])
    changes = [c["change_id"] for c in r["cues"]]
    assert len(set(changes)) == 4 and [c.get("backup") is not None for c in r["cues"]] == [False, exists, True, True]
    for change in reversed(changes):
        call(server.ma3_undo_change, change)
    assert state(console) == states[0]


def test_a_part_that_would_change_the_stage_leaves_the_first_one_as_a_change(console):
    """Part 1 would also write into cue 3 (cue_only), which is running. It is not stored, so the change is only about cue 2.5."""
    console.operator.cmd("Goto Sequence 1 Cue 3")
    console.wait(lambda: console.sequence(1).seen_running)
    before = state(console)
    e = error(server.ma3_program_cues, [
        {"cue": 2.5, "looks": [{"fixtures": "1", "values": {"Dimmer": 20}}]},
        {"cue": 2.5, "part": 1, "looks": [{"fixtures": "2", "values": {"Pan": 20}}], "cue_only": True},
    ])
    assert e.code == "would_change_stage" and "The 1 before it were stored" in str(e), e
    assert call(server.ma3_get_change_log)["changes"][0]["summary"] == "Stored Dimmer 20 on 1 in sequence 1 cue 2.5"
    call(server.ma3_undo_change, e.result["cues"][0]["change_id"])
    assert state(console) == before


def test_undo_when_the_second_part_of_a_new_cue_was_not_stored(console):
    before = state(console)
    console.after("^Store Sequence 1 Cue 8 ", lambda: console.answer("^Store Sequence 1 Cue 8 Part 1", "Not possible at the moment"))
    e = error(server.ma3_program_cues, [
        {"cue": 8, "looks": [{"fixtures": "1", "values": {"Dimmer": 80}}]}, {"cue": 8, "part": 1, "looks": [{"fixtures": "2", "values": {"Dimmer": 80}}]}])
    assert e.code == "ma3_refused" and "The 1 before it were stored" in str(e)
    entry = call(server.ma3_get_change_log)["changes"][0]
    assert (entry["id"], entry["state"]) == (e.result["cues"][0]["change_id"], "done")
    assert entry["summary"] == "Stored Dimmer 80 on 1 in sequence 1 cue 8"
    call(server.ma3_undo_change, entry["id"])
    assert state(console) == before


def test_undo_tells_which_cues_look_different(console):
    call(server.ma3_get_cue_values, 2)
    r = CHANGES["merge"]()["cues"][0]
    assert r["tracks_into"] == {"from_cue": 3, "to_cue": 4.5, "cues": 2}
    assert call(server.ma3_undo_change, r["change_id"], dry_run=True)["tracks_into"] == r["tracks_into"]
    assert call(server.ma3_undo_change, r["change_id"])["tracks_into"] == r["tracks_into"]


def test_undo_does_not_count_as_reading(console):
    """The agent never saw what is in cue 3, although the undo changes it."""
    edit_as_operator(console, 3)
    call(server.ma3_get_cue_values, 2)
    assert error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3).code == "not_read"
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    call(server.ma3_undo_change, r["change_id"])
    assert error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3).code == "not_read"
    call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 2)  # this one it knows


def test_undo_by_another_client_does_not_count_as_reading(console):
    call(server.ma3_get_cue_values, 2)
    r = CHANGES["merge"]()["cues"][0]["change_id"]
    other = ma3_comm.Connection("other")
    done = other.request("change.undo", {"id": r}, changes=True).result
    assert done["prints"] == [{"k": 2000}]


def test_undo_of_the_first_of_two_changes(console):
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    first = CHANGES["merge"]()["cues"][0]["change_id"]
    second = call(server.ma3_set_cue_values, "3", {"Dimmer": 30}, 2)["cues"][0]["change_id"]
    after = state(console)
    assert error(server.ma3_undo_change, first).code == "changed"
    assert state(console) == after
    call(server.ma3_undo_change, second)
    call(server.ma3_undo_change, first)
    assert state(console) == before


def test_an_undo_without_a_copy_of_the_present_state(console):
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = CHANGES["merge"]()["cues"][0]["change_id"]
    copies = len(console.sequence(9900).cues)
    u = call(server.ma3_undo_change, r, backup=False)
    assert state(console) == before and len(console.sequence(9900).cues) == copies
    assert error(server.ma3_undo_change, u["change_id"]).code == "no_backup"


def test_an_undo_that_stops_in_the_middle(console):
    """The values are back when the operator stops the agent. The name and the time are not."""
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = CHANGES["merge"]()["cues"][0]["change_id"]
    console.after(r"^Copy Sequence 9900 Cue \d+ At Sequence 1 Cue 2", lambda: console.operator.cmd('SetGlobalVariable "MCP_MODE" "read"'))
    e = error(server.ma3_undo_change, r)
    assert (e.code, e.ran) == ("locked", "yes") and e.change_id
    assert f"The undo is not complete. Look at the cue. To go on, repeat it with override=True; to go back, undo change {e.change_id}." in str(e)
    assert console.cue_values(1, 2) != {} and console.sequence(1).cue(2).name == "Changed"
    console.operator.cmd('SetGlobalVariable "MCP_MODE" "program"')
    call(server.ma3_undo_change, r, override=True)
    assert state(console) == before


def test_undo_of_an_edit_that_was_interrupted(console, impatient):
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    console.after("^Store Sequence 1 Cue 2", console.kill)
    error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 2)
    console.call()
    console.wait(lambda: console.calls)
    assert call(server.ma3_status)["needs_recovery"]
    call(server.ma3_recover)
    entry = call(server.ma3_get_change_log)["changes"][0]
    assert entry["state"] == "started"
    e = error(server.ma3_undo_change, entry["id"])
    assert (e.code, e.ran) == ("interrupted", "no")
    call(server.ma3_undo_change, entry["id"], override=True)
    assert state(console) == before


def test_an_undo_when_no_copy_can_be_made(console):
    """Nobody else's work is at stake, so taking our own change back must not fail because of that."""
    text = "Cue 10 was not copied before the undo, so the undo itself cannot be undone. "
    r = CHANGES["new cue"]()["cues"][0]["change_id"]
    console.quirks.shared_preview = True
    for command in ("Preview On", "Fixture 9 At 33", "Preview Off"):  # so the backup sequence cannot be created
        console.operator.cmd(command)
    u = call(server.ma3_undo_change, r)
    assert console.sequence(1).cue(10) is None and console.sequence(9900) is None
    assert u["warnings"] == [text + "There are values of somebody else in Preview."]
    for command in ("Preview On", "ClearAll", "Preview Off"):
        console.operator.cmd(command)

    r = CHANGES["new cue"]()["cues"][0]["change_id"]
    console.quirks.copy_drops = True
    u = call(server.ma3_undo_change, r)
    assert console.sequence(1).cue(10) is None
    assert u["warnings"] == [text + "The backup of cue 10 is not the same as the original."]

    console.quirks.copy_drops = False
    r = CHANGES["new cue"]()["cues"][0]["change_id"]
    edit_as_operator(console, 10)
    console.quirks.copy_drops = True
    e = error(server.ma3_undo_change, r, override=True)
    assert (e.code, e.ran) == ("backup_failed", "no")
    assert console.cue_values(1, 10)[(9, "Dimmer")] == 33
