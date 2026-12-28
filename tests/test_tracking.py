"""What an edit does to other cues and to the stage: tracking, Cue Only and running sequences."""

import pytest
from conftest import call, edit_as_operator, error, look_of, spots, state, when_reading
from fake_ma3 import Value

from ma3_mcp import server
from ma3_mcp.errors import MA3Error

RED = {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0}


# ---- running sequences ------------------------------------------------------------------------


@pytest.fixture
def running(console):
    """Sequence 1 runs in cue 3."""
    console.operator.cmd("Goto Sequence 1 Cue 3")
    console.commands.clear()
    console.stage_changes.clear()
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
    running.operator.cmd("Goto Sequence 1 Cue 4.5")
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
    for command in ("Goto Sequence 1 Cue 4.5", "Go+ Sequence 1"):
        running.operator.cmd(command)
    running.stage_changes.clear()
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
        running.sequence(1)._props["tracking"] = "No"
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
    running.operator.cmd("Goto Sequence 1 Cue 4.5")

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


@pytest.mark.parametrize("cue_only", [False, True])
@pytest.mark.parametrize("runs", [1, 3])
def test_a_new_cue_in_front_of_the_first_one(running, runs, cue_only):
    """Cue 1 only releases what comes before it because it is the first cue. It would not be the first any more."""
    running.operator.cmd(f"Goto Sequence 1 Cue {runs}")
    running.stage_changes.clear()
    plan = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5, cue_only=cue_only, dry_run=True)["cues"][0]
    assert f"running in cue {runs}, where this would change 1 value by tracking" in plan["live_effect"]
    e = error(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5, cue_only=cue_only)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert running.sequence(1).cue(0.5) is None and running.stage_changes == []
    # Cue 1 sets the dimmers of the spots itself.
    call(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 0.5)
    assert running.stage_changes == []


def test_a_release_of_its_own_stays_with_the_first_cue(running):
    """The console shows "Yes" and not "<Yes>" there, so the cue releases wherever it is."""
    running.sequence(1).cue(1).release = True
    running.sequence(1)._props["releasefirstcue"] = "No"
    call(server.ma3_get_cue_values, 1)
    call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5)
    assert running.stage_changes == []


def test_a_release_that_may_come_from_the_sequence(running):
    """
    A "Yes" at the first cue of a sequence that releases its first cue. Does the cue keep it when another
    one becomes the first? It would on this console, but nobody has seen how a real one shows the two.
    """
    running.sequence(1).cue(1).release = True
    running.operator.cmd("Goto Sequence 1 Cue 1")
    call(server.ma3_get_cue_values, 1)
    e = error(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 0.5)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "where this could change 1 value by tracking" in str(e)


@pytest.mark.parametrize("distance, reaches", [("3", False), ("Δ+1", False), ("4", False), ("4.5", True), ("Δ+1.5", True), ("99", True)])
def test_a_tracking_distance_in_between(running, distance, reaches):
    """Cue 3 sets the dimmers. When its values end before cue 4.5, those of cue 1 come back there."""
    running.sequence(1).cue(3).part(0).tracking_distance = distance
    running.operator.cmd("Goto Sequence 1 Cue 4.5")
    assert running.stage()[running.ui(1, "Dimmer")] == (100 if reaches else 80)
    running.stage_changes.clear()
    if reaches:
        call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 1)
    else:  # "could", because the distance may have been read wrong
        e = error(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 1)
        assert (e.code, e.ran) == ("would_change_stage", "no") and "this could change 1 value by tracking" in str(e)
    assert running.stage_changes == []


def test_a_new_last_cue_ends_a_tracking_distance(running):
    """
    The pan value of cue 4.5 ends there. It is the last cue, so the value goes on into cue 1 when the
    sequence starts again. Behind a new last cue it would not.
    """
    main = running.sequence(1)
    main._props["releasefirstcue"] = "No"
    main.cue(4.5).part(0).tracking_distance = "4.5"
    for text in ("Goto Sequence 1 Cue 4.5", "Go+ Sequence 1"):
        running.operator.cmd(text)
    assert running.stage()[running.ui(1, "Pan")] == 10
    running.stage_changes.clear()
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 6)
    assert (e.code, e.ran) == ("would_change_stage", "no")
    assert "running in cue 1, where this could change 1 value by tracking when the sequence has gone round once" in str(e)
    assert main.cue(6) is None and running.stage_changes == []


@pytest.mark.parametrize("text", ["2", "Auto"])
def test_a_tracking_distance_is_not_relied_on(running, text):
    """The values of cue 2 should end there. If that is read wrong, they would change the stage in cue 3."""
    running.sequence(1).cue(2).part(0)._property = lambda name, real=running.sequence(1).cue(2).part(0)._property: (
        (text, text) if name.lower() == "trackingdistance" else real(name))
    call(server.ma3_get_cue_values, 2)
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    assert e.code == "would_change_stage" and "where this could change 2 values by tracking" in str(e)


@pytest.mark.parametrize("prepare", ["release", "tracking off"])
def test_cue_only_writes_into_the_running_cue(running, prepare):
    """Nothing tracks into cue 3 there. The console can write default values into it all the same."""
    if prepare == "release":
        running.sequence(1).cue(3).release = True
    else:
        running.sequence(1)._props["tracking"] = "No"
    running.note_stage(prepare)
    running.stage_changes.clear()
    e = error(server.ma3_set_cue_values, "1 Thru 5", {"Pan": 20}, 2, cue_only=True)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "running in cue 3" in str(e)
    assert running.stage_changes == []


@pytest.mark.parametrize("kind", ["Time", "Follow"])
def test_the_sequence_switches_itself_off(running, kind):
    """The OffCue has a trigger. Whatever becomes the last cue would end the sequence, or not end it any more."""
    running.sequence(1)._kids[0].trigger = kind
    e = error(server.ma3_delete_cue, 4.5)
    assert e.code == "would_change_stage" and f"the OffCue would be next, and it starts by itself (trigger {kind})" in str(e)
    running.operator.cmd("Goto Sequence 1 Cue 4.5")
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
    console.operator.cmd("Goto Sequence 2 Cue 3")
    console.stage_changes.clear()
    before = state(console)
    head = "Sequence 2, which has the same cues as sequence 1, is running in cue 3"
    for e in (error(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 0}, 3), error(server.ma3_delete_cue, 3), error(server.ma3_set_cue_timing, 3, fade_in=1)):
        assert e.code == "would_change_stage" and f"{head}, which is the cue you " in str(e)
    assert f"{head}, where this would change 10 values by tracking" in str(error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2))
    assert f"{head} and cue 4.5 is next and would start by itself" in str(error(server.ma3_set_cue_trigger, 4.5, "Follow"))
    assert state(console) == before and console.stage_changes == []
    call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 1)
    console.operator.cmd("Off Sequence 2")
    call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 0}, 3)


@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5])
def test_the_operator_stores_while_shared_cues_are_compared(console, nth):
    """Whether two sequences share their cues is found out by comparing them. This must not make them look different."""
    console.share(2, 1)
    call(server.ma3_get_cue_values, 3)
    console.operator.cmd("Goto Sequence 2 Cue 3")
    before = console.cue_values(1, 3)
    when_reading(console, lambda: (edit_as_operator(console, 1, what="Fixture 101 At 0"), console.stage_changes.clear()), cue=1, nth=nth)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 0}, 3)
    assert e.code == "would_change_stage" and "Sequence 2, which has the same cues as sequence 1, is running in cue 3" in str(e)
    assert console.cue_values(1, 3) == before and [c for c in console.stage_changes if c.startswith("MCP")] == []


def test_another_sequence_with_the_same_cues_starts_in_between(console):
    """In any frame between the backup and the store. At first the console says that it is not running yet."""
    console.share(2, 1)
    answers = []
    for n in range(1, 100):
        for text in ("Goto Sequence 2 Cue 1", "Off Sequence 2"):  # so the current cue changes with the start
            console.operator.cmd(text)
        console.wait(lambda: not console.sequence(2).seen_running)
        call(server.ma3_get_cue_values, 3)
        left = [n]

        def frame():
            left[0] -= 1
            if left[0] == 0:
                console.operator.cmd("Goto Sequence 2 Cue 3")
            if left[0] <= 0:
                console.on_frame.remove(frame)

        console.stage_changes.clear()
        console.after("^Copy Sequence 1 Cue 3 ", lambda: console.on_frame.append(frame))
        try:
            call(server.ma3_set_cue_values, "1", {"Dimmer": n}, 3)
            answers.append("stored")
        except MA3Error as e:
            assert e.code == "would_change_stage" and "Sequence 2, which has the same cues as sequence 1, is running in cue 3" in str(e)
            answers.append("stopped")
        console.wait(lambda: left[0] <= 0)
        assert [c for c in console.stage_changes if c.startswith("MCP")] == [], f"frame {n}"
        if answers[-5:] == ["stored"] * 5:
            break
    assert answers.count("stopped") > 2 and answers[-1] == "stored"
def test_cue_only_in_a_sequence_that_tracks_in_another_way(console):
    """
    Sequence 2 has the same cues, and there the colors of cue 2 track into cue 3. In sequence 1 they do
    not, so for the console there is nothing to keep in cue 3.
    """
    console.share(2, 1)
    console.sequence(1)._props["tracking"] = "No"
    call(server.ma3_get_cue_values, 2)
    console.operator.cmd("Goto Sequence 2 Cue 3")
    console.stage_changes.clear()
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "is running in cue 3, where this could change" in str(e)
    assert console.cue_values(1, 2) == spots(range(1, 11), RED) and console.stage_changes == []


def test_another_sequence_with_other_cues(console):
    """Same numbers and names, but the values are different."""
    copy = console.add_sequence(2)
    for cue in console.sequence(1).cues:
        c = copy.add_cue(cue.no / 1000, name=cue.name)
        c.part(0).values = dict(cue.part(0).values)
    copy.cue(4.5).part(0).values = {console.ui(1, "Pan"): Value(11, None, False)}
    console.operator.cmd("Goto Sequence 2 Cue 3")
    console.stage_changes.clear()
    call(server.ma3_get_cue_values, 3)
    call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 0}, 3)
    assert console.stage_changes == []


def go(console):
    """The operator goes on to the next cue."""
    console.operator.cmd("Go+ Sequence 1")
    console.stage_changes.clear()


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
    console.operator.cmd("Goto Sequence 1 Cue 1")
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 5)
    before = state(console)
    console.after("^Copy Sequence 1 Cue 2", lambda: go(console))
    e = error(tool, *args, **kwargs)
    assert e.code == "would_change_stage" and "running in cue 2" in str(e)
    assert state(console) == before and console.stage_changes == []


@pytest.mark.parametrize("nth", [1, 2, 3, 4])
def test_somebody_deletes_the_cue_that_was_in_between(running, nth):
    """Cue 3 sets the dimmers itself, so cue 1 could be changed. Without cue 3 its dimmers are on stage in cue 4.5."""
    running.operator.cmd("Goto Sequence 1 Cue 4.5")
    before = running.cue_values(1, 1)
    when_reading(running, lambda: running.operator.cmd("Delete Sequence 1 Cue 3 /NoConfirmation"), cue=3, nth=nth)
    running.stage_changes.clear()
    try:
        call(server.ma3_set_cue_values, "1 Thru 10", {"Dimmer": 20}, 1)
    except MA3Error as e:
        assert (e.code, e.ran) == ("would_change_stage", "no") and running.cue_values(1, 1) == before
    assert [why for why in running.stage_changes if why.startswith("MCP")] == []


@pytest.mark.parametrize("tool, args", [(server.ma3_set_cue_timing, (2, 0, 9)), (server.ma3_set_cue_trigger, (3, "Follow"))])
def test_the_operator_presses_go_while_a_time_is_checked(console, tool, args):
    console.operator.cmd("Goto Sequence 1 Cue 1")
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
    console.operator.cmd("Goto Sequence 1 Cue 3")
    main, before = console.sequence(1), state(console)

    def jump():
        if console.sent("^Copy"):
            main.start(main.cue(3) if main.current.no != 3000 else main.cue(4.5))

    console.seconds_per_read = 0.02
    console.on_frame.append(jump)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 1}, 2)
    assert e.code in ("changed", "would_change_stage")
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


@pytest.mark.parametrize("keeps", [True, False], ids=["kept", "lost"])
def test_overwriting_with_cue_only(console, keeps):
    """It is not known whether Cue Only looks after the values that an overwrite takes away."""
    console.quirks.cue_only_keeps_removed = keeps
    call(server.ma3_get_cue_values, 3)
    whole, before = state(console), look_of(console, 4.5)
    plan = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", cue_only=True, dry_run=True)
    assert "I do not know whether cue_only keeps their values for cue 4.5" in plan["warnings"][0]
    r = call(server.ma3_set_cue_values, "1", {"Pan": 20}, 3, mode="overwrite", cue_only=True)
    cue = r["cues"][0]
    if keeps:
        assert look_of(console, 4.5) == before
        assert "tracks_into" not in cue and not any("did not keep" in w for w in r.get("warnings", []))
    else:
        assert look_of(console, 4.5) != before
        assert cue["tracks_into"]["from_cue"] == 4.5
        assert "cue_only did not keep 10 values as they were for cue 4.5" in " ".join(r["warnings"])
    call(server.ma3_undo_change, cue["change_id"])
    assert state(console) == whole


@pytest.mark.parametrize("stops", [True, False], ids=["default-values", "tracks-on"])
def test_cue_only_with_an_attribute_that_is_new(console, stops):
    """No earlier cue has a zoom value, so there is nothing that cue 3 could keep."""
    console.quirks.cue_only_keeps_new = stops
    call(server.ma3_get_cue_values, 2)
    whole = state(console)
    plan = call(server.ma3_set_cue_values, "1", {"Zoom": 20}, 2, cue_only=True, dry_run=True)
    assert "MA3 would write default values for them into cue 3" in plan["warnings"][0]
    r = call(server.ma3_set_cue_values, "1", {"Zoom": 20}, 2, cue_only=True)
    zoom = look_of(console, 3)[(1, "Zoom")]
    if stops:
        assert zoom == 50 and "so MA3 wrote default values for them into cue 3" in " ".join(r["warnings"])
    else:
        assert zoom == 20 and "cue_only did not keep 1 values as they were for cue 3" in " ".join(r["warnings"])
        assert r["cues"][0]["tracks_into"]["from_cue"] == 3
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == whole


@pytest.mark.parametrize("cue, runs, values, mode", [(2, 3, {"Zoom": 20}, "merge"), (3, 4.5, {"Pan": 20}, "overwrite")], ids=["new", "removed"])
@pytest.mark.parametrize("live", [False, True], ids=["Preview", "live"])
def test_cue_only_does_not_always_protect_the_running_cue(console, cue, runs, values, mode, live):
    console.quirks.cue_only_keeps_new = False
    call(server.ma3_get_cue_values, cue)
    console.operator.cmd(f"Goto Sequence 1 Cue {runs}")
    before = state(console)
    if live:
        call(server.ma3_select, "1")
        call(server.ma3_set_attribute, *next(iter(values.items())))
        console.stage_changes.clear()
        e = error(server.ma3_store_cue, cue, overwrite=mode == "overwrite", cue_only=True)
    else:
        console.stage_changes.clear()
        plan = call(server.ma3_set_cue_values, "1", values, cue, mode=mode, cue_only=True, dry_run=True)
        assert f"running in cue {runs}" in plan["cues"][0]["live_effect"]
        e = error(server.ma3_set_cue_values, "1", values, cue, mode=mode, cue_only=True)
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
    """Cue Only would write into that cue, and nobody has looked at it."""
    call(server.ma3_get_cue_values, 2)
    console.after("^At Preset", lambda: edit_as_operator(console, 2.5))
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)
    assert (e.code, e.retry_safe) == ("changed", True) and "right behind cue 2" in str(e)
    assert console.cue_values(1, 2.5) == {(9, "Dimmer"): 33}
    assert console.cue_values(1, 2) == spots(range(1, 11), RED)


# ---- tracking breaks --------------------------------------------------------------------------


@pytest.fixture
def broken(console):
    """Cue 4.5 has a tracking break: edits in front of it do not change it. Everything was read."""
    console.sequence(1).cue(4.5).breaks = True
    console.sequence(1).add_cue(6, {(101, "Dimmer"): 10}, "End")
    for cue in (1, 2, 3, 4.5, 6):
        call(server.ma3_get_cue_values, cue)
    return console


@pytest.mark.parametrize("stops, kept", [(None, 10), ({"ColorRGB_R"}, 5), ({"Dimmer"}, 0)], ids=["all", "only red", "only dimmers"])
def test_a_tracking_break_keeps_later_cues(broken, stops, kept):
    """MA3 writes the old colors into cue 4.5. The break can have a filter, and nobody can see that."""
    broken.sequence(1).cue(4.5).break_filter = stops
    looks, whole = {cue: look_of(broken, cue) for cue in (4.5, 6)}, state(broken)
    plan = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, dry_run=True)
    assert plan["cues"][0]["tracks_into"] == {"from_cue": 3, "to_cue": 3, "cues": 1}
    assert "There is a tracking break in cue 4.5" in plan["warnings"][0] and "I cannot see whether the break has a filter" in plan["warnings"][0]
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    cue, said = r["cues"][0], " ".join(r.get("warnings", []))
    if stops is None:
        assert {cue: look_of(broken, cue) for cue in (4.5, 6)} == looks
        assert cue["tracks_into"] == plan["cues"][0]["tracks_into"]
    else:
        assert cue["tracks_into"] == {"from_cue": 3, "to_cue": 6, "cues": 3}
    if kept:
        assert cue["kept_by_break"] == [{"cue": 4.5, "values": kept}] and f"MA3 wrote {kept} values into it to keep it as it was. ma3_undo" in said
        assert error(server.ma3_set_cue_timing, 4.5, fade_in=1).code == "not_read"  # what was known about it is not true any more
    else:
        assert "kept_by_break" not in cue and "tracking break" not in said
    u = call(server.ma3_undo_change, cue["change_id"])
    assert {cue: look_of(broken, cue) for cue in (4.5, 6)} == looks
    assert u["tracks_into"] == cue["tracks_into"]
    assert {k: v for k, v in state(broken).items() if k != 4500} == {k: v for k, v in whole.items() if k != 4500}
    assert (f"made MA3 write {kept} values into cue 4.5" in " ".join(u.get("warnings", []))) == (kept > 0)


@pytest.mark.parametrize("runs", [3, 4.5, 6])
def test_a_tracking_break_in_front_of_the_running_cue(broken, runs):
    broken.operator.cmd(f"Goto Sequence 1 Cue {runs}")
    broken.stage_changes.clear()
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert (e.code, e.ran) == ("would_change_stage", "no") and f"this {'would' if runs == 3 else 'could'} change 10 values by tracking" in str(e)
    if runs != 3:  # the break does its work
        call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, allow_live=True)
    assert broken.stage_changes == []


def test_the_old_values_in_a_tracking_break_go_on(broken):
    """
    The dimmers of cue 3 end in cue 4.5. Without cue 3, MA3 writes them into cue 4.5, and from there they
    go on into the running cue. Unless the break has a filter without dimmers, so this is not certain.
    """
    broken.sequence(1).cue(3).part(0).tracking_distance = "4.5"
    call(server.ma3_get_cue_values, 3)
    broken.operator.cmd("Goto Sequence 1 Cue 6")
    broken.stage_changes.clear()
    e = error(server.ma3_delete_cue, 3)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "this could change 10 values by tracking" in str(e)
    assert broken.stage_changes == []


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


def test_the_cue_with_the_tracking_break_itself(broken):
    """The break only keeps out what comes from earlier cues."""
    for dry_run in (True, False):
        r = call(server.ma3_set_cue_values, "1", {"Dimmer": 20}, 4.5, dry_run=dry_run)
        assert "warnings" not in r and r["cues"][0]["tracks_into"] == {"from_cue": 6, "to_cue": 6, "cues": 1}
    assert look_of(broken, 6)[(1, "Dimmer")] == 20


@pytest.mark.parametrize("holds", ["all", "store"])
def test_deleting_in_front_of_a_tracking_break(broken, holds):
    """It is not known whether MA3 also writes the old values then."""
    broken.quirks.breaks_hold = holds
    look, whole = look_of(broken, 4.5), state(broken)
    plan = call(server.ma3_delete_cue, 2, dry_run=True)
    assert plan["tracks_into"]["to_cue"] == 3 and "There is a tracking break in cue 4.5" in plan["warnings"][0]
    r = call(server.ma3_delete_cue, 2)
    if holds == "all":
        assert r["kept_by_break"] == [{"cue": 4.5, "values": 30}] and r["tracks_into"]["to_cue"] == 3
        assert look_of(broken, 4.5) == look and error(server.ma3_set_cue_timing, 4.5, fade_in=1).code == "not_read"
    else:
        assert "kept_by_break" not in r and r["tracks_into"]["to_cue"] == 6
    call(server.ma3_undo_change, r["change_id"])
    assert look_of(broken, 4.5) == look and state(broken)[2000] == whole[2000]


@pytest.mark.parametrize("empty, kept", [(False, {"new": 30, "values": 40}), (True, {"new": 40, "values": 40})], ids=["with values", "empty"])
def test_deleting_a_release_in_front_of_a_tracking_break(broken, empty, kept):
    """Cue 3 released what came before it, so more than its own channels change behind it."""
    cue = broken.sequence(1).cue(3)
    cue.release = True
    if empty:
        cue.part(0).values = {}
    call(server.ma3_get_cue_values, 3)
    whole = state(broken)
    plan = call(server.ma3_delete_cue, 3, dry_run=True)
    r = call(server.ma3_delete_cue, 3)
    assert "There is a tracking break in cue 4.5" in plan["warnings"][0]
    assert r["tracks_into"] == plan["tracks_into"] == {"from_cue": 4.5, "to_cue": 6, "cues": 2}  # the colors, which it did not have
    assert r["kept_by_break"] == [{"cue": 4.5, **kept}]
    call(server.ma3_undo_change, r["change_id"])
    assert state(broken)[3000] == whole[3000]


def test_a_tracking_break_and_an_attribute_that_is_new(broken):
    """Nothing in front of cue 4.5 has a zoom, so there is no old value that MA3 could write."""
    r = call(server.ma3_set_cue_values, "1 Thru 2", {"Zoom": 20, "Dimmer": 20}, 3)
    assert r["cues"][0]["kept_by_break"] == [{"cue": 4.5, "new": 2, "values": 4}] and look_of(broken, 4.5)[(1, "Zoom")] == 50
    assert "MA3 wrote 4 values into it to keep it as it was. It had no value for 2 of them before." in " ".join(r["warnings"])
    u = call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert "Before, it had no value for 2 of them, so look at that cue." in u["warnings"][0]


def test_undo_in_front_of_a_tracking_break(console):
    """The break was set after the change. Now the undo makes MA3 write into that cue."""
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)["cues"][0]
    console.sequence(1).cue(4.5).breaks = True
    call(server.ma3_get_cue_values, 4.5)
    look = look_of(console, 4.5)
    plan = call(server.ma3_undo_change, r["change_id"], dry_run=True)
    assert "There is a tracking break in cue 4.5" in plan["warnings"][0] and plan["tracks_into"]["to_cue"] == 3
    u = call(server.ma3_undo_change, r["change_id"])
    assert u["kept_by_break"] == [{"cue": 4.5, "values": 10}] and look_of(console, 4.5) == look
    assert u["tracks_into"] == plan["tracks_into"]
    assert error(server.ma3_set_cue_timing, 4.5, fade_in=1).code == "not_read"


def test_the_forecast_of_an_undo_in_front_of_a_tracking_break(broken):
    """The value of cue 3 ends there. A copy of the cue could lose that for a moment, but nobody knows."""
    part = broken.sequence(1).cue(3).part(0)
    part.values, part.tracking_distance = {broken.ui(101, "Dimmer"): Value(40, None, False)}, "3"
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_delete_cue, 3)
    for dry_run in (True, False):
        u = call(server.ma3_undo_change, r["change_id"], dry_run=dry_run)
        assert "tracks_into" not in u and "warnings" not in u


def test_undo_brings_a_release_back_in_front_of_a_tracking_break(console):
    """The colors of cue 2 reach cue 4.5 as long as cue 3 is gone. The break keeps them there."""
    console.sequence(1).cue(3).release = True
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_delete_cue, 3)
    console.sequence(1).cue(4.5).breaks = True
    look = look_of(console, 4.5)
    u = call(server.ma3_undo_change, r["change_id"])
    assert u["kept_by_break"] == [{"cue": 4.5, "values": 40}] and look_of(console, 4.5) == look


def test_an_undo_takes_a_release_away_in_front_of_a_tracking_break(console):
    """The operator set it. What MA3 then writes into cue 3 is not the work of somebody else, so the undo goes on."""
    console.sequence(1).cue(3).breaks = True
    call(server.ma3_get_cue_values, 3)
    whole = state(console)
    r = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 2.5, cue_only=True)["cues"][0]
    assert console.cue_values(1, 3)[(101, "Dimmer")] == 0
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
    between = {k: v for k, v in state(broken).items()}
    call(server.ma3_undo_change, r["cues"][1]["change_id"])
    assert broken.cue_values(1, 4.5) == {(1, "Pan"): 10, **{(f, c): v for f in range(1, 6) for c, v in (("ColorRGB_R", 100), ("ColorRGB_B", 0))}}
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(broken)[2000] == whole[2000] and between != whole


def test_the_operator_stores_into_the_cue_with_the_break(broken):
    """At the same moment as the edit of cue 2. That is no work of MA3, and it must not get lost."""
    broken.after("^Store Sequence 1 Cue 2 ", lambda: edit_as_operator(broken, 4.5))
    e = error(server.ma3_program_cues, [
        {"cue": 2, "looks": [{"fixtures": "1 Thru 5", "presets": ["4.2"]}]},
        {"cue": 4.5, "mode": "overwrite", "looks": [{"fixtures": "9", "values": {"Dimmer": 50}}]},
    ])
    assert e.code == "changed" and "cue 4.5" in str(e)
    assert e.result["cues"][0]["kept_by_break"] == [{"cue": 4.5, "values": 10}]
    assert broken.cue_values(1, 4.5)[(9, "Dimmer")] == 33


def test_cue_only_in_front_of_a_tracking_break(broken):
    """Nothing gets as far as the break."""
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, cue_only=True)
    assert "kept_by_break" not in r["cues"][0] and "warnings" not in r


def test_cue_only_starts_something_new_in_front_of_a_tracking_break(broken):
    """Cue 3 releases, so nothing of cue 2 gets past it. But MA3 writes default values into cue 3, and those go on."""
    broken.sequence(1).cue(3).release = True
    r = call(server.ma3_program_cues, [
        {"cue": 2, "cue_only": True, "looks": [{"fixtures": "1", "values": {"Zoom": 20}}]},
        {"cue": 4.5, "looks": [{"fixtures": "9", "values": {"Dimmer": 33}}]},
    ])
    assert r["cues"][0]["kept_by_break"] == [{"cue": 4.5, "new": 1, "values": 1}]
    assert broken.cue_values(1, 3)[(1, "Zoom")] == 50 and broken.cue_values(1, 4.5)[(9, "Dimmer")] == 33


@pytest.mark.parametrize("change", ["cue only", "undo of cue only"])
def test_an_undo_with_cue_only_and_a_tracking_break(broken, change):
    """
    The cue behind the edited one has a break. When it got its old values back first, MA3 would then
    protect the wrong ones. And what MA3 writes on the way is not the work of somebody else.
    """
    broken.sequence(1).cue(3).breaks = True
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
    """
    The break only keeps dimmers, so cue 3 lost its colors. Cue 3 has to be put back last: without its
    value for the PAR, MA3 would write the one that tracks in from cue 2 into it.
    """
    cue = console.sequence(1).cue(3)
    cue.breaks, cue.break_filter = True, {"Dimmer"}
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    r = call(server.ma3_set_cue_values, "101", {"Dimmer": 50}, 2, mode="overwrite", cue_only=True)["cues"][0]
    assert console.cue_values(1, 3)[(101, "Dimmer")] == 0 and (1, "ColorRGB_R") not in look_of(console, 3)
    call(server.ma3_undo_change, r["change_id"])
    assert state(console) == before


def test_shared_cues_with_a_tracking_break(broken):
    """In sequence 2 nothing tracks, so cue 4.5 has no colors there until MA3 writes the old ones into it."""
    broken.share(2, 1)
    broken.sequence(2)._props["tracking"] = "No"
    broken.operator.cmd("Goto Sequence 2 Cue 4.5")
    broken.stage_changes.clear()
    e = error(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "Sequence 2" in str(e) and "could change" in str(e)
    assert broken.stage_changes == []
