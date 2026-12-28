"""What only showed on a real onPC 2.5.1. The simulated console does the same."""

import pytest
from conftest import call, edit_as_operator, error, look_of, play, state
from fake_ma3 import SPOT, XYZ

from ma3_mcp import server

ZOOM = 'Attribute "Zoom" At Absolute Percent '
RELATIVE = 'Attribute "Zoom" At Relative Percent 5'


def store_part(console, cue, part, *what):
    """The operator stores a part of a cue."""
    for text in ("ClearAll", *what, f'Store Sequence 1 Cue {cue} Part {part} /Merge /CueOnly "Off" /NoConfirmation', "ClearAll"):
        assert console.operator.cmd(text) == "OK"


@pytest.fixture
def two_parts(console):
    """
    Part 1 of cue 3 has the zoom of spots 1 and 2, and for spot 2 a relative value as well. When something else
    gets their zoom, MA3 takes that of spot 1 out of part 1, but leaves that of spot 2 there.
    """
    store_part(console, 3, 1, "Fixture 1 + 2", ZOOM + "20", "ClearSelection", "Fixture 2", RELATIVE)
    call(server.ma3_get_cue_values, 3)
    return console


@pytest.fixture
def split(two_parts):
    """Now part 0 has the relative zoom of spot 1 and part 1 the absolute one."""
    store_part(two_parts, 3, 0, "Fixture 1", RELATIVE)
    assert two_parts.sequence(1).cue(3).is_split
    call(server.ma3_get_cue_values, 3)
    two_parts.global_vars.data["MCP_MODE"] = "full"
    return two_parts


# ---- values that stay in a higher part ---------------------------------------------------------------


@pytest.mark.parametrize("mode", ["merge", "overwrite"])
def test_an_old_value_does_not_win_in_a_higher_part(two_parts, mode):
    """A second store takes out what the first one left there."""
    before = state(two_parts)
    plan = call(server.ma3_set_cue_values, "1 + 2", {"Zoom": 70}, 3, mode=mode, dry_run=True)["cues"][0]
    cue = call(server.ma3_set_cue_values, "1 + 2", {"Zoom": 70}, 3, mode=mode)["cues"][0]
    assert "would_stop" not in plan and plan.get("tracks_into") == cue.get("tracks_into")
    look = look_of(two_parts, 3)
    assert (look[(1, "Zoom")], look[(2, "Zoom")], look[(2, "Zoom relative")]) == (70, 70, 5)
    assert len(two_parts.sent("^Store Sequence 1 Cue 3 Part 0 /")) == 2
    undo = call(server.ma3_undo_change, cue["change_id"])
    assert state(two_parts) == before
    call(server.ma3_undo_change, undo["change_id"])
    assert look_of(two_parts, 3) == look


def test_one_store_is_enough_when_nothing_stays(two_parts):
    call(server.ma3_set_cue_values, "2", {"Zoom": 70}, 3)
    assert look_of(two_parts, 3)[(2, "Zoom")] == 70 and len(two_parts.sent("^Store Sequence 1 Cue 3 ")) == 1


def test_the_live_programmer_cannot_be_stored_twice(two_parts):
    before = state(two_parts)
    call(server.ma3_select, "1 + 2")
    call(server.ma3_set_attribute, "Zoom", 70)
    e = error(server.ma3_store_cue, 3, sequence=1)
    assert e.code == "conflict" and "part 1 of cue 3 has other values for some of these channels" in str(e)
    assert state(two_parts) == before and two_parts.sent("^(Store|Copy)") == []
    call(server.ma3_store_cue_part, 3, 1, sequence=1)  # as the message says
    assert look_of(two_parts, 3)[(1, "Zoom")] == 70


def test_values_that_the_console_damages(two_parts):
    """Now and then a 0 stays in the higher part, and wins. Nobody can foresee that, but the tool notices it."""
    before = state(two_parts)
    two_parts.quirks.leaves_zero = True
    e = error(server.ma3_set_cue_values, "1", {"Zoom": 70}, 3)
    assert e.code == "stored_wrong" and "it left 1 wrong values for the same attributes in part 1" in str(e)
    call(server.ma3_undo_change, e.change_id)
    assert state(two_parts) == before


# ---- copying cues --------------------------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "Copy Sequence 1 Cue 3 At Sequence 1 Cue 9 /NC", "Copy Cue 3 At 9 /NC", "cop seq 1 cue 1 thru 5 at seq 5 cue 11 /nc",
    "Select Sequence 1; Copy Sequence 1 Cue 3 At Cue 9 /NC",
])
def test_a_copy_that_would_stop_all_playback(split, line):
    e = error(server.ma3_command, line)
    assert (e.code, e.ran) == ("not_supported", "no")
    assert "Sequence 1 cue 3 has values for the same channels in several parts" in str(e)
    assert "Copy its parts one by one" in str(e) and split.sent("^(Copy|cop|Select)") == []


@pytest.mark.parametrize("line", ["Copy Sequence 1 Cue 3 Part 1 At Sequence 1 Cue 9 Part 1", "Copy Sequence 5 Cue 1 At Sequence 5 Cue 9"])
def test_other_copies(split, line):
    call(server.ma3_command, line + ' /CopyCueSource "Content" /NC')


def test_a_backup_is_made_part_by_part(split):
    """The first version copied the whole cue. The console fixture notices what that does to the playback."""
    cue = call(server.ma3_set_cue_values, "5", {"Dimmer": 10}, 3)["cues"][0]
    call(server.ma3_undo_change, cue["change_id"])
    assert split.sent("^Copy .* Part 1 ") and not split.sent(r"^Copy Sequence \d+ Cue \S+ At")


# ---- what MA3 writes into other cues ----------------------------------------------------------------------


def test_a_cue_in_front_of_a_tracking_break(console):
    """Cue 3 only has the relative zoom, and the break of cue 4.5 does not cover it. So MA3 writes the old one into cue 3."""
    edit_as_operator(console, 1, what=("Fixture 1", ZOOM + "60"))
    edit_as_operator(console, 3, what=("Fixture 1", RELATIVE))
    console.sequence(1).cue(4.5).breaks = console.add_mask("Filter", 50, "Dimmer", attributes=["Dimmer"])
    before = state(console)
    call(server.ma3_get_cue_values, 2)
    text = "values into cue 3, because there is a tracking break further behind"
    assert "MA3 would also write old values into cue 3" in call(server.ma3_set_cue_values, "1", {"Zoom": 25}, 2, dry_run=True)["warnings"][0]
    r = call(server.ma3_set_cue_values, "1", {"Zoom": 25}, 2)
    after = state(console)
    assert r["cues"][0]["kept_by_break"] == [{"cue": 3, "values": 1}] and text in r["warnings"][0]
    assert look_of(console, 3)[(1, "Zoom")] == 60 and "tracks_into" not in r["cues"][0]
    undo = call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == before
    redo = call(server.ma3_undo_change, undo["change_id"])
    assert state(console) == after
    summaries = [change["summary"] for change in call(server.ma3_get_change_log)["changes"][:3]]
    assert [s.split(":")[0] for s in summaries[:2]] == ["Redid", "Undid"] and summaries[2].startswith("Stored")
    call(server.ma3_undo_change, redo["change_id"])
    assert state(console) == before


def test_a_redo_does_not_bring_back_what_the_undo_wrote(console):
    """
    Cue 4.5 has a tracking break and the relative zoom of spot 1. When cue 4 is deleted, MA3 writes the zoom of
    cue 4 into it. The undo takes that out again, and a redo must not put it back.
    """
    edit_as_operator(console, 4.5, what=("Fixture 1", RELATIVE))
    console.sequence(1).cue(4.5).breaks = console.everything
    before = state(console)
    cue = call(server.ma3_set_cue_values, "1 + 2", {"Zoom": 25}, 4)["cues"][0]
    after = state(console)
    undo = call(server.ma3_undo_change, cue["change_id"])
    assert state(console) == before and undo["taken_back"][0]["cue"] == 4.5
    redo = call(server.ma3_undo_change, undo["change_id"])
    assert state(console) == after
    call(server.ma3_undo_change, redo["change_id"])
    assert state(console) == before


@pytest.mark.parametrize("backup", [True, False])
def test_the_console_damages_a_cue_during_an_undo(two_parts, backup):
    """Then the cue goes back as it was. The old values that MA3 wrote into it stay there."""
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2, cue_only=True)["cues"][0]
    after = state(two_parts)
    two_parts.quirks.remove_damages = True
    undo = call(server.ma3_undo_change, r["change_id"], backup=backup)
    said = " ".join(undo["warnings"])
    if backup:
        assert "MA3 damaged other values of this cue when I took them out, so I put it back as it was" in said
        assert state(two_parts)[3000] == after[3000] and "taken_back" not in undo
    else:
        assert "MA3 damaged other values of cue 3" in said and "there is no copy of the cue. Please look at it" in said
    assert two_parts.cue_values(1, 2)[(1, "ColorRGB_R")] == 100


def test_a_value_that_was_seen_last_stays(console):
    """
    The first cue does not release, and nothing else has a pan value. Then the one of cue 4.5 goes on, although its
    tracking distance has ended, and a new last cue changes nothing about it.
    """
    main = console.sequence(1)
    main._props["releasefirstcue"] = "No"
    main.cue(4.5).part(0).tracking_distance = "4.5"
    play(console, "Goto Sequence 1 Cue 4.5", "Go+ Sequence 1")
    assert console.stage()[console.ui(1, "Pan")] == 10
    call(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 6)
    assert console.stage_changes == [] and look_of(console, 6)[(1, "Pan")] == 10


@pytest.mark.parametrize("distances, last", [
    (("", "3"), (6, 6)), (("Δ+1", "3"), (4.5, 4.5)), (("5", "3"), (5, 5)), (("3", "Δ+1"), (4.5, 4.5)), (("Δ+1", ""), (4.5, 6)),
    (("Δ+2", "3", "Δ+1"), (5.5, 4.5, 4.5)), (("Δ+1", "Δ+2", "3"), (4.5, 5.5, 4.5)), (("3", "3"), (6, 6)),
])
def test_a_tracking_distance_in_front_of_its_own_cue(console, distances, last):
    """Such a part ends with the part of the cue that ends first."""
    for cue in (5, 6):
        edit_as_operator(console, cue)
    for part, distance in enumerate(distances):
        store_part(console, 3.5, part, f"Fixture {part + 1}", ZOOM + "30")
        console.sequence(1).cue(3.5).part(part).tracking_distance = distance
    for cue in (4.5, 5, 6):
        there = [str(part + 1) for part, k in enumerate(last) if k >= cue]
        rows = [row for row in call(server.ma3_get_cue_values, cue, tracked=True)["tracked_values"] if "Zoom" in row["attributes"]]
        assert [row["fixtures"] for row in rows] == {0: [], 1: there, 2: ["1 + 2"], 3: ["1 Thru 3"]}[len(there)]
        assert {f"{fid}" for fid, attribute in look_of(console, cue) if attribute == "Zoom"} == set(there)


# ---- the programmer -------------------------------------------------------------------------------------------


def test_two_ways_to_say_the_same_thing(console):
    """A fixture has either pan and tilt or XYZ. MA3 takes the old kind out of the cue without a word."""
    console.add_fixture(11, "Spot 11", (*SPOT, *XYZ))
    edit_as_operator(console, 3, what=("Fixture 11", 'Attribute "Pan" At Absolute Percent 30'))
    before = state(console)
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_set_cue_values, "11", {"XYZ_X": 60}, 3)
    assert "MA3 took 2 values out of cue 3 (Pan, Tilt)" in " ".join(r["warnings"])
    call(server.ma3_undo_change, r["cues"][0]["change_id"])
    assert state(console) == before
    e = error(server.ma3_set_cue_values, "11", {"XYZ_X": 60, "Pan": 10}, 3)
    assert e.code == "not_applied" and state(console) == before


def test_own_values_that_were_left_in_preview(console):
    """Not from an edit of this server, so only the operator can say whether they may go."""
    for text in ("Preview On", "Fixture 5 At 10", "Preview Off"):
        console.agent.cmd(text)
    call(server.ma3_get_cue_values, 3)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 3)
    assert "ma3_recover(override=True)" in str(e) and console.agent.previewed == {(5, "Dimmer"): 10}
    assert call(server.ma3_recover)["recovered"] is False and console.agent.previewed == {(5, "Dimmer"): 10}
    assert call(server.ma3_recover, override=True)["recovered"] is True and console.agent.previewed == {}
    call(server.ma3_set_cue_values, "1", {"Dimmer": 50}, 3)
