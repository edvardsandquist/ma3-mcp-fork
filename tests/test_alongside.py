"""The operator steps through the cues while the agent works. That stops nothing, except what would take away the cue they are in."""

import itertools

import pytest
from area_fixtures import unlock
from conftest import by_agent, call, error, in_the_next_frame, play, state

from ma3_mcp import server

SEEN = "The operator can see something of this on stage now."
RED = [{"fixtures": "1 Thru 5", "presets": ["4.1"]}]
RECIPE = {"group": "1", "preset": "1.1"}

EDITS = {
    "values": lambda: call(server.ma3_set_cue_values, "1", {"Dimmer": 1}, 2),
    "the same cue": lambda: call(server.ma3_set_cue_values, "1", {"Dimmer": 1}, 3),
    "overwrite": lambda: call(server.ma3_set_cue_values, "1", {"Dimmer": 1}, 3, mode="overwrite"),
    "cue only": lambda: call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 1, cue_only=True),
    "a new cue": lambda: call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2.5),
    "many cues": lambda: call(server.ma3_program_cues, [{"cue": cue, "looks": RED} for cue in (1, 2, 2.5, 3, 4.5, 6)]),
    "timing": lambda: call(server.ma3_set_cue_timing, 3, fade_in=7),
    "trigger": lambda: call(server.ma3_set_cue_trigger, 4.5, "Time", 500),
    "recipe": lambda: call(server.ma3_set_recipe, 3, **RECIPE),
    "copy": lambda: call(server.ma3_copy_cues, 1, 4),
    "new numbers": lambda: call(server.ma3_move_cues, "1 Thru", 10, step=5),
    "group": lambda: call(server.ma3_store_group, "1", "1 Thru 3", mode="remove", override=True),
    "preset": lambda: call(server.ma3_store_preset, "4.1", [{"fixtures": "1 Thru 5", "values": {"ColorRGB_R": 20}}], override=True),
    "settings": lambda: call(server.ma3_set_sequence, 1, settings={"tracking": False}),
    "position": lambda: call(server.ma3_set_positions, [{"fixtures": "1", "x": 1}]),
}


def step_through(console, sequence=1):
    """The operator is in another cue in every frame. Nobody is that fast, so whatever waits for a quiet moment fails."""
    main, jumps = console.sequence(sequence), itertools.count()

    def jump():
        cues = main.cues
        if cues:
            main.start(cues[next(jumps) % len(cues)])

    console.on_frame.append(jump)
    return jump


@pytest.fixture
def notes(console):
    """The agent has read everything, and the operator is in cue 3."""
    for cue in (1, 2, 3, 4.5):
        call(server.ma3_get_cue_values, cue)
    play(console, "Goto Sequence 1 Cue 3")
    return console


@pytest.mark.parametrize("name", EDITS)
def test_edits_while_the_operator_is_in_a_cue(notes, name):
    r = EDITS[name]()
    assert r.get("change_id") or r["cues"][0]["change_id"]
    assert notes.sequence(1).running and notes.agent.previewed == notes.agent.live == {}


@pytest.mark.parametrize("name", EDITS)
def test_edits_while_the_operator_steps_through_the_cues(notes, name):
    step_through(notes)
    r = EDITS[name]()
    assert r.get("change_id") or r["cues"][0]["change_id"]
    if name == "many cues":
        assert len(r["cues"]) == 6
    assert notes.agent.previewed == notes.agent.live == {}


@pytest.mark.parametrize("name", EDITS)
def test_undo_while_the_operator_steps_through_the_cues(notes, name):
    before = state(notes)
    r = EDITS[name]()
    ids = [c["change_id"] for c in r["cues"]] if "cues" in r and "change_id" not in r else [r["change_id"]]
    if name in ("a new cue", "many cues", "copy"):
        # Taking a cue away needs the operator to be somewhere else, see below.
        play(notes, "Goto Sequence 1 Cue 3")
    else:
        step_through(notes)
    for change in reversed(ids):
        call(server.ma3_undo_change, change, override=True)
    assert state(notes) == before


def test_the_answer_tells_what_the_operator_sees(notes):
    r = call(server.ma3_program_cues, [{"cue": cue, "looks": [{"fixtures": "1", "values": {"Pan": 5}}]} for cue in (1, 2, 3)])
    told = [w for w in r["warnings"] if SEEN in w]
    assert len(told) == 1 and "Sequence 1 is running in cue 3, where this would change 1 value by tracking" in told[0]
    assert SEEN not in str(call(server.ma3_set_cue_values, "1", {"Pan": 7}, 4.5).get("warnings"))
    plan = call(server.ma3_set_cue_values, "1", {"Tilt": 9}, 2, dry_run=True)
    assert "is running in cue 3" in plan["cues"][0]["live_effect"]


def test_the_stage_can_still_be_left_alone(notes):
    before = state(notes)
    e = error(server.ma3_set_cue_values, "1", {"Pan": 5}, 2, allow_live=False)
    assert (e.code, e.ran) == ("would_change_stage", "no") and state(notes) == before and by_agent(notes) == []


# ---- the cue that the operator is in ------------------------------------------------------------


def test_the_running_cue_is_not_deleted(notes):
    before = state(notes)
    assert "is running in cue 3" in call(server.ma3_delete_cue, 3, dry_run=True)["would_stop"]
    e = error(server.ma3_delete_cue, 3, override=True)
    assert (e.code, e.ran) == ("would_change_stage", "no") and "Do the rest of the work first" in str(e)
    assert state(notes) == before
    call(server.ma3_delete_cue, 2)  # any other one goes, also when something of it tracks into the running cue
    play(notes, "Goto Sequence 1 Cue 1")
    call(server.ma3_delete_cue, 3)
    assert [c.no for c in notes.sequence(1).cues] == [1000, 4500]


def test_the_operator_goes_into_the_cue_before_it_is_deleted(notes):
    before = state(notes)
    in_the_next_frame(notes, "^Copy Sequence 1 Cue 2 ", lambda: notes.sequence(1).start(notes.sequence(1).cue(2)))
    e = error(server.ma3_delete_cue, 2)
    assert e.code == "would_change_stage" and "in cue 2" in str(e) and state(notes) == before


def test_a_new_cue_is_not_undone_while_the_operator_is_in_it(notes):
    change = call(server.ma3_apply_preset_to_cue, "4.2", "1", 5)["cues"][0]["change_id"]
    play(notes, "Goto Sequence 1 Cue 5")
    assert "in cue 5" in call(server.ma3_undo_change, change, dry_run=True)["would_stop"]
    e = error(server.ma3_undo_change, change)
    assert (e.code, e.ran) == ("would_change_stage", "no") and notes.sequence(1).cue(5)
    play(notes, "Goto Sequence 1 Cue 1")
    call(server.ma3_undo_change, change)
    assert not notes.sequence(1).cue(5)


def test_the_running_cue_does_not_get_another_place(notes):
    before = state(notes)
    e = error(server.ma3_move_cues, 3, 1.5)
    assert (e.code, e.ran) == ("would_change_stage", "no") and state(notes) == before
    e = error(server.ma3_copy_cues, 1, 3, override=True)
    assert (e.code, e.ran) == ("would_change_stage", "no") and state(notes) == before
    call(server.ma3_move_cues, 2, 0.5)
    call(server.ma3_move_cues, "0.5 Thru", 10, step=10)
    assert [c.no for c in notes.sequence(1).cues] == [10000, 20000, 30000, 40000]


def test_a_running_sequence_is_not_deleted(notes):
    r = call(server.ma3_create_sequence, 7, copy_from=1)
    play(notes, "Goto Sequence 7 Cue 1")
    for e in (error(server.ma3_delete_sequence, 7, override=True), error(server.ma3_undo_change, r["change_id"], override=True)):
        assert (e.code, e.ran) == ("would_change_stage", "no") and "Sequence 7 is running" in str(e)
    assert notes.sequence(7).running


# ---- the patch ------------------------------------------------------------------------------------


def test_cloning_while_the_operator_steps_through_the_cues(notes):
    step_through(notes)
    assert call(server.ma3_clone, "101", "102", override=True)["change_id"]


def test_the_patch_needs_no_command(notes):
    """Right after the start, and with fixtures that are on stage."""
    assert call(server.ma3_set_patch, [server.PatchEdit(fixtures="1", address="8.001")])["on_stage_now"] == [1]


def test_values_in_a_programmer_stop_new_fixtures_and_their_undo(notes):
    """MA3 makes more of them active when the patch changes, and then they end up in the next cue of the operator."""
    unlock(notes)
    change = call(server.ma3_add_fixtures, "Aura", 1, 301, "3", mode="Standard")["change_id"]
    notes.operator.cmd("Fixture 7 At 50")
    assert error(server.ma3_add_fixtures, "Aura", 1, 302, "3", mode="Standard").code == "programmer_in_use"
    e = error(server.ma3_undo_change, change)
    assert (e.code, e.ran) == ("programmer_in_use", "no") and notes.fixture(301) and notes.operator.live
    call(server.ma3_undo_change, change, override=True)
    assert notes.fixture(301) is None


def test_fixtures_on_stage_can_be_deleted(notes):
    call(server.ma3_delete_fixtures, "1", override=True)
    assert notes.fixture(1) is None
