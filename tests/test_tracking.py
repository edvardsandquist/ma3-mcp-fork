"""What an edit does to other cues and to the stage: tracking, Cue Only and running sequences."""

import itertools
import re

import pytest
from conftest import by_agent, call, edit_as_operator, error, look_of, play, spots, state, when_reading
from fake_ma3 import Value

from ma3_mcp import server
from ma3_mcp.errors import MA3Error

pytestmark = pytest.mark.usefixtures("careful")

RED = {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0}


# ---- running sequences ------------------------------------------------------------------------


@pytest.fixture
def running(console):
    """Sequence 1 runs in cue 3."""
    play(console, "Goto Sequence 1 Cue 3")
    console.commands.clear()
    for cue in (1, 2, 3, 4.5):
        call(server.ma3_get_cue_values, cue)
    return console


def test_the_running_cue_is_not_changed(running):
    before = running.cue_values(1, 3)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert "running in cue 3" in str(e)
    assert running.cue_values(1, 3) == before and running.stage_changes == []
    call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3, allow_live=True)
    assert running.cue_values(1, 3)[(1, "Dimmer")] == 10 and len(running.stage_changes) == 1


def test_values_that_track_into_the_running_cue(running):
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert e.code == "would_change_stage"
    # Red and blue. Green is 0 in both presets.
    assert "running in cue 3, where this would change 10 values by tracking" in str(e)
    assert e.ran == "no" and running.stage_changes == []


def test_the_same_values_again_are_harmless(running):
    call(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 2)
    call(server.ma3_set_cue_values, "1", {"Dimmer": 80}, 2)  # that is what tracks in from cue 1
    assert running.stage_changes == []


def test_values_that_do_not_reach_the_running_cue(running):
    """Cue 3 sets the dimmers itself."""
    call(server.ma3_set_cue_values, "1 Thru 5", {"Dimmer": 20}, 1)
    assert running.cue_values(1, 1)[(1, "Dimmer")] == 20
    assert running.stage_changes == []


def test_overwriting_takes_values_away_from_the_running_cue(running):
    """Only a dimmer is stored, but the colors that track into cue 3 would be gone."""
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 2, mode="overwrite")
    assert e.code == "would_change_stage"
    assert running.stage_changes == []


def test_later_cues_can_be_changed(running):
    call(server.ma3_set_cue_values, "1", {"Pan": 20}, 4.5)
    r = call(server.ma3_set_cue_values, "1", {"Pan": 30}, 4)
    assert "cue 4 is the next one to play" in " ".join(r["warnings"])
    assert running.stage_changes == []


def test_cue_only_does_not_reach_the_running_cue(running):
    call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 1, cue_only=True)
    assert running.stage_changes == []


LOOK = [{"fixtures": "1", "presets": ["4.1"]}]


def test_a_trigger_that_would_start_the_next_cue(running):
    assert error(server.ma3_set_cue_trigger, 4.5, "Follow").code == "would_change_stage"
    assert running.sequence(1).cue(4.5).trigger == "Go"
    call(server.ma3_set_cue_trigger, 4.5, "Follow", allow_live=True)
    assert running.sequence(1).cue(4.5).trigger == "Follow"


def test_a_new_cue_that_would_start_by_itself(running):
    e = error(server.ma3_program_cues, [{"cue": 4, "looks": LOOK, "trigger_type": "Time", "trigger_time": 1}])
    assert (e.code, e.ran) == ("would_change_stage", "no") and "cue 4 would be next, and it starts by itself (trigger Time 1)" in str(e)
    assert running.sequence(1).cue(4) is None
    # With a cue in between that waits for a Go, nothing starts.
    cues = [{"cue": 3.5, "looks": LOOK}, {"cue": 4, "looks": LOOK, "trigger_type": "Time", "trigger_time": 1},
            {"cue": 5, "looks": LOOK, "trigger_type": "Follow"}]
    assert "live_effect" not in str(call(server.ma3_program_cues, cues, dry_run=True))
    call(server.ma3_program_cues, cues)
    assert running.stage_changes == []


def test_a_dry_run_counts_what_the_cues_before_do(running):
    """Cue 2 sets the same values as cue 1, so it takes the change of cue 1 away before it reaches cue 3."""
    dimmers = [{"fixtures": "1 Thru 10", "values": {"Dimmer": 10}}]
    running.sequence(1).cue(3).part(0).values.clear()
    running.note_stage("no dimmers in cue 3")
    running.stage_changes.clear()
    for cue in (1, 2, 3):
        call(server.ma3_get_cue_values, cue)
    same = [{"cue": 2, "looks": [{"fixtures": "1 Thru 10", "values": {"Dimmer": 80}}]}, {"cue": 1, "looks": dimmers}]
    plan = call(server.ma3_program_cues, same, dry_run=True)["cues"]
    assert "live_effect" not in plan[0] and "live_effect" not in plan[1] and "tracks_into" not in plan[1]
    plan = call(server.ma3_program_cues, same[1:], dry_run=True)["cues"]
    assert "would change 10 values" in plan[0]["live_effect"] and plan[0]["tracks_into"]["to_cue"] == 4.5
    call(server.ma3_program_cues, same)
    assert running.stage_changes == []


def test_the_sequence_moves_on_while_cues_are_programmed(running):
    """Cue 3.5 waits for a Go, but the operator presses it before cue 4 is stored."""
    running.after("^Set Sequence 1 Cue 3.5", lambda: running.operator.cmd("Go+ Sequence 1"))
    e = error(server.ma3_program_cues, [{"cue": 3.5, "name": "Wait", "looks": LOOK}, {"cue": 4, "looks": LOOK, "trigger_type": "Follow"}])
    assert e.code == "would_change_stage" and "running in cue 3.5" in str(e)
    assert running.sequence(1).cue(4) is None


def test_the_first_cue_comes_after_the_last_one(running):
    play(running, "Goto Sequence 1 Cue 4.5")
    e = error(server.ma3_set_cue_trigger, 1, "Time", 2)
    assert e.code == "would_change_stage" and "cue 1 is next and would start by itself (trigger Time 2)" in str(e)
    r = call(server.ma3_program_cues, [{"cue": 0.5, "looks": LOOK}])
    assert "cue 0.5 is the next one to play" in " ".join(r["warnings"])
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    running.sequence(1)._props["wraparound"] = "No"
    call(server.ma3_set_cue_trigger, 1, "Time", 2)


def test_values_that_track_around_the_end(running):
    """Only when somebody switched off that the first cue releases."""
    main = running.sequence(1)
    play(running, "Goto Sequence 1 Cue 4.5", "Go+ Sequence 1")
    call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert running.stage_changes == []
    main._props["releasefirstcue"] = "No"
    running.note_stage("setting")
    running.stage_changes.clear()
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 2)
    assert e.code == "would_change_stage" and "gone round" in str(e)
    assert running.stage_changes == []
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 2, allow_live=True)
    assert running.stage_changes != []


@pytest.mark.parametrize("ends", ["release", "tracking off"])
def test_values_that_do_not_track_into_the_running_cue(running, ends):
    if ends == "release":
        running.sequence(1).cue(3).release = True
    else:
        running.sequence(1).tracking = "No"
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert "tracks_into" not in r["cues"][0]
    assert running.cue_values(1, 2)[(1, "ColorRGB_B")] == 100


def test_a_release_ends_the_tracking(running):
    """Without this cue, the colors of cue 2 and the dimmers of cue 1 would go on into cue 3."""
    clean = running.sequence(1).add_cue(2.5, {(1, "Dimmer"): 40}, "Clean")
    clean.release = True
    running.note_stage("new cue")
    running.stage_changes.clear()
    call(server.ma3_get_cue_values, 2.5)
    plan = call(server.ma3_delete_cue, 2.5, dry_run=True)
    assert "running in cue 3, where this would change 30 values by tracking" in plan["live_effect"]
    assert plan["tracks_into"] == {"from_cue": 3, "to_cue": 4.5, "cues": 2}
    e = error(server.ma3_delete_cue, 2.5)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)  # this does not get past it
    assert running.stage_changes == []


def test_a_value_that_moves_to_another_part(running):
    """A cue holds an attribute only once. So the old value does not stay in part 1, and cue 3 gets the new one."""
    running.sequence(1).cue(2).add_part(1).values = {running.ui(101, "Dimmer"): Value(20, None, False)}
    running.note_stage("new part")
    running.stage_changes.clear()
    call(server.ma3_get_cue_values, 2)
    e = error(server.ma3_set_cue_values, "101", {"Dimmer": 40}, 2)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "would change 1 value by tracking" in str(e)


def test_a_running_sequence_that_does_not_tell_its_cue(running):
    running.sequence(1).current = None
    e = error(server.ma3_set_cue_values, "1", {"Zoom": 40}, 2)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "its current cue cannot be read" in str(e)


@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5, 6])
def test_the_operator_empties_a_cue_in_between(running, nth):
    """Cue 3 sets the dimmers, so those of cue 2 do not get into cue 4.5. Without cue 3 they would."""
    main = running.sequence(1)
    play(running, "Goto Sequence 1 Cue 4.5")

    def empty():
        main.cue(3).part(0).values.clear()
        running.note_stage("the operator")
        running.stage_changes.clear()

    running.stage_changes.clear()
    when_reading(running, empty, 3, nth)
    try:
        call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 2)
    except MA3Error as e:
        assert (e.code, e.ran) == ("would_change_stage", "no") and main.cue(3).part(0).values == {}
    assert running.stage_changes == []


@pytest.mark.parametrize("runs", [1, 3])
def test_a_new_cue_in_front_of_the_first_one(running, runs):
    """Cue 1 only releases what comes before it because it is the first cue. It would not be the first any more."""
    play(running, f"Goto Sequence 1 Cue {runs}")
    plan = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5, dry_run=True)["cues"][0]
    assert f"running in cue {runs}, where this would change 1 value by tracking" in plan["live_effect"]
    e = error(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert running.sequence(1).cue(0.5) is None and running.stage_changes == []
    # Cue 1 sets the dimmers of the spots itself.
    call(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 0.5)
    assert running.stage_changes == []


def test_cue_only_in_front_of_the_first_cue(running):
    """MA3 takes care of cue 1 then: it writes a release for the new channel into it."""
    play(running, "Goto Sequence 1 Cue 1")
    r = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5, cue_only=True)
    assert r["cues"][0]["next_cue"] == {"cue": 1, "changed": True} and "tracks_into" not in r["cues"][0]
    assert running.sequence(1).cue(1).part(0).values[running.ui(101, "Dimmer")].release
    assert running.stage_changes == []


@pytest.mark.parametrize("releases_first", ["Yes", "No"])
def test_a_release_of_its_own_stays_with_the_first_cue(running, releases_first):
    """The console shows whether the first cue has it itself or only gets it from the sequence."""
    running.sequence(1).cue(1).release = True
    running.sequence(1)._props["releasefirstcue"] = releases_first
    play(running, "Goto Sequence 1 Cue 1")
    call(server.ma3_get_cue_values, 1)
    call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5)
    assert running.stage_changes == []


@pytest.mark.parametrize("distance, reaches", [("3", False), ("Δ+1", False), ("4", False), ("4.5", True), ("Δ+1.5", True), ("99", True)])
def test_a_tracking_distance_in_between(running, distance, reaches):
    """Cue 3 sets the dimmers. When its values end before cue 4.5, those of cue 1 come back there."""
    running.sequence(1).cue(3).part(0).tracking_distance = distance
    play(running, "Goto Sequence 1 Cue 4.5")
    assert running.stage()[running.ui(1, "Dimmer")] == (100 if reaches else 80)
    running.stage_changes.clear()
    if reaches:
        call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 1)
    else:
        e = error(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 1)
        assert (e.code, e.ran) == ("would_change_stage", "no") and "this would change 1 value by tracking" in str(e)
    assert running.stage_changes == []


def test_a_new_last_cue_ends_a_tracking_distance(running):
    """
    The pan value of cue 4.5 ends there. It is the last cue, so the value goes on into cue 1 when the
    sequence starts again. Behind a new last cue it would not.
    """
    main = running.sequence(1)
    main._props["releasefirstcue"] = "No"
    main.cue(4.5).part(0).tracking_distance = "4.5"
    edit_as_operator(running, 3, what=("Fixture 1", 'Attribute "Pan" At Absolute Percent 30'))
    play(running, "Goto Sequence 1 Cue 4.5", "Go+ Sequence 1")
    assert running.stage()[running.ui(1, "Pan")] == 10
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 6)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert "running in cue 1, where this would change 1 value by tracking when the sequence has gone round once" in str(e)
    assert main.cue(6) is None and running.stage_changes == []


@pytest.mark.parametrize("text, ends", [("2", True), ("Δ+0.5", True), ("1", False), ("0", False), ("Δ+1", False), ("Auto", False)])
def test_the_distance_of_the_edited_cue(running, text, ends):
    """
    Whether the colors of cue 2 get into cue 3. A distance in front of the cue is no limit, and one that
    nobody can read does not count, so that the edit is careful.
    """
    part = running.sequence(1).cue(2).part(0)
    part._property = lambda name, real=part._property: (text,) * 3 if name.lower() == "trackingdistance" else real(name)
    running.note_stage("a distance")
    running.stage_changes.clear()
    call(server.ma3_get_cue_values, 2)
    if ends:
        assert "tracks_into" not in call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)["cues"][0]
    else:
        e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
        assert e.code == "would_change_stage" and "where this would change 2 values by tracking" in str(e)


@pytest.mark.parametrize("prepare", ["release", "tracking off"])
def test_cue_only_where_nothing_tracks_into_the_next_cue(running, prepare):
    """Cue 3 is running, but there is nothing in it to protect. So MA3 leaves it alone."""
    if prepare == "release":
        running.sequence(1).cue(3).release = True
    else:
        running.sequence(1).tracking = "No"
    running.note_stage(prepare)
    running.stage_changes.clear()
    before = running.cue_values(1, 3)
    r = call(server.ma3_set_cue_values, "1 Thru 5", {"Pan": 20}, 2, cue_only=True)
    assert r["cues"][0]["next_cue"] == {"cue": 3, "changed": False} and "warnings" not in r
    assert running.cue_values(1, 3) == before and running.stage_changes == []


@pytest.mark.parametrize("kind", ["Time", "Follow"])
def test_the_sequence_switches_itself_off(running, kind):
    """The OffCue has a trigger. Whatever becomes the last cue would end the sequence, or not end it any more."""
    running.sequence(1)._kids[0].trigger = kind
    e = error(server.ma3_delete_cue, 4.5)
    assert e.code == "would_change_stage" and f"the OffCue would be next, and it starts by itself (trigger {kind})" in str(e)
    play(running, "Goto Sequence 1 Cue 4.5")
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 5)
    assert e.code == "would_change_stage"
    assert f"the OffCue is next and starts by itself (trigger {kind}), which it would not do any more" in str(e)
    # It does not go back to the first cue, so that one may start by itself.
    call(server.ma3_set_cue_trigger, 1, "Time", 2)


def test_another_sequence_with_the_same_cues(console):
    """Assign Sequence 1 At Sequence 2: they share their cues. Here only the other one runs."""
    console.share(2, 1)
    for cue in (1, 2, 3, 4.5):
        call(server.ma3_get_cue_values, cue)
    play(console, "Goto Sequence 2 Cue 3")
    before = state(console)
    head = "Sequence 2, which has the same cues as sequence 1, is running in cue 3"
    for e in (error(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 0}, 3), error(server.ma3_delete_cue, 3), error(server.ma3_set_cue_timing, 3, fade_in=1)):
        assert e.code == "would_change_stage" and f"{head}, which is the cue " in str(e)
    assert f"{head}, where this would change 10 values by tracking" in str(error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2))
    assert f"{head} and cue 4.5 is next and would start by itself" in str(error(server.ma3_set_cue_trigger, 4.5, "Follow"))
    assert state(console) == before and console.stage_changes == []
    call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 1)
    play(console, "Off Sequence 2")
    call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 0}, 3)


@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5])
def test_the_operator_stores_while_shared_cues_are_compared(console, nth):
    """Whether two sequences share their cues is found out by comparing them. This must not make them look different."""
    console.share(2, 1)
    call(server.ma3_get_cue_values, 3)
    play(console, "Goto Sequence 2 Cue 3")
    before = console.cue_values(1, 3)
    when_reading(console, lambda: (edit_as_operator(console, 1, what="Fixture 101 At 0"), console.stage_changes.clear()), cue=1, nth=nth)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 0}, 3)
    assert e.code == "would_change_stage" and "Sequence 2, which has the same cues as sequence 1, is running in cue 3" in str(e)
    assert console.cue_values(1, 3) == before and by_agent(console) == []


@pytest.mark.parametrize("no, name", [(1, "Sequence 1"), (2, "Sequence 2, which has the same cues as sequence 1,")])
def test_the_sequence_starts_during_the_edit(console, no, name):
    """
    In any frame between the backup and the end of the edit. A start shows up a frame later, so at the
    worst moment nobody can see it before the store. Then the cue comes up with the new values already in
    it, and the answer tells about it.
    """
    console.share(2, 1)
    answers = []
    for n in range(1, 100):
        play(console, f"Goto Sequence {no} Cue 1", f"Off Sequence {no}")  # so the current cue changes with the start
        call(server.ma3_get_cue_values, 3)
        left = [n]

        def frame():
            left[0] -= 1
            if left[0] == 0:
                console.operator.cmd(f"Goto Sequence {no} Cue 3")
            if left[0] <= 0:
                console.on_frame.remove(frame)

        console.after("^Copy Sequence 1 Cue 3 ", lambda: console.on_frame.append(frame))
        try:
            said = " ".join(call(server.ma3_set_cue_values, "1", {"Dimmer": n}, 3).get("warnings", []))
            answers.append("told" if f"{name} went to cue 3 in the same moment" in said else "stored")
        except MA3Error as e:
            assert e.code == "would_change_stage" and f"{name} is running in cue 3" in str(e)
            answers.append("stopped")
        console.wait(lambda: left[0] <= 0)
        assert by_agent(console) == [], f"frame {n}"
        if answers[-5:] == ["stored"] * 5:
            break
    assert re.fullmatch("(stopped ){3,}(told ){2,}(stored ){5}", " ".join(answers) + " ")


def test_cue_only_behind_the_last_cue(console):
    """
    Sequence 2 has the same cues, and it goes round without a release. For MA3 there is no cue behind the
    last one that Cue Only could keep, so the new value would get into cue 1.
    """
    console.share(2, 1)._props["releasefirstcue"] = "No"
    call(server.ma3_get_cue_values, 4.5)
    play(console, "Goto Sequence 2 Cue 4.5", "Go+ Sequence 2")
    before = console.cue_values(1, 4.5)
    e = error(server.ma3_set_cue_values, "1", {"Pan": 60}, 4.5, cue_only=True)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "Sequence 2" in str(e)
    assert "running in cue 1, where this would change 1 value by tracking when the sequence has gone round once" in str(e)
    assert console.cue_values(1, 4.5) == before and console.stage_changes == []


def test_another_sequence_with_other_cues(console):
    """Same numbers and names, but the values are different."""
    copy = console.add_sequence(2)
    for cue in console.sequence(1).cues:
        c = copy.add_cue(cue.no / 1000, name=cue.name)
        c.part(0).values = dict(cue.part(0).values)
    copy.cue(4.5).part(0).values = {console.ui(1, "Pan"): Value(11, None, False)}
    play(console, "Goto Sequence 2 Cue 3")
    call(server.ma3_get_cue_values, 3)
    call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 0}, 3)
    assert console.stage_changes == []


def go(console):
    """The operator goes on to the next cue, while the plugin is busy."""
    console.operator.cmd("Go+ Sequence 1")


def test_the_live_programmer_is_not_stored_into_the_running_cue(running):
    """Merging looks harmless, because the values are on stage already. They would stay there."""
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 5)
    before = running.cue_values(1, 3)
    e = error(server.ma3_store_cue, 3)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert "Your values would stay on stage after the programmer is cleared" in str(e)
    assert running.cue_values(1, 3) == before
    call(server.ma3_store_cue, 3, allow_live=True)
    call(server.ma3_clear_programmer)
    assert running.stage()[running.ui(1, "Dimmer")] == 5


def test_times_of_the_running_cue(running):
    """It can be fading right now."""
    e = error(server.ma3_set_cue_timing, 3, fade_in=0)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "running in cue 3" in str(e)
    plan = call(server.ma3_set_cue_timing, 3, fade_in=0, dry_run=True)
    assert "running in cue 3" in plan["live_effect"]
    assert "cueinfade" not in running.sequence(1).cue(3).part(0).times
    call(server.ma3_set_cue_timing, 3, name="Only the name")
    call(server.ma3_set_cue_timing, 4.5, fade_in=1)
    call(server.ma3_set_cue_timing, 3, fade_in=0, allow_live=True)
    assert running.sequence(1).cue(3).part(0).times["cueinfade"] == 0


def test_the_next_cue_would_not_start_by_itself_any_more(running):
    """The operator relies on it: the show would stop in cue 3."""
    call(server.ma3_set_cue_trigger, 4.5, "Follow", allow_live=True)
    e = error(server.ma3_set_cue_trigger, 4.5, "Go")
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert "cue 4.5 is next and starts by itself (trigger Follow), which it would not do any more" in str(e)
    e = error(server.ma3_set_cue_values, "101", {"Dimmer": 5}, 4)
    assert e.code == "would_change_stage" and "which it would not do any more" in str(e)
    assert running.sequence(1).cue(4) is None and running.sequence(1).cue(4.5).trigger == "Follow"
    # A cue in between that goes on by itself too changes the timing of the show, so it stops as well.
    e = error(server.ma3_program_cues, [{"cue": 4, "looks": LOOK, "trigger_type": "Follow"}])
    assert e.code == "would_change_stage" and "cue 4 would be next, and it starts by itself" in str(e)


@pytest.mark.parametrize("tool, args, kwargs", [
    (server.ma3_delete_cue, (2,), {}), (server.ma3_apply_preset_to_cue, ("4.2", "1", 2), {}),
    (server.ma3_set_cue_values, ("1", {"Dimmer": 1}, 2), {"mode": "overwrite"}), (server.ma3_store_cue, (2,), {"overwrite": True}),
])
def test_the_operator_presses_go_while_the_backup_is_made(console, tool, args, kwargs):
    """Cue 2 was harmless to change when the edit began. Now it is the one on stage."""
    play(console, "Goto Sequence 1 Cue 1")
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 5)
    console.stage_changes.clear()
    before = state(console)
    console.after("^Copy Sequence 1 Cue 2", lambda: go(console))
    e = error(tool, *args, **kwargs)
    assert e.code == "would_change_stage" and "running in cue 2" in str(e)
    assert state(console) == before and by_agent(console) == []


@pytest.mark.parametrize("nth", [1, 2, 3, 4])
def test_somebody_deletes_the_cue_that_was_in_between(running, nth):
    """Cue 3 sets the dimmers itself, so cue 1 could be changed. Without cue 3 its dimmers are on stage in cue 4.5."""
    play(running, "Goto Sequence 1 Cue 4.5")
    before = running.cue_values(1, 1)
    when_reading(running, lambda: running.operator.cmd("Delete Sequence 1 Cue 3 /NoConfirmation"), cue=3, nth=nth)
    running.stage_changes.clear()
    try:
        call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 20}, 1)
    except MA3Error as e:
        assert (e.code, e.ran) == ("would_change_stage", "no") and running.cue_values(1, 1) == before
    assert by_agent(running) == []


@pytest.mark.parametrize("tool, args", [(server.ma3_set_cue_timing, (2, 0, 9)), (server.ma3_set_cue_trigger, (3, "Follow"))])
def test_the_operator_presses_go_while_a_time_is_checked(console, tool, args):
    play(console, "Goto Sequence 1 Cue 1")
    for cue in (2, 3):
        call(server.ma3_get_cue_values, cue)
    before = state(console)
    when_reading(console, lambda: go(console), cue=args[0])
    e = error(tool, *args)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert state(console) == before


def test_a_sequence_that_never_stays_in_a_cue(console):
    """Every look at it is outdated a moment later. The edit gives up instead of guessing."""
    call(server.ma3_get_cue_values, 2)
    play(console, "Goto Sequence 1 Cue 3")
    main, before = console.sequence(1), state(console)
    cues = itertools.cycle([main.cue(3), main.cue(4.5), main.cue(1)])

    def jump():
        if console.sent("^Copy"):
            main.start(next(cues))

    console.on_frame.append(jump)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 1}, 2)
    assert (e.code, e.ran) == ("changed", "no") and "went on every time I looked" in str(e)
    assert state(console) == before


# ---- cue only ---------------------------------------------------------------------------------


def test_cue_only_keeps_the_following_cues(stage):
    call(server.ma3_get_cue_values, 2)
    before = [stage.sequence(1).tracked(k) for k in (3000, 4500)]
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, cue_only=True)
    assert [stage.sequence(1).tracked(k) for k in (3000, 4500)] == before
    assert stage.cue_values(1, 2)[(1, "ColorRGB_B")] == 100
    cue = r["cues"][0]
    assert cue["next_cue"] == {"cue": 3, "changed": True}
    assert "tracks_into" not in cue
    call(server.ma3_undo_change, cue["change_id"])
    assert (3, "ColorRGB_R") not in stage.cue_values(1, 3)
    assert stage.cue_values(1, 2) == spots(range(1, 11), RED)


def test_cue_only_makes_the_next_cue_unknown(console):
    """The agent had read it, but now it holds something that only MA3 knows."""
    for cue in (2, 3):
        call(server.ma3_get_cue_values, cue)
    call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)
    assert error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 3).code == "not_read"


def test_overwriting_shows_which_cues_change(console):
    """Only a pan value is stored, and cue 4.5 has a pan value of its own. But the dimmers are gone."""
    call(server.ma3_get_cue_values, 3)
    before = look_of(console, 4.5)
    plan = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", dry_run=True)["cues"][0]
    assert (plan["removes"], plan["tracks_into"]["from_cue"]) == (10, 4.5)
    done = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite")["cues"][0]
    assert done["tracks_into"] == plan["tracks_into"]
    now = look_of(console, 4.5)
    assert (before[(1, "Dimmer")], now[(1, "Dimmer")]) == (100, 80)


def test_overwriting_with_cue_only(console):
    """MA3 does not notice what an overwrite takes out of a cue, so Cue Only does not keep that."""
    call(server.ma3_get_cue_values, 3)
    whole = state(console)
    plan = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", cue_only=True, dry_run=True)
    r = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", cue_only=True)
    assert look_of(console, 4.5)[(1, "Dimmer")] == 80
    for answer in (plan, r):
        assert answer["cues"][0]["tracks_into"]["from_cue"] == 4.5
        assert "cue_only does not keep the values that a store takes out of a cue. 10 of them are missing" in " ".join(answer["warnings"])
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == whole


def test_cue_only_with_an_attribute_that_is_new(console):
    """No earlier cue has a zoom value, so there is none that cue 3 could keep. MA3 writes a release into it."""
    call(server.ma3_get_cue_values, 2)
    whole = state(console)
    for dry_run in (True, False):
        r = call(server.ma3_set_cue_values, "1", {"Zoom": 20}, 2, cue_only=True, dry_run=dry_run)
        assert "tracks_into" not in r["cues"][0] and "warnings" not in r
    assert look_of(console, 2)[(1, "Zoom")] == 20 and (1, "Zoom") not in look_of(console, 3)
    assert console.cue_values(1, 3)[(1, "Zoom")] == "release"
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == whole


@pytest.mark.parametrize("live", [False, True], ids=["Preview", "live"])
def test_cue_only_does_not_always_protect_the_running_cue(console, live):
    """The dimmers of cue 3 are on stage. An overwrite takes them out, and Cue Only does not help."""
    call(server.ma3_get_cue_values, 3)
    play(console, "Goto Sequence 1 Cue 4.5")
    before = state(console)
    if live:
        call(server.ma3_select, "1")
        call(server.ma3_set_attribute, "Pan", 20)
        console.stage_changes.clear()
        e = error(server.ma3_store_cue, 3, overwrite=True, cue_only=True)
    else:
        plan = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", cue_only=True, dry_run=True)
        assert "running in cue 4.5" in plan["cues"][0]["live_effect"]
        e = error(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", cue_only=True)
    assert e.code == "would_change_stage"
    assert state(console) == before and console.stage_changes == []


def test_cue_only_for_cues_that_follow_each_other(console):
    """Storing cue 1 writes into cue 2, which is the next one in the list. That is no work of somebody else."""
    for cue in (1, 2, 3):
        call(server.ma3_get_cue_values, cue)
    whole, looks = state(console), {cue: look_of(console, cue) for cue in (3, 4.5)}
    r = call(server.ma3_program_cues, [
        {"cue": 1, "cue_only": True, "looks": [{"fixtures": "1", "values": {"Dimmer": 20}}]},
        {"cue": 2, "cue_only": True, "looks": [{"fixtures": "2", "values": {"Dimmer": 30}}]},
    ])
    assert look_of(console, 1)[(1, "Dimmer")] == 20
    assert (look_of(console, 2)[(1, "Dimmer")], look_of(console, 2)[(2, "Dimmer")]) == (80, 30)
    assert {cue: look_of(console, cue) for cue in (3, 4.5)} == looks
    for cue in reversed(r["cues"]):
        call(server.ma3_undo_change, cue["change_id"])
    assert state(console) == whole


def test_cue_only_protects_no_more_than_the_next_cue(console):
    """The colors of cue 2 end in cue 3. What the console writes into cue 3 to keep them goes on into cue 4.5."""
    console.sequence(1).cue(2).part(0).tracking_distance = "3"
    looks = {cue: look_of(console, cue) for cue in (3, 4.5)}
    whole = state(console)
    plan = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2.5, cue_only=True, dry_run=True)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2.5, cue_only=True)
    assert look_of(console, 3) == looks[3]
    assert (looks[4.5].get((1, "ColorRGB_R")), look_of(console, 4.5)[(1, "ColorRGB_R")]) == (None, 100)
    for answer in (plan, r):
        assert answer["cues"][0]["tracks_into"]["from_cue"] == 4.5
        assert "cue_only only keeps the next cue as it was. Others" in " ".join(answer["warnings"])
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == whole


def test_somebody_adds_a_cue_behind_it(console):
    """Then that is the cue that Cue Only takes care of."""
    call(server.ma3_get_cue_values, 2)
    console.after("^At Preset", lambda: edit_as_operator(console, 2.5))
    cue = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    assert cue["next_cue"] == {"cue": 2.5, "changed": True} and "tracks_into" not in cue
    assert console.cue_values(1, 2.5) == {(9, "Dimmer"): 33, **spots([1], RED)}


def test_somebody_adds_a_cue_behind_it_at_the_last_moment(console):
    """Nobody has looked at that cue, and Cue Only would write into it."""
    call(server.ma3_get_cue_values, 2)
    when_reading(console, lambda: edit_as_operator(console, 2.5), cue=3)
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)
    assert (e.code, e.retry_safe) == ("changed", True) and "right behind cue 2" in str(e)
    assert console.cue_values(1, 2.5) == {(9, "Dimmer"): 33}
    assert console.cue_values(1, 2) == spots(range(1, 11), RED)


# ---- tracking breaks --------------------------------------------------------------------------


@pytest.fixture
def broken(console):
    """Cue 4.5 has a tracking break: edits in front of it do not change it. Everything was read."""
    console.sequence(1).cue(4.5).breaks = console.everything
    console.sequence(1).add_cue(6, {(101, "Dimmer"): 10}, "End")
    for cue in (1, 2, 3, 4.5, 6):
        call(server.ma3_get_cue_values, cue)
    return console


@pytest.mark.parametrize("what, kept", [
    ({}, 15), ({"attributes": ["ColorRGB_R"]}, 5), ({"attributes": ["Dimmer"]}, 0), ({"fids": [1, 2, 7]}, 6),
], ids=["all", "only red", "only dimmers", "only three fixtures"])
def test_a_tracking_break_keeps_later_cues(broken, what, kept):
    """
    MA3 writes the old colors into cue 4.5, as far as the filter or the world of the break goes. Also green, which
    is 0 in both presets: a value with a link to another preset is another one. An undo takes them out.
    """
    if what:
        broken.sequence(1).cue(4.5).breaks = broken.add_mask("World" if "fids" in what else "Filter", 50, "Some", **what)
        call(server.ma3_get_cue_values, 4.5)
    looks, whole = {cue: look_of(broken, cue) for cue in (4.5, 6)}, state(broken)
    plan = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, dry_run=True)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    cue, foreseen, said = r["cues"][0], " ".join(plan["warnings"]), " ".join(r["warnings"])
    if kept == 15:
        assert cue["tracks_into"] == {"from_cue": 3, "to_cue": 3, "cues": 1}
        assert {cue: look_of(broken, cue) for cue in (4.5, 6)} == looks
        assert foreseen.endswith("That way nothing changes from there on.")
    else:
        assert cue["tracks_into"] == {"from_cue": 3, "to_cue": 6, "cues": 3}
        assert "The tracking break in cue 4.5 does not keep out everything, see tracks_into" in foreseen
        assert "The tracking break in cue 4.5 does not keep out everything, see tracks_into" in said
    assert plan["cues"][0]["tracks_into"] == cue["tracks_into"]
    if kept:
        assert "There is a tracking break in cue 4.5, so MA3 would write the old values into it." in foreseen
        assert cue["kept_by_break"] == [{"cue": 4.5, "values": kept}]
        assert f"Cue 4.5 has a tracking break, so MA3 wrote {kept} values into it that keep it as it was. ma3_undo_change" in said
        assert error(server.ma3_set_cue_timing, 4.5, fade_in=1).code == "not_read"  # what was known about it is not true any more
    else:
        assert "kept_by_break" not in cue
    plan = call(server.ma3_undo_change, cue["change_id"], dry_run=True)
    u = call(server.ma3_undo_change, cue["change_id"])
    assert state(broken) == whole
    assert u["tracks_into"] == plan["tracks_into"] == cue["tracks_into"]
    assert [(w["cue"], w["values"]) for w in u.get("taken_back", [])] == ([(4.5, kept)] if kept else [])
    assert plan.get("would_take_back", []) == ([{"cue": 4.5, "values": kept}] if kept else [])


@pytest.mark.parametrize("runs", [3, 4.5, 6])
def test_a_tracking_break_in_front_of_the_running_cue(broken, runs):
    play(broken, f"Goto Sequence 1 Cue {runs}")
    if runs == 3:
        e = error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
        assert (e.code, e.ran) == ("would_change_stage", "no") and "this would change 10 values by tracking" in str(e)
    else:  # the break does its work
        call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert broken.stage_changes == []


def test_a_tracking_break_that_follows_rules(broken):
    """The rules of such a filter cannot be read. So the edit does not count on the break."""
    broken.sequence(1).cue(4.5).breaks = broken.add_mask("Filter", 50, "Rules", dynamic=True)
    plan = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, dry_run=True)
    assert "The tracking break in cue 4.5 is a filter with rules that I cannot read" in " ".join(plan["warnings"])
    assert plan["cues"][0]["tracks_into"] == {"from_cue": 3, "to_cue": 6, "cues": 3}
    play(broken, "Goto Sequence 1 Cue 6")
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "this could change 10 values by tracking" in str(e)
    whole = state(broken)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, allow_live=True)["cues"][0]
    assert r["kept_by_break"] == [{"cue": 4.5, "values": 15}] and r["tracks_into"]["to_cue"] == 3  # what really happened
    call(server.ma3_undo_change, r["change_id"], allow_live=True)
    assert state(broken) == whole


def test_an_overwrite_in_front_of_a_tracking_break(broken):
    """MA3 does not notice what an overwrite takes out of a cue. So the break does not keep the colors of cue 2."""
    whole = state(broken)
    for dry_run in (True, False):
        r = call(server.ma3_set_cue_values, "1", {"Zoom": 20}, 2, mode="overwrite", dry_run=dry_run)
        assert r["cues"][0]["tracks_into"] == {"from_cue": 3, "to_cue": 6, "cues": 3}
        assert "The tracking break in cue 4.5 does not keep out everything" in " ".join(r["warnings"])
    assert r["cues"][0]["kept_by_break"] == [{"cue": 4.5, "values": 1, "releases": 1}]
    assert (1, "ColorRGB_R") not in look_of(broken, 6) and (1, "Zoom") not in look_of(broken, 6)
    u = call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(broken) == whole and "warnings" not in u
    play(broken, "Goto Sequence 1 Cue 6")
    e = error(server.ma3_set_cue_values, "1", {"Zoom": 20}, 2, mode="overwrite")
    assert (e.code, e.ran) == ("would_change_stage", "no") and "this would change 30 values by tracking" in str(e)


def test_a_tracking_break_behind_a_tracking_distance(broken):
    """
    The dimmers of cue 3 end in cue 4.5. MA3 does not think of that when somebody deletes cue 3: it writes
    them into cue 4.5, and from there they go on into the running cue.
    """
    broken.sequence(1).cue(3).part(0).tracking_distance = "4.5"
    call(server.ma3_get_cue_values, 3)
    play(broken, "Goto Sequence 1 Cue 6")
    whole = state(broken)
    e = error(server.ma3_delete_cue, 3)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "this would change 10 values by tracking" in str(e)
    assert state(broken) == whole and broken.stage_changes == []
    play(broken, "Off Sequence 1")
    plan = call(server.ma3_delete_cue, 3, dry_run=True)
    r = call(server.ma3_delete_cue, 3)
    assert r["kept_by_break"] == [{"cue": 4.5, "values": 10}] and look_of(broken, 6)[(1, "Dimmer")] == 100
    assert r["tracks_into"] == plan["tracks_into"] == {"from_cue": 6, "to_cue": 6, "cues": 1}
    call(server.ma3_undo_change, r["change_id"])
    assert state(broken) == whole


@pytest.mark.parametrize("ends", ["a release", "values of its own"])
def test_a_tracking_break_that_nothing_reaches(broken, ends):
    """Cue 3 is in between. So what the operator stores into cue 4.5 at the same moment is no work of MA3."""
    if ends == "a release":
        broken.sequence(1).cue(3).release = True
    args, what = (("4.2", "1", 2), "Preset 4.2") if ends == "a release" else (("1.1", "1", 2), "33")
    before = broken.cue_values(1, 4.5)
    for dry_run in (True, False):
        r = call(server.ma3_apply_preset_to_cue, *args, dry_run=dry_run)
        assert "warnings" not in r and "tracks_into" not in r["cues"][0]
    assert broken.cue_values(1, 4.5) == before
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    broken.after("^Store Sequence 1 Cue 2 ", lambda: edit_as_operator(broken, 4.5, what=f"Fixture 1 At {what}"))
    cue = call(server.ma3_apply_preset_to_cue, *args, override=True)["cues"][0]
    assert broken.cue_values(1, 4.5) != before and "kept_by_break" not in cue


def test_the_operator_sets_the_same_channel_in_the_cue_with_the_break(broken):
    """
    At the same moment as the edit, and with red the console also stores green and blue. MA3 only writes values
    that the sequence had before, so others are the work of the operator, and an undo leaves them there.
    """
    what = "Fixture 1", 'Attribute "ColorRGB_R" At Absolute Percent 66'
    broken.after("^Store Sequence 1 Cue 2 ", lambda: edit_as_operator(broken, 4.5, what=what))
    cue = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)["cues"][0]
    assert broken.cue_values(1, 4.5)[(1, "ColorRGB_R")] == 66
    assert cue["kept_by_break"] == [{"cue": 4.5, "values": 12}]
    call(server.ma3_undo_change, cue["change_id"])
    now = broken.cue_values(1, 4.5)
    assert now[(1, "ColorRGB_R")] == 66 and (2, "ColorRGB_R") not in now


def test_the_cue_with_the_tracking_break_itself(broken):
    """The break only keeps out what comes from earlier cues."""
    for dry_run in (True, False):
        r = call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 4.5, dry_run=dry_run)
        assert "warnings" not in r and r["cues"][0]["tracks_into"] == {"from_cue": 6, "to_cue": 6, "cues": 1}
    assert look_of(broken, 6)[(1, "Dimmer")] == 20


def test_deleting_in_front_of_a_tracking_break(broken):
    look, whole = look_of(broken, 4.5), state(broken)
    plan = call(server.ma3_delete_cue, 2, dry_run=True)
    assert plan["tracks_into"]["to_cue"] == 3 and "There is a tracking break in cue 4.5" in plan["warnings"][0]
    r = call(server.ma3_delete_cue, 2)
    assert r["kept_by_break"] == [{"cue": 4.5, "values": 30}] and r["tracks_into"]["to_cue"] == 3
    assert look_of(broken, 4.5) == look and error(server.ma3_set_cue_timing, 4.5, fade_in=1).code == "not_read"
    call(server.ma3_undo_change, r["change_id"])
    assert state(broken) == whole


@pytest.mark.parametrize("empty", [False, True], ids=["with values", "empty"])
def test_deleting_a_release_in_front_of_a_tracking_break(broken, empty):
    """Cue 3 released what came before it. MA3 only thinks of the dimmers it had, so the colors of cue 2 get through."""
    cue = broken.sequence(1).cue(3)
    cue.release = True
    if empty:
        cue.part(0).values = {}
    call(server.ma3_get_cue_values, 3)
    whole = state(broken)
    plan = call(server.ma3_delete_cue, 3, dry_run=True)
    r = call(server.ma3_delete_cue, 3)
    assert r["tracks_into"] == plan["tracks_into"] == {"from_cue": 4.5, "to_cue": 6, "cues": 2}
    for answer in (plan, r):
        assert "The tracking break in cue 4.5 does not keep out everything" in " ".join(answer["warnings"])
    if empty:
        assert "kept_by_break" not in r
    else:
        assert r["kept_by_break"] == [{"cue": 4.5, "values": 10}]
    call(server.ma3_undo_change, r["change_id"])
    assert state(broken) == whole


def test_a_tracking_break_and_an_attribute_that_is_new(broken):
    """Nothing in front of cue 4.5 has a zoom, so there is no old value. MA3 writes a release then."""
    whole = state(broken)
    r = call(server.ma3_set_cue_values, "1 Thru 2", {"Zoom": 20, "Dimmer": 20}, 3)
    assert r["cues"][0]["kept_by_break"] == [{"cue": 4.5, "values": 4, "releases": 2}]
    assert broken.cue_values(1, 4.5)[(1, "Zoom")] == "release" and (1, "Zoom") not in look_of(broken, 4.5)
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(broken) == whole


def test_undo_in_front_of_a_tracking_break(console):
    """The break was set after the change. The undo copies the old cue back, and then MA3 does not care about breaks."""
    call(server.ma3_get_cue_values, 2)
    look = look_of(console, 4.5)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)["cues"][0]
    console.sequence(1).cue(4.5).breaks = console.everything
    call(server.ma3_get_cue_values, 4.5)
    plan = call(server.ma3_undo_change, r["change_id"], dry_run=True)
    u = call(server.ma3_undo_change, r["change_id"])
    for answer in (plan, u):
        assert answer["tracks_into"] == {"from_cue": 3, "to_cue": 4.5, "cues": 2}
        assert "The tracking break in cue 4.5 does not keep out everything" in answer["warnings"][0]
    assert "kept_by_break" not in u and look_of(console, 4.5) == look


def test_a_release_comes_back_in_front_of_a_tracking_break(console):
    """
    The colors of cue 2 reach cue 4.5 as long as cue 3 is gone. When cue 3 is back they do not: MA3 does not
    care about the break then.
    """
    console.sequence(1).cue(3).release = True
    look = look_of(console, 4.5)
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_delete_cue, 3)
    console.sequence(1).cue(4.5).breaks = console.everything
    assert look_of(console, 4.5) != look
    plan = call(server.ma3_undo_change, r["change_id"], dry_run=True)
    u = call(server.ma3_undo_change, r["change_id"])
    assert "kept_by_break" not in u
    assert u["tracks_into"] == plan["tracks_into"] == {"from_cue": 4.5, "to_cue": 4.5, "cues": 1}
    for answer in (plan, u):
        assert "The tracking break in cue 4.5 does not keep out everything" in " ".join(answer["warnings"])
    assert look_of(console, 4.5) == look


def test_an_undo_takes_a_release_away_in_front_of_a_tracking_break(console):
    """The operator set it. What MA3 then writes into cue 3 is not the work of somebody else, so the undo goes on."""
    console.sequence(1).cue(3).breaks = console.everything
    call(server.ma3_get_cue_values, 3)
    whole = state(console)
    r = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 2.5, cue_only=True)["cues"][0]
    assert console.cue_values(1, 3)[(101, "Dimmer")] == "release"
    console.sequence(1).cue(2.5).release = True
    assert error(server.ma3_undo_change, r["change_id"]).code == "changed"
    call(server.ma3_undo_change, r["change_id"], override=True)
    assert state(console) == whole


def test_the_cue_with_the_break_is_edited_in_the_same_request(broken):
    """Cue 4.5 gets old values because of the edit of cue 2, and an edit of its own. Its backup has to know the old values."""
    whole = state(broken)
    r = call(server.ma3_program_cues, [
        {"cue": 2, "looks": [{"fixtures": "1 Thru 5", "presets": ["4.2"]}]},
        {"cue": 4.5, "looks": [{"fixtures": "9", "values": {"Dimmer": 33}}]},
    ])
    assert broken.cue_values(1, 4.5)[(9, "Dimmer")] == 33
    call(server.ma3_undo_change, r["cues"][1]["change_id"])
    assert broken.cue_values(1, 4.5) == {(1, "Pan"): 10, **spots(range(1, 6), RED)}
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(broken) == whole


def test_the_operator_stores_into_the_cue_with_the_break(broken):
    """At the same moment as the edit of cue 2. That is no work of MA3, and it must not get lost."""
    broken.after("^Store Sequence 1 Cue 2 ", lambda: edit_as_operator(broken, 4.5))
    e = error(server.ma3_program_cues, [
        {"cue": 2, "looks": [{"fixtures": "1 Thru 5", "presets": ["4.2"]}]},
        {"cue": 4.5, "mode": "overwrite", "looks": [{"fixtures": "9", "values": {"Dimmer": 50}}]},
    ])
    assert e.code == "changed" and "cue 4.5" in str(e)
    assert e.result["cues"][0]["kept_by_break"] == [{"cue": 4.5, "values": 15}]
    assert broken.cue_values(1, 4.5)[(9, "Dimmer")] == 33


def test_cue_only_in_front_of_a_tracking_break(broken):
    """Nothing gets as far as the break."""
    whole = state(broken)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, cue_only=True)
    assert "kept_by_break" not in r["cues"][0] and "warnings" not in r
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(broken) == whole


@pytest.mark.parametrize("change", ["cue only", "undo of cue only"])
def test_an_undo_with_cue_only_and_a_tracking_break(broken, change):
    """
    The cue behind the edited one has a break. When it got its old values back first, MA3 would then
    protect the wrong ones. And what MA3 writes on the way is not the work of somebody else.
    """
    broken.sequence(1).cue(3).breaks = broken.everything
    broken.sequence(1).cue(3).part(0).values = {}
    call(server.ma3_get_cue_values, 3)
    whole = state(broken)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    after = state(broken)
    u = call(server.ma3_undo_change, r["change_id"])
    assert state(broken) == whole and "kept_by_break" not in u
    if change != "cue only":
        again = call(server.ma3_undo_change, u["change_id"])
        assert state(broken) == after and state(broken) != whole
        call(server.ma3_undo_change, again["change_id"])
        assert state(broken) == whole


def test_an_undo_of_an_overwrite_in_front_of_a_tracking_break(console):
    """The break only keeps dimmers, so cue 3 lost its colors. It got a release for the PAR, which has to go."""
    console.sequence(1).cue(3).breaks = console.add_mask("Filter", 50, "Dimmers", attributes=["Dimmer"])
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 2, mode="overwrite", cue_only=True)["cues"][0]
    assert console.cue_values(1, 3)[(101, "Dimmer")] == "release" and (1, "ColorRGB_R") not in look_of(console, 3)
    call(server.ma3_undo_change, r["change_id"])
    assert state(console) == before


def test_shared_cues_with_a_tracking_break(broken):
    """The break is part of the cue, so it also protects the other sequence with these cues."""
    broken.share(2, 1)
    play(broken, "Goto Sequence 2 Cue 4.5")
    call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert broken.stage_changes == []


# ---- absolute and relative values -------------------------------------------------------------


@pytest.fixture
def halves(broken):
    """Cue 1 has an absolute and a relative pan value, and cue 4.5 only an absolute one. The preset sets both."""
    broken.add_preset("21.2", "Swing", {"Pan": 60, "Pan relative": 7}, fixtures=[1])
    broken.sequence(1).cue(1).part(0).values |= {broken.ui(1, "Pan"): Value(30, None, False), broken.ui(1, "Pan relative"): Value(5, None, False)}
    call(server.ma3_get_cue_values, 1)
    return broken


@pytest.mark.parametrize("cue_only", [False, True])
def test_a_cue_that_has_one_half_of_a_channel_gets_the_other(halves, cue_only):
    """The relative value tracks into cue 4.5, which only has an absolute one. So MA3 only writes the old relative one there."""
    whole, looks = state(halves), {cue: look_of(halves, cue) for cue in (4.5, 6)}
    if cue_only:
        halves.sequence(1).cue(3).part(0).values[halves.ui(1, "Pan")] = Value(40, None, False)
        call(server.ma3_get_cue_values, 3)
        whole, looks = state(halves), {cue: look_of(halves, cue) for cue in (3, 4.5, 6)}
    r = call(server.ma3_apply_preset_to_cue, "21.2", "1", 2, cue_only=cue_only)["cues"][0]
    changed = 3 if cue_only else 4.5
    assert halves.cue_values(1, 2)[(1, "Pan relative")] == 7
    assert halves.cue_values(1, changed)[(1, "Pan relative")] == 5
    assert {cue: look_of(halves, cue) for cue in looks} == looks
    assert r["next_cue"]["changed"] if cue_only else r["kept_by_break"] == [{"cue": 4.5, "values": 1}]
    after = state(halves)
    u = call(server.ma3_undo_change, r["change_id"])
    assert state(halves) == whole
    call(server.ma3_undo_change, u["change_id"])
    assert state(halves) == after


def test_nothing_is_written_next_to_a_half_when_nothing_tracked_in(broken):
    """Nothing in front of cue 4.5 has a pan value. It has an absolute one, so MA3 forgets about the new relative one."""
    broken.add_preset("21.2", "Swing", {"Pan": 60, "Pan relative": 7}, fixtures=[1])
    whole = state(broken)
    for dry_run in (True, False):
        r = call(server.ma3_apply_preset_to_cue, "21.2", "1", 2, dry_run=dry_run)
        assert r["cues"][0]["tracks_into"] == {"from_cue": 3, "to_cue": 6, "cues": 3} and "kept_by_break" not in r["cues"][0]
        assert "The tracking break in cue 4.5 does not keep out everything" in " ".join(r["warnings"])
    assert look_of(broken, 4.5)[(1, "Pan relative")] == 7
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(broken) == whole
