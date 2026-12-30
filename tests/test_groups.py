"""Groups and presets."""

import re

import conftest
import pytest
from area_groups import ARGUMENTS, LOOK, look
from conftest import by_agent, call, change_log, error, in_the_next_frame, play, state

from ma3_mcp import server
from ma3_mcp.errors import MA3Error

RED = [{"fixtures": "1", "values": {"ColorRGB_R": 50}}]


@pytest.fixture
def pools(console, monkeypatch):
    """The stage with what the operator and the agent have on it. Nothing of it may change."""
    monkeypatch.setattr(conftest, "OUTSIDE", conftest.OUTSIDE[:-2] + r"|(Copy|Move|Set) (Group|Preset) .*|(Store|Set) Appearance .*)$")
    return console


def fids(console, no):
    return console._find(f"Group {no}").fids


def links(console, cue=2):
    """What the values of a cue follow."""
    return {v.preset and f"{v.preset._parent.no}.{v.preset.no}" for v in console.sequence(1).cue(cue).part(0).values.values()}


def test_every_tool_has_a_dry_run_that_changes_nothing(console):
    before, cues = look(console), state(console)
    for name, args in ARGUMENTS.items():
        assert call(getattr(server, name), *args, dry_run=True)["dry_run"] is True, name
        assert (look(console), state(console)) == (before, cues), name
    assert console.sent("Store|Set|Delete|Copy|Move") == [] and change_log(console) == []


# ---- groups -----------------------------------------------------------------------------


def test_a_new_group_keeps_the_order(pools, stage):
    r = call(server.ma3_store_group, "5", "7 + 3 + 10 Thru 8 + 1", "Odd")
    assert (r["action"], r["group"], r["name"], r["fixture_count"]) == ("create", 5, "Odd", 6)
    assert r["in_order"] == "7 + 3 + 10 Thru 8 + 1" and fids(stage, 5) == [7, 3, 10, 9, 8, 1]
    # Such a text can be given back, and it is the same group.
    assert call(server.ma3_store_group, "6", r["in_order"])["in_order"] == r["in_order"]


@pytest.mark.parametrize("mode, fixtures, expected", [
    ("merge", "3 + 101", [102, 103, 104, 3, 101]),  # what is in it already moves to the end, as MA3 does it
    ("overwrite", "3 + 1", [3, 1]),
    ("remove", "102 + 101", [103, 104]),
])
def test_a_group_is_changed_and_comes_back(pools, stage, mode, fixtures, expected):
    before = look(stage)
    r = call(server.ma3_store_group, "PARs", fixtures, mode=mode, override=True)
    assert (r["action"], fids(stage, 2), r["name"]) == (mode, expected, "PARs")
    after = look(stage)
    undone = call(server.ma3_undo_change, r["change_id"])
    assert look(stage) == before
    call(server.ma3_undo_change, undone["change_id"])  # and forth again
    assert look(stage) == after


def test_a_group_is_not_changed_by_accident(console):
    call(server.ma3_store_group, "6", "3")
    before, changes = look(console), len(change_log(console))
    e = error(server.ma3_store_group, "1", "3")
    assert e.code == "occupied" and '"Spots" with 10 fixtures' in str(e)
    assert error(server.ma3_store_group, "2", "101 Thru 104", mode="remove", override=True).code == "bad_argument"
    assert error(server.ma3_store_group, "2", "5", mode="remove", override=True).code == "nothing_applied"
    assert error(server.ma3_store_group, "5", "5", mode="remove").code == "not_found"
    assert look(console) == before and len(change_log(console)) == changes and console._find("Group 9001") is None


@pytest.mark.usefixtures("careful")
def test_a_group_master_and_a_recipe_on_stage(console):
    console._find("Group 2")._props["mode"] = "Positive"
    assert "group master" in str(error(server.ma3_store_group, "2", "5", override=True))
    console.add_recipe(1, 4.5, 1, "4.1")
    r = call(server.ma3_store_group, "1", "1 Thru 3", mode="remove", override=True, dry_run=True)
    assert r["used_in"] == [{"sequence": 1, "sequence_name": "Main", "in_cues": "4.5", "by_recipe": True}] and "live_effect" not in r
    play(console, "Goto Sequence 1 Cue 4.5")
    before = look(console)
    e = error(server.ma3_store_group, "1", "1 Thru 3", mode="remove", override=True)
    assert e.code == "would_change_stage" and "Sequence 1 is running in cue 4.5" in str(e)
    assert look(console) == before and by_agent(console) == []
    call(server.ma3_store_group, "1", "1 Thru 3", mode="remove", override=True, allow_live=True)


# ---- presets ----------------------------------------------------------------------------


@pytest.mark.parametrize("scope", ["Selective", "Global", "Universal"])
def test_a_new_preset(pools, stage, scope):
    before = look(stage)
    r = call(server.ma3_store_preset, "4.12", LOOK, "Night", scope=scope)
    assert (r["action"], r["preset"], r["name"], r["scope"]) == ("create", "4.12", "Night", scope)
    assert r["values"] == (9 if scope == "Selective" else 3)
    who = "1 Thru 3" if scope == "Selective" else "1"
    assert r["values_stored"] == [{"fixtures": who, "attributes": {"ColorRGB_R": 10, "ColorRGB_G": 20, "ColorRGB_B": 30}}]
    assert r.get("values_are") == {"Global": "3 for all fixtures of its type", "Universal": "3 for all fixtures"}.get(scope)
    call(server.ma3_undo_change, r["change_id"])
    assert look(stage) == before
    assert stage._find("Preset 4.9001").name == "MCP Backup 4-12 Night"


def test_values_that_a_preset_cannot_hold(console):
    different = [*RED, {"fixtures": "2", "values": {"ColorRGB_R": 60}}]
    assert "different ones for ColorRGB_R" in str(error(server.ma3_store_preset, "4.12", different, scope="Universal"))
    # The pool is universal, but MA3 would keep one of the values without a word.
    assert call(server.ma3_store_preset, "4.12", different)["scope"] == "Selective"
    # And it would store an empty preset for these.
    e = error(server.ma3_store_preset, "4.13", [{"fixtures": "1", "values": {"Dimmer": 50}}])
    assert e.code == "bad_argument" and "does not take Dimmer" in str(e) and console._find("Preset 4.13") is None
    r = call(server.ma3_store_preset, "4.13", [{"fixtures": "1", "values": {"Dimmer": 50, "ColorRGB_R": 50}}])
    assert r["not_stored"] == ["Dimmer"] and r["values"] == 1
    assert call(server.ma3_store_preset, "21.13", [{"fixtures": "1", "values": {"Dimmer": 50, "ColorRGB_R": 50}}])["values"] == 2


def test_every_cue_follows_a_changed_preset(pools, stage):
    before, cues = look(stage), state(stage)
    asked = call(server.ma3_store_preset, "Red", LOOK, override=True, dry_run=True)
    assert asked["used_in"] == [{"sequence": 1, "sequence_name": "Main", "in_cues": "2"}]
    r = call(server.ma3_store_preset, "Red", LOOK, override=True)
    assert r["used_in"] == asked["used_in"] and r["backup"] == "4.9001" and state(stage) != cues
    after = state(stage)
    undone = call(server.ma3_undo_change, r["change_id"])
    assert (look(stage), state(stage)) == (before, cues) and links(stage) == {"4.1"}
    call(server.ma3_undo_change, undone["change_id"])
    assert state(stage) == after


def test_cues_that_would_not_follow_another_scope(console):
    """A cue that is linked to a selective value keeps it when the preset gets a universal one."""
    call(server.ma3_store_preset, "4.12", LOOK, scope="Selective")
    call(server.ma3_store_preset, "4.13", RED, scope="Universal")
    assert call(server.ma3_store_preset, "4.12", RED, scope="Global", override=True)["scope"] == "Global"  # nobody uses it
    call(server.ma3_store_preset, "4.12", LOOK, scope="Selective", override=True)
    call(server.ma3_apply_preset_to_cue, "4.12", "1 Thru 3", 20)
    before = look(console), state(console), len(change_log(console))
    for scope in ("Global", "Universal"):
        assert error(server.ma3_store_preset, "4.12", LOOK, scope=scope, override=True).code == "scope"
    assert error(server.ma3_copy_object, "preset", "4.13", "4.12", override=True).code == "scope"
    assert (look(console), state(console), len(change_log(console))) == before
    assert "warnings" not in call(server.ma3_store_preset, "4.12", RED, override=True)


def test_an_undo_tells_that_a_cue_does_not_follow(console):
    call(server.ma3_store_preset, "4.12", LOOK, scope="Universal")
    change = call(server.ma3_store_preset, "4.12", [{"fixtures": "1 Thru 3", "values": {"ColorRGB_R": 90}}], scope="Selective", override=True)
    call(server.ma3_apply_preset_to_cue, "4.12", "1 Thru 3", 20)
    assert "does not follow" in call(server.ma3_undo_change, change["change_id"])["warnings"][0]


def test_values_are_taken_out_of_a_preset(console):
    before = look(console)
    r = call(server.ma3_store_preset, "21.1", [{"fixtures": "1", "values": {"Zoom": 0}}], mode="remove", override=True)
    assert r["values"] == 5
    call(server.ma3_undo_change, r["change_id"])
    assert look(console) == before


@pytest.mark.usefixtures("careful")
def test_a_preset_on_stage_is_not_changed(console):
    play(console, "Goto Sequence 1 Cue 2")
    before = look(console), state(console)
    e = error(server.ma3_store_preset, "4.1", LOOK, override=True)
    assert e.code == "would_change_stage" and "Sequence 1 is running in cue 2" in str(e)
    assert error(server.ma3_copy_object, "preset", "4.2", "4.1", override=True).code == "would_change_stage"
    assert (look(console), state(console)) == before and by_agent(console) == []
    r = call(server.ma3_store_preset, "4.1", LOOK, override=True, allow_live=True)
    assert error(server.ma3_undo_change, r["change_id"]).code == "would_change_stage"
    call(server.ma3_undo_change, r["change_id"], allow_live=True)
    assert (look(console), state(console)) == before


@pytest.mark.usefixtures("careful")
def test_a_preset_in_a_programmer_is_not_changed(console):
    console.operator.cmd("Fixture 1 At Preset 4.2")
    e = error(server.ma3_store_preset, "4.2", LOOK, override=True)
    assert e.code == "would_change_stage" and "programmer of LD holds values from Preset 4.2" in str(e)


@pytest.mark.usefixtures("careful")
def test_the_operator_starts_the_cue_while_a_preset_is_prepared(console):
    before = look(console)
    in_the_next_frame(console, "^Preview On", lambda: console.operator.cmd("Goto Sequence 1 Cue 2"))
    assert error(server.ma3_store_preset, "4.1", LOOK, override=True).code == "would_change_stage"
    assert look(console) == before


# ---- name, color, copy, delete ------------------------------------------------------------


@pytest.mark.parametrize("kind, ref", [("group", "1"), ("preset", "4.1")])
def test_a_name_and_a_color(pools, stage, kind, ref):
    before = look(stage)[:-2]
    r = call(server.ma3_label_object, kind, ref, "Movers", "#ff8000")
    assert (r["name"], r["appearance"]) == ("Movers", "MCP #FF8000")
    assert call(server.ma3_label_object, kind, ref, color="Warm")["appearance"] == "Warm"
    assert call(server.ma3_label_object, kind, ref, color="#FF8000")["appearance"] == "MCP #FF8000"
    assert len(stage.sent("Store Appearance")) == 1  # the same color again takes the same one
    assert "appearance" not in call(server.ma3_label_object, kind, ref, color="none")
    call(server.ma3_undo_change, r["change_id"], override=True)
    assert look(stage)[:len(before)] == before


def test_a_name_that_is_taken(console):
    r = call(server.ma3_label_object, "group", "2", "Spots")
    assert r["name"] == "Spots#2" and "MA3 made it" in r["warnings"][0]


def test_undo_of_a_label_after_somebody_changed_it(console):
    change = call(server.ma3_label_object, "group", "1", "Movers")["change_id"]
    console.operator.cmd('Set Group 1 Property "Name" "Mine"')
    e = error(server.ma3_undo_change, change)
    assert e.code == "changed" and "its name was changed" in str(e) and console._find("Group 1").name == "Mine"
    call(server.ma3_undo_change, change, override=True)
    assert console._find("Group 1").name == "Spots"


def test_a_copy(pools, stage):
    before = look(stage)
    r = call(server.ma3_copy_object, "preset", "4.1", "21.5", "Rot")
    assert (r["action"], r["name"], r["values"]) == ("create", "Rot", 3) and links(stage) == {"4.1"}
    assert "from 21 on" in str(error(server.ma3_copy_object, "preset", "4.1", "1.5"))
    assert error(server.ma3_copy_object, "group", "1", "2").code == "occupied"
    over = call(server.ma3_copy_object, "group", "1", "2", override=True)
    assert over["action"] == "overwrite" and fids(stage, 2) == fids(stage, 1)
    call(server.ma3_undo_change, over["change_id"])
    call(server.ma3_undo_change, r["change_id"])
    assert look(stage) == before


def test_a_deleted_preset_comes_back_with_its_links(pools, stage):
    before, cues = look(stage), state(stage)
    e = error(server.ma3_delete_object, "preset", "4.1")
    assert e.code == "in_use" and "cue 2 of sequence 1" in str(e) and look(stage) == before
    r = call(server.ma3_delete_object, "preset", "4.1", override=True)
    assert r["moved_to"] == "4.9001" and stage._find("Preset 4.1") is None and links(stage) == {"4.9001"}
    assert error(server.ma3_store_preset, "4.9001", LOOK, override=True).code == "backup"
    undone = call(server.ma3_undo_change, r["change_id"])
    assert (look(stage), state(stage)) == (before, cues) and links(stage) == {"4.1"}
    call(server.ma3_undo_change, undone["change_id"], override=True)
    assert stage._find("Preset 4.1") is None and links(stage) != {None}


def test_a_group_of_a_recipe_is_deleted(console):
    console.add_recipe(1, 4.5, 1, "4.1")
    cues = state(console)
    assert "(recipe)" in str(error(server.ma3_delete_object, "group", "1"))
    r = call(server.ma3_delete_object, "group", "1", override=True)
    assert state(console) == cues  # the recipe follows the group to the other place
    call(server.ma3_undo_change, r["change_id"])
    assert state(console) == cues and console._find("Group 1").name == "Spots"


def test_a_deleted_group_cannot_come_back(console):
    change = call(server.ma3_delete_object, "group", "40")["change_id"]
    console.operator.cmd("Store Group 40 /NoConfirmation")
    assert error(server.ma3_undo_change, change, override=True).code == "cannot_undo"
    console.operator.cmd("Delete Group 40 /NoConfirmation")
    console.operator.cmd("Delete Group 9001 /NoConfirmation")
    e = error(server.ma3_undo_change, change, override=True)
    assert e.code == "cannot_undo" and "backup Group 9001 does not exist" in str(e)


def test_undo_after_somebody_changed_the_content(console):
    change = call(server.ma3_store_preset, "4.1", LOOK, override=True)["change_id"]
    console.update_preset("4.1", {"ColorRGB_R": 1, "ColorRGB_G": 2, "ColorRGB_B": 3})
    now = look(console)
    assert error(server.ma3_undo_change, change).code == "changed" and look(console) == now
    call(server.ma3_undo_change, change, override=True)
    assert console._find("Preset 4.1").gives(next(iter(console._find("Preset 4.1").rows()))).level == 100


@pytest.mark.usefixtures("careful")
def test_a_recipe_that_shows_nothing_now_counts_on_stage(console):
    """It is cooked again, and what is new in it tracks into the running cue."""
    console.add_recipe(1, 1, 2, "4.1")
    play(console, "Goto Sequence 1 Cue 3")
    before = look(console)
    for tool, args in ((server.ma3_store_group, ("2", "5")), (server.ma3_store_preset, ("4.1", LOOK))):
        e = error(tool, *args, override=True)
        assert e.code == "would_change_stage" and "recipe in cue 1" in str(e) and look(console) == before
    play(console, "Goto Sequence 5 Cue 1")
    play(console, "Off Sequence 1")
    call(server.ma3_store_group, "2", "5", override=True)  # the recipe is in another sequence


def test_undo_of_an_interrupted_change(console, impatient):
    before = look(console)
    console.after("^Store Preset", console.kill)
    assert error(server.ma3_store_preset, "4.1", LOOK, override=True).ran == "unknown"
    console.wait(lambda: not console.calls)
    console.call()
    change = call(server.ma3_get_change_log)["changes"][0]["id"]
    assert error(server.ma3_undo_change, change).code == "interrupted"
    call(server.ma3_undo_change, change, override=True)
    assert look(console) == before


def test_an_undo_keeps_a_newer_note(console):
    change = call(server.ma3_store_preset, "4.1", LOOK, override=True)["change_id"]
    console._find("Preset 4.1")._props["note"] = "ask Kim first"
    call(server.ma3_undo_change, change)
    assert console._find("Preset 4.1")._props["note"] == "ask Kim first"


def test_the_backup_of_a_sequence_is_no_user(pools):
    with pools.lock:
        pools.sequence(5).cue(1).part(0).values = dict(pools.sequence(1).cue(2).part(0).values)
        for cue in pools.sequence(1).cues:
            for ui in list(cue.part(0).values):
                if cue.part(0).values[ui].preset is pools._find("Preset 4.1"):
                    cue.part(0).values.pop(ui)
    change = call(server.ma3_delete_sequence, 5, override=True)["change_id"]
    r = call(server.ma3_delete_object, "preset", "4.1")
    assert "used_in" not in r and "only be undone after" in str(r["warnings"])
    assert "undo that first" in str(error(server.ma3_undo_change, change))
    call(server.ma3_undo_change, r["change_id"])
    call(server.ma3_undo_change, change)
    assert pools.sequence(5)


# ---- what is refused --------------------------------------------------------------------


@pytest.mark.parametrize("ref, kind, tools", [
    ("Group 1", "group", [(server.ma3_store_group, "1", "5")]),
    ("Preset 4.1", "preset", [(server.ma3_store_preset, "4.1", LOOK)]),
])
def test_locked(console, ref, kind, tools):
    console._find(ref)._locked = True
    before = look(console)
    no = ref.split(" ")[1]
    for tool, *args in [*tools, (server.ma3_delete_object, kind, no), (server.ma3_copy_object, kind, "4.2" if kind == "preset" else "2", no)]:
        assert error(tool, *args, override=True).code == "locked_object"
    assert error(server.ma3_label_object, kind, no, "New").code == "locked_object"
    assert look(console) == before


@pytest.mark.parametrize("tool, args, code", [
    (server.ma3_store_group, ("0", "1"), "bad_argument"),
    (server.ma3_store_group, ("Nobody", "1"), "not_found"),
    (server.ma3_store_group, ('5" /Overwrite', "1"), "not_found"),
    (server.ma3_store_group, ("5", "999"), "not_found"),
    (server.ma3_store_group, ("5", ""), "bad_argument"),
    (server.ma3_store_preset, ("99.1", LOOK), "not_found"),
    (server.ma3_store_preset, ("4.0", LOOK), "bad_argument"),
    (server.ma3_store_preset, ("4.12", []), "bad_argument"),
    (server.ma3_store_preset, ("4.12", [{"fixtures": "1", "values": {"Wrong": 1}}]), "not_found"),
    (server.ma3_label_object, ("group", "1"), "bad_argument"),
    (server.ma3_label_object, ("group", "1", "", "#12"), "not_found"),
    (server.ma3_label_object, ("cue", "1", "A"), "bad_argument"),
    (server.ma3_copy_object, ("group", "1", "1"), "bad_argument"),
    (server.ma3_copy_object, ("group", "77", "5"), "not_found"),
    (server.ma3_delete_object, ("preset", "4.77"), "not_found"),
])
def test_bad_arguments(console, tool, args, code):
    before = look(console)
    with pytest.raises(MA3Error) as e:
        tool(*args)
    assert e.value.code == code, str(e.value)
    assert look(console) == before and change_log(console) == []


def test_a_name_with_quotes(console):
    """No text of an agent gets into a command unchecked."""
    call(server.ma3_store_group, "5", "1", 'A" "B')
    assert all(re.fullmatch(r'Set Group 5 Property "Name" "[^"]*"', text) for text in console.sent("Set Group"))
