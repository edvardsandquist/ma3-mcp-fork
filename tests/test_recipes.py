"""Recipe lines in cues, phaser presets and MAtricks."""

import pytest
from area_recipes import cooked, lines, show
from conftest import call, change_log, error, look_of, play, state
from fake_ma3 import Value

from ma3_mcp import server


@pytest.fixture
def recipes(console):
    """Cue 5 has two recipe lines: Wave with a phase from 0 to 360, and Blue. MAtricks 5 has two wings."""
    with console.lock:
        show(console)
    return console


def snapshot(console):
    return state(console), lines(console, 1, 5), cooked(console, 1, 5)


# ---- reading --------------------------------------------------------------------------


def test_the_lines_of_a_cue(recipes):
    r = call(server.ma3_get_recipes, 5)
    assert r["cue"] == 5 and len(r["parts"]) == 1
    part = r["parts"][0]
    assert (part["cooked_values"], part["other_values"]) == (40, 0)
    first, second = part["lines"]
    assert (first["line"], first["group"], first["preset"], first["enabled"]) == (1, "1 Spots", "21.2 Wave", True)
    assert first["settings"] == {"PhaseFromX": 0, "PhaseToX": 360}
    assert second["preset"] == "4.2 Blue" and "settings" not in second


def test_a_cue_without_recipes(console):
    part = call(server.ma3_get_recipes, 1)["parts"][0]
    assert part["lines"] == [] and part["other_values"] == 10


def test_reading_the_recipes_counts_as_reading_the_cue(recipes):
    call(server.ma3_get_recipes, 5)
    assert call(server.ma3_set_recipe, 5, line=1, wings=2)["change_id"]
    # Values that were stored by hand are not in the answer, so the cue still has to be read.
    call(server.ma3_get_recipes, 1)
    assert error(server.ma3_set_recipe, 1, "Spots", "21.2").code == "not_read"


def test_what_a_line_has_from_its_matricks_is_not_its_own(recipes):
    r = call(server.ma3_set_recipe, 5, line=2, matricks="Mirror", override=True)
    assert r["recipe"]["matricks"] == "5 Mirror" and "settings" not in r["recipe"]


def test_matricks(recipes):
    assert call(server.ma3_list_matricks) == {"matricks": [{"no": 5, "name": "Mirror", "settings": {"XWings": 2}}], "total_count": 1}


def test_what_to_read_has_to_be_clear(console):
    assert error(server.ma3_get_recipes).code == "bad_argument"
    assert error(server.ma3_get_recipes, 1, preset="4.1").code == "bad_argument"


# ---- adding and changing ------------------------------------------------------------------


def test_a_wave_from_the_center_in_a_new_cue(recipes, stage):
    r = call(server.ma3_set_recipe, 20, "Spots", "21.2", phase=[360, 0], wings=2, speed=15)
    assert lines(recipes, 1, 20) == [(1, "Wave", None, True, {"PhaseFromX": 360, "PhaseToX": 0, "XWings": 2, "SpeedFromX": 15})]
    values = cooked(recipes, 1, 20)
    assert len(values) == 10 == r["values_changed"]
    assert {v[0] for v in values.values()} == {(0, 100)} and {v[2] for v in values.values()} == {0.25}
    assert [values[f, "Dimmer"][1] for f in range(1, 11)] == [0, 288, 216, 144, 72, 72, 144, 216, 288, 0], "a higher phase is later"
    assert r["recipe"]["settings"] == {"PhaseFromX": 360, "PhaseToX": 0, "XWings": 2, "SpeedFromX": 15}
    assert r["line"] == 1 and "warnings" not in r


def test_a_line_is_added_behind_the_others(recipes, stage):
    r = call(server.ma3_set_recipe, 5, "PARs", "1.1", override=True)
    assert r["line"] == 3 and [h[1] for h in lines(recipes, 1, 5)] == ["Wave", "Blue", "Half"]
    assert cooked(recipes, 1, 5)[101, "Dimmer"][0] == 50


def test_the_programmer_of_the_agent_does_not_get_into_the_line(recipes):
    call(server.ma3_select, "7")
    call(server.ma3_set_attribute, "Zoom", 40)
    call(server.ma3_set_recipe, 20, "PARs", "1.1")
    line = recipes.sequence(1).cue(20).part(0)._kids[0]
    assert not line.internal and (7, "Zoom") in recipes.agent.live


def test_change_and_clear_fields(recipes, stage):
    r = call(server.ma3_set_recipe, 5, line=1, phase="none", delay=[0, 2], more={"XShift": -1, "XInv": True}, override=True)
    assert lines(recipes, 1, 5)[0][4] == {"DelayFromX": 0, "DelayToX": 2, "XShift": -1, "XInv": True}
    assert r["recipe"]["settings"] == {"DelayFromX": 0, "DelayToX": 2, "XShift": -1, "XInv": True}
    call(server.ma3_set_recipe, 5, line=1, more={"XInv": False, "XShift": "none"}, override=True)
    assert lines(recipes, 1, 5)[0][4] == {"DelayFromX": 0, "DelayToX": 2}


def test_another_preset_and_group(recipes, stage):
    call(server.ma3_set_recipe, 5, "2", "1.1", line=1, override=True)
    values = cooked(recipes, 1, 5)
    assert (1, "Dimmer") not in values and values[104, "Dimmer"][0] == 50 and values[1, "ColorRGB_B"][0] == 100


def test_switch_a_line_off_and_on(recipes, stage):
    r = call(server.ma3_set_recipe, 5, line=2, enabled=False, override=True)
    assert r["recipe"]["enabled"] is False and len(cooked(recipes, 1, 5)) == 10
    call(server.ma3_set_recipe, 5, line=2, enabled=True, override=True)
    assert len(cooked(recipes, 1, 5)) == 40


def test_take_the_matricks_off(recipes):
    call(server.ma3_set_recipe, 5, line=1, matricks="5", override=True)
    assert lines(recipes, 1, 5)[0][2] == 5
    call(server.ma3_set_recipe, 5, line=1, matricks="none", override=True)
    assert lines(recipes, 1, 5)[0][2] is None


def test_a_line_in_a_new_part(recipes, stage):
    call(server.ma3_set_recipe, 5, "Spots", "1.1", part=1, override=True)
    assert len(cooked(recipes, 1, 5, 1)) == 10
    assert (1, "Dimmer") not in cooked(recipes, 1, 5), "the part behind takes the values over"
    call(server.ma3_delete_recipe, 5, 1, part=1, override=True)
    assert len(cooked(recipes, 1, 5)) == 40, "they come back"


def test_values_by_hand_make_room_for_a_new_line(recipes, stage):
    before = state(recipes)
    r = call(server.ma3_set_recipe, 1, "Spots", "1.1", override=True)
    assert set(cooked(recipes, 1, 1).values()) == {(50, None, None)} and "10 values that were stored" in r["warnings"][0]
    call(server.ma3_undo_change, r["change_id"])
    assert state(recipes) == before


def test_values_by_hand_over_a_line_stay_when_a_setting_changes(recipes, stage):
    recipes.sequence(1).cue(5).part(0).values[recipes.ui(1, "Dimmer")] = Value(33.0, active=False)
    r = call(server.ma3_set_recipe, 5, line=1, wings=2, override=True)
    assert "warnings" not in r and recipes.cue_values(1, 5)[1, "Dimmer"] == 33


def test_later_cues_are_named(recipes):
    r = call(server.ma3_set_recipe, 2, "Spots", "2.1", override=True)
    assert r["tracks_into"]["from_cue"] == 3


def test_nothing_else_of_the_cue_changes(recipes, stage):
    before = state(recipes)[2000]
    call(server.ma3_set_recipe, 2, "Spots", "2.1", override=True)
    after = state(recipes)[2000]
    assert after[:5] == before[:5]
    assert before[5][0][1:4] == after[5][0][1:4] and before[5][0][4].items() <= after[5][0][4].items()


def test_no_draft_is_left(recipes):
    call(server.ma3_set_recipe, 5, line=1, wings=2, override=True)
    assert len(recipes.sequence(9900).cues) == 2, "the first cue of the sequence, and the backup"


def test_delete(recipes, stage):
    r = call(server.ma3_delete_recipe, 5, 1, override=True)
    assert (r["deleted_line"], r["lines_left"]) == (1, 1)
    assert [h[1] for h in lines(recipes, 1, 5)] == ["Blue"] and len(cooked(recipes, 1, 5)) == 30


# ---- what stops it ---------------------------------------------------------------------------


def test_dry_run_changes_nothing(recipes, stage):
    before = snapshot(recipes)
    for r in (call(server.ma3_set_recipe, 5, "PARs", "1.1", dry_run=True), call(server.ma3_delete_recipe, 5, 1, dry_run=True)):
        assert r["dry_run"] is True and r["does"] and "read" in r["would_stop"]
    assert call(server.ma3_set_recipe, 30, "PARs", "1.1", dry_run=True)["exists"] is False
    assert snapshot(recipes) == before and not recipes.sent("^(Store|Set|Delete|Assign|Copy)")


def test_a_cue_that_was_not_read(recipes):
    before = snapshot(recipes)
    assert error(server.ma3_set_recipe, 5, "PARs", "1.1").code == "not_read"
    call(server.ma3_get_cue_values, 5)
    recipes.operator.cmd('Set Sequence 1 Cue 5 Part 0.1 Property "XWings" "3"')
    assert error(server.ma3_set_recipe, 5, "PARs", "1.1").code == "changed"
    assert error(server.ma3_delete_recipe, 5, 1).code == "changed"
    assert snapshot(recipes)[0] == before[0]


@pytest.mark.usefixtures("careful")
def test_a_running_cue(recipes):
    play(recipes, "Goto Sequence 1 Cue 5")
    before = snapshot(recipes)
    e = error(server.ma3_set_recipe, 5, line=2, preset="4.1", override=True)
    assert e.ran == "no" and snapshot(recipes) == before
    assert call(server.ma3_set_recipe, 5, line=2, preset="4.1", override=True, allow_live=True)["change_id"]


def test_a_preset_that_does_not_fit(recipes, stage):
    before = snapshot(recipes)
    e = error(server.ma3_set_recipe, 5, "PARs", "4.1", override=True)
    assert e.code == "nothing_applied" and e.ran == "no"
    assert snapshot(recipes) == before
    assert error(server.ma3_set_recipe, 20, "PARs", "4.1").code == "nothing_applied"
    assert recipes.sequence(1).cue(20) is None


def test_somebody_changes_the_cue_in_between(recipes):
    recipes.after("^Cook", lambda: recipes.operator.cmd('Set Sequence 1 Cue 5 Part 0.1 Property "XWings" "3"'))
    e = error(server.ma3_set_recipe, 5, line=2, preset="4.1", override=True)
    assert e.code == "changed" and e.ran == "no"
    assert [h[1] for h in lines(recipes, 1, 5)] == ["Wave", "Blue"]


def test_a_locked_sequence(recipes):
    recipes.sequence(1)._locked = True
    before = snapshot(recipes)
    assert error(server.ma3_set_recipe, 5, "PARs", "1.1", override=True).ran == "no"
    assert error(server.ma3_delete_recipe, 5, 1, override=True).ran == "no"
    assert snapshot(recipes) == before


@pytest.mark.parametrize("arguments, code", [
    ({"group": "Spots"}, "bad_argument"),
    ({"line": 1}, "bad_argument"),
    ({"line": 7, "wings": 2}, "not_found"),
    ({"group": "Nobody", "preset": "4.1"}, "not_found"),
    ({"group": "Spots", "preset": "4.99"}, "not_found"),
    ({"line": 1, "matricks": "77"}, "not_found"),
    ({"line": 1, "wings": 2.5}, "bad_argument"),
    ({"line": 1, "phase": [0, 90, 180]}, "bad_argument"),
    ({"line": 1, "speed": -1}, "bad_argument"),
    ({"line": 1, "phase": float("inf")}, "bad_argument"),
    ({"line": 1, "more": {"Selection": "Group 2"}}, "bad_argument"),
    ({"line": 1, "more": {"PhaserTransform": 'x" "y'}}, "bad_argument"),
])
def test_bad_arguments(recipes, arguments, code):
    before = snapshot(recipes)
    e = error(server.ma3_set_recipe, 5, override=True, **arguments)
    assert e.code == code and e.ran == "no" and snapshot(recipes) == before


# ---- undo ------------------------------------------------------------------------------------


def test_undo_and_redo(recipes, stage):
    before = snapshot(recipes)
    changes = [
        lambda: call(server.ma3_set_recipe, 5, line=1, phase=[0, 180], wings=2, override=True),
        lambda: call(server.ma3_set_recipe, 5, "PARs", "1.1", override=True),
        lambda: call(server.ma3_delete_recipe, 5, 2, override=True),
        lambda: call(server.ma3_set_recipe, 5, "Spots", "1.1", part=1, override=True),
    ]
    for change in changes:
        done, after = change(), snapshot(recipes)
        assert after != before
        undone = call(server.ma3_undo_change, done["change_id"])
        assert snapshot(recipes) == before
        again = call(server.ma3_undo_change, undone["change_id"])
        assert snapshot(recipes) == after
        call(server.ma3_undo_change, again["change_id"])
        assert snapshot(recipes) == before


def test_undo_of_a_new_cue(recipes, stage):
    before = state(recipes)
    done = call(server.ma3_set_recipe, 20, "Spots", "21.2")
    call(server.ma3_undo_change, done["change_id"])
    assert state(recipes) == before


def test_undo_stops_when_the_recipe_was_changed_since_then(recipes):
    done = call(server.ma3_set_recipe, 5, line=1, wings=2, override=True)
    recipes.operator.cmd('Set Sequence 1 Cue 5 Part 0.1 Property "PhaseToX" "90"')
    now = snapshot(recipes)
    assert call(server.ma3_undo_change, done["change_id"], dry_run=True)["would_stop"]
    assert error(server.ma3_undo_change, done["change_id"]).code == "changed" and snapshot(recipes) == now
    call(server.ma3_undo_change, done["change_id"], override=True)
    assert lines(recipes, 1, 5)[0][4] == {"PhaseFromX": 0, "PhaseToX": 360}


def test_the_undo_of_another_edit_keeps_the_recipes(recipes):
    before = snapshot(recipes)
    done = call(server.ma3_set_cue_values, "1", {"Zoom": 20}, 5, override=True)
    call(server.ma3_undo_change, done["change_id"] if "change_id" in done else done["cues"][0]["change_id"])
    assert snapshot(recipes) == before


# ---- phasers ----------------------------------------------------------------------------------


def presets(console, pool=21):
    """{number: (name, {attribute: levels}, {attribute: speed, phase and so on})}"""
    return {q.no: (q.name, {console.attribute(ui): v.shown for ui, (v, _) in q.rows().items()}, {console.attribute(ui): v.more for ui, (v, _) in q.rows().items()})
            for p in console.pool.PresetPools._kids if p.no == pool for q in p._kids}


def test_a_phaser(recipes, stage):
    r = call(server.ma3_store_phaser, "21.40", {"Pan": [-10, 10], "Tilt": [-10, 10]}, 15, "Slow circle", True, {"Tilt": 90}, transition=[100, 50])
    assert (r["preset"], r["name"], r["attributes"]) == ("21.40", "Slow circle", 2)
    name, values, more = presets(recipes)[40]
    assert name == "Slow circle" and values == {"Pan relative": (-10, 10), "Tilt relative": (-10, 10)}
    assert (more["Pan relative"]["speed"], more["Pan relative"]["phase"], more["Tilt relative"]["phase"]) == (0.25, 0, 90)
    assert [s["trans"] for s in more["Pan relative"]["steps"]] == [100, 50]


def test_a_phaser_in_a_recipe(recipes, stage):
    call(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 80]}, 30, "Pulse")
    call(server.ma3_set_recipe, 20, "PARs", "Pulse", phase=[0, 360])
    assert cooked(recipes, 1, 20) == {(101 + i, "Dimmer"): ((0, 80), i * 90, 0.5) for i in range(4)}


def test_a_phaser_never_overwrites(recipes):
    before = presets(recipes)
    assert error(server.ma3_store_phaser, "21.2", {"Dimmer": [0, 100]}).code == "exists"
    assert call(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 100]}, dry_run=True)["dry_run"] is True
    assert presets(recipes) == before


@pytest.mark.parametrize("arguments, code", [
    ({"preset": "21"}, "bad_argument"),
    ({"preset": "77.1"}, "not_found"),
    ({"steps": {}}, "bad_argument"),
    ({"steps": {"Dimmer": [50]}}, "bad_argument"),
    ({"steps": {"Dimmer": [0, 101]}}, "bad_argument"),
    ({"steps": {"Dimmer": [-1, 100]}}, "bad_argument"),
    ({"steps": {"Nothing": [0, 100]}}, "not_found"),
    ({"speed": -5}, "bad_argument"),
    ({"width": [10, 20, 30]}, "bad_argument"),
    ({"phase": {"Pan": 90}}, "bad_argument"),
])
def test_bad_arguments_for_a_phaser(recipes, arguments, code):
    before = presets(recipes)
    e = error(server.ma3_store_phaser, **{"preset": "21.40", "steps": {"Dimmer": [0, 100]}} | arguments)
    assert e.code == code and e.ran == "no" and presets(recipes) == before


def test_undo_and_redo_of_a_phaser(recipes, stage):
    before = presets(recipes)
    done = call(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 100]}, 30, "Pulse")
    after = presets(recipes)
    undone = call(server.ma3_undo_change, done["change_id"])
    kept = presets(recipes)
    assert kept.pop(9001)[0] == "MCP Backup 21-40 Pulse" and kept == before
    call(server.ma3_undo_change, undone["change_id"])
    assert presets(recipes) == after


def test_undo_of_a_phaser_that_was_changed_or_is_used(recipes):
    done = call(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 100]}, 30, "Pulse")
    call(server.ma3_set_recipe, 20, "PARs", "21.40")
    e = error(server.ma3_undo_change, done["change_id"])
    assert e.code == "changed" and "cue 20 of sequence 1 (recipe)" in e.message
    call(server.ma3_set_recipe, 20, line=1, wings=2, override=True)
    plan = call(server.ma3_undo_change, done["change_id"], dry_run=True)
    assert "only be undone after" in str(plan["warnings"]) and "cue 20" in plan["would_stop"] and 40 in presets(recipes)
    recipes.update_preset("21.40", {"Dimmer": 30})
    assert "holds something else" in str(error(server.ma3_undo_change, done["change_id"]))


def test_undo_of_a_phaser_keeps_it_for_what_uses_it(recipes):
    """Also for a recipe in a preset, and for a running cue."""
    from area_recipes import make_classes
    done = call(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 100]}, 30, "Pulse")
    call(server.ma3_set_recipe, 20, "PARs", "21.40")
    with recipes.lock:
        blue = recipes._find("Preset 4.1")
        line = make_classes()[1](recipes, blue)
        line.selection, line.values = recipes._find("Group 2"), recipes._find("Preset 21.40")
        blue._kids.append(line)
    play(recipes, "Goto Sequence 1 Cue 20")
    look = cooked(recipes, 1, 20)
    assert "a recipe in preset 4.1" in str(error(server.ma3_undo_change, done["change_id"]))
    undone = call(server.ma3_undo_change, done["change_id"], override=True)
    assert 40 not in presets(recipes) and look and cooked(recipes, 1, 20) == look
    call(server.ma3_undo_change, undone["change_id"])
    assert line.values is recipes._find("Preset 21.40") and cooked(recipes, 1, 20) == look


def test_the_change_log(recipes):
    call(server.ma3_set_recipe, 5, line=1, wings=2, override=True)
    call(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 100]}, name="Pulse")
    assert [c["summary"] for c in call(server.ma3_get_change_log)["changes"]] == [
        "Stored phaser preset 21.40 Pulse", "Changed recipe line 1 (XWings 2) in sequence 1 cue 5"]
    assert change_log(recipes) and look_of(recipes, 5)
