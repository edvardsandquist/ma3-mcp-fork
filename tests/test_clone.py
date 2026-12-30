"""Cloning."""

import json

import pytest
from area_clone import look, rows_of
from conftest import by_agent, call, error, play, state

from ma3_mcp import server

CUE = "Sequence 1 Cue 1"


@pytest.fixture
def show(console):
    """Ten spots are programmed. 11 to 14 are new spots."""
    with console.lock:
        for fid in range(11, 15):
            console.add_fixture(fid)
    console.global_vars.data["MCP_SETUP"] = "yes"
    return console


def everything(console):
    return look(console), {s.no: state(console, s.no) for s in console.pool.Sequences._kids}


def clone(*args, **options):
    return call(server.ma3_clone, *args, **options)


def put(console, cue, values, part=0, sequence=1):
    """What somebody stored before."""
    from fake_ma3 import Value
    with console.lock:
        c = console.sequence(sequence).cue(cue)
        p = c.part(part) or c.add_part(part)
        p.values.update({console.ui(f, a): Value(v, active=False) for (f, a), v in values.items()})


# ---- it does what it says ------------------------------------------------------------


def test_new_fixtures_do_what_the_others_do(show):
    r = clone("1 Thru 4", "11 Thru 14")
    assert r["pairs"] == [{"from": n, "to": n + 10} for n in range(1, 5)]
    assert [show.cue_values(1, 1)[n, "Dimmer"] for n in (11, 12, 13, 14)] == [80] * 4
    assert show.cue_presets(1, 2)[11, "ColorRGB_R"] == "4.1"
    assert show.cue_values(1, 4.5) == {(1, "Pan"): 10, (11, "Pan"): 10}
    assert show.pool.Groups._kids[0].fids == [*range(1, 11), 11, 12, 13, 14]
    specials = show._find("Preset 21.1")
    assert rows_of(show, specials)[show.ui(13, "Zoom")].level == 20 and show.ui(14, "Zoom") not in rows_of(show, specials)
    assert r["changed"] and "differences" not in r and "also_changed" not in r
    assert r["total"]["add"] == 4 + 12 + 4 + 1 + 6 + 4 + 1  # the cues, preset 21.1, and groups 1 and 40


def test_dry_run_says_the_same_and_changes_nothing(show):
    show.global_vars.data["MCP_SETUP"] = "no"
    before = everything(show)
    plan = clone("1 Thru 4", "11 Thru 14", dry_run=True)
    assert everything(show) == before and show.sent("^(Clone|SaveShow|Oops)") == [] and show.saves == 0
    assert plan["needs_setup"] and "stage" not in plan and "would_stop" not in plan
    show.global_vars.data["MCP_SETUP"] = "yes"
    r = clone("1 Thru 4", "11 Thru 14")
    for key in ("pairs", "cues", "presets", "groups", "total", "scope"):
        assert r[key] == plan[key], key
    assert {"object": "Sequence 1 Cue 4.5 Part 0", "name": "Bridge", "source": 1, "add": 1} in plan["cues"]


def test_twice_does_nothing_the_second_time(show):
    clone("1", "11")
    show.commands.clear()
    r = clone("1", "11")
    assert not r["changed"] and "nothing to do" in r["message"] and show.sent("^(Clone|SaveShow)") == []


def test_the_order_of_a_group_counts(show):
    show.add_group(50, "Backwards", [4, 3, 2, 1])
    r = clone("Group 50", "11 Thru 14", dry_run=True)
    assert [(p["from"], p["to"]) for p in r["pairs"]] == [(4, 11), (3, 12), (2, 13), (1, 14)]
    r = clone("3 Thru 1", "12 + 11 + 14", dry_run=True)
    assert [(p["from"], p["to"]) for p in r["pairs"]] == [(3, 12), (2, 11), (1, 14)]


def test_fewer_sources_are_repeated(show):
    put(show, 1, {(2, "Dimmer"): 20})
    r = clone("1 + 2", "11 Thru 13", CUE)
    assert [(p["from"], p["to"]) for p in r["pairs"]] == [(1, 11), (2, 12), (1, 13)]
    assert [show.cue_values(1, 1)[n, "Dimmer"] for n in (11, 12, 13)] == [80, 20, 80]


def test_long_lists_take_several_commands(show):
    with show.lock:
        for fid in range(1000, 1400):
            show.add_fixture(fid)
    put(show, 1, {(2, "Dimmer"): 20})
    r = clone("1 + 2 + 3", "1000 Thru 1399", CUE)
    assert len(show.sent("^Clone")) == 3 and "differences" not in r
    assert [show.cue_values(1, 1)[n, "Dimmer"] for n in (1000, 1001, 1002, 1150, 1151, 1399)] == [80, 20, 80, 80, 20, 80]


def test_a_cue_next_to_something_else(show):
    """MA3 takes the whole sequence then."""
    r = clone("1", "11", "Sequence 1 Cue 1 + Group 40 + Sequence 1 Cue 4 Thru 5")
    assert (11, "Dimmer") not in show.cue_values(1, 3) and show.cue_values(1, 4.5)[11, "Pan"] == 10
    assert len(show.sent("^Clone")) == 3 and "differences" not in r and "also_changed" not in r


def test_cells_come_along(show):
    with show.lock:
        show.add_fixture(202, "Bar 202", ("Dimmer",), cells=4)
    put(show, 1, {("201.3", "ColorRGB_R"): 33, (201, "Dimmer"): 44})
    clone("201", "202", CUE)
    assert show.cue_values(1, 1)["202.3", "ColorRGB_R"] == 33 and show.cue_values(1, 1)[202, "Dimmer"] == 44


# ---- the modes ------------------------------------------------------------------------


def test_what_the_target_has_stays(show):
    put(show, 1, {(11, "Dimmer"): 15})
    put(show, 1, {(1, "Pan"): 5, (1, "Tilt relative"): 7, (11, "Tilt"): 9})
    r = clone("1", "11", CUE)
    values = show.cue_values(1, 1)
    assert (values[11, "Dimmer"], values[11, "Pan"], values[11, "Tilt"]) == (15, 5, 9)
    assert (11, "Tilt relative") not in values  # MA3 keeps the whole channel
    assert r["total"]["add"] == 1 and r["total"]["keep"] == 3 and "differences" not in r


@pytest.mark.parametrize("mode, pan", [("MergeHighPriority", 60), ("Overwrite", None)])
def test_replacing_needs_override(show, mode, pan):
    put(show, 1, {(11, "Dimmer"): 15, (11, "Pan"): 60})
    before = everything(show)
    e = error(server.ma3_clone, "1", "11", CUE, mode)
    assert e.code == "would_overwrite" and "replace 1" in str(e) and everything(show) == before and show.saves == 0
    assert "replace 1" in clone("1", "11", CUE, mode, dry_run=True)["would_stop"]
    r = clone("1", "11", CUE, mode, override=True)
    values = show.cue_values(1, 1)
    assert values[11, "Dimmer"] == 80 and values.get((11, "Pan")) == pan and "differences" not in r


def test_presets_of_the_cues_come_along(show):
    show._find("Preset 21.1").values = {"Dimmer": 70}
    from fake_ma3 import Value
    with show.lock:
        show.sequence(1).cue(3)._kids[0].values[show.ui(1, "Dimmer")] = Value(70, show._find("Preset 21.1"), False)
    plan = clone("1", "11", "Sequence 1 Cue 3", dry_run=True)
    assert plan["presets"] == [{"object": "Preset 21.1", "name": "Specials", "along": True, "source": 1, "add": 1}]
    r = clone("1", "11", "Sequence 1 Cue 3", no_dependencies=True)
    assert r["presets"] == [] and show.cue_values(1, 3)[11, "Dimmer"] == 70 and show.cue_presets(1, 3)[11, "Dimmer"] == ""
    assert "differences" not in r and "do not follow the preset" in str(r["warnings"])


def test_a_global_preset_stays_as_it_is(show):
    show._find("Preset 21.1")._props["presetmode"] = "Global"  # and still it can have values of single fixtures
    r = clone("1", "11", "Preset 21.1 + Group 1")
    assert r["presets_for_fixture_types"] == 1 and r["total"]["add"] == 1 and "differences" not in r


def test_two_parts_are_pointed_out(show):
    put(show, 1, {(11, "Dimmer"): 15}, part=1)
    r = clone("1", "11", CUE)
    assert "in another part" in str(r["warnings"]) and "differences" not in r


def test_another_type(show):
    r = clone("1", "101", CUE)
    assert show.cue_values(1, 1)[101, "Dimmer"] == 80
    kind = r["different_types"][0]
    assert kind["to_type"] == "PAR" and "Pan" in kind["target_does_not_have"] and "does not have" in str(r["warnings"])


# ---- the stage ------------------------------------------------------------------------


@pytest.mark.usefixtures("careful")
def test_a_running_cue_stops_it(show):
    play(show, "Goto Sequence 1 Cue 1")
    before = everything(show)
    assert "Sequence 1 is running in cue 1" in clone("1", "11", dry_run=True)["stage"]
    e = error(server.ma3_clone, "1", "11")
    assert e.code == "would_change_stage" and everything(show) == before and by_agent(show) == [] and show.saves == 0
    clone("1", "11", "Sequence 1 Cue 3")
    assert by_agent(show) == []
    clone("1", "11", allow_live=True)
    assert show.stage()[show.ui(11, "Dimmer")] == 80


@pytest.mark.usefixtures("careful")
def test_a_preset_that_is_used_live_stops_it(show):
    from fake_ma3 import Value
    with show.lock:
        specials = show._find("Preset 21.1")
        specials.data = specials.rows() | {show.ui(2, "Zoom"): (Value(3, active=False), 1)}
    show.operator.cmd("Fixture 2 At Preset 21.1")
    e = error(server.ma3_clone, "1", "2", "Preset 21.1", "Overwrite", override=True)
    assert e.code == "would_change_stage" and "live programmer" in str(e)


@pytest.mark.usefixtures("careful")
def test_somebody_starts_the_sequence_meanwhile(show):
    show.before("SaveShow", lambda: show.operator.cmd("Goto Sequence 1 Cue 1"))
    e = error(server.ma3_clone, "1", "11")
    assert e.code == "would_change_stage" and show.sent("^Clone") == []


# ---- the way back ---------------------------------------------------------------------


def test_undo_and_redo(show):
    before = everything(show)
    r = clone("1 Thru 4", "11 Thru 14")
    after = everything(show)
    show.global_vars.data["MCP_SETUP"] = "no"
    plan = call(server.ma3_undo_change, r["change_id"], dry_run=True)
    show.global_vars.data["MCP_SETUP"] = "yes"
    assert plan["dry_run"] and everything(show) == after
    u = call(server.ma3_undo_change, r["change_id"])
    assert everything(show) == before and "warnings" not in u
    again = call(server.ma3_undo_change, u["change_id"])
    assert everything(show) == after and again["undone"] == u["change_id"]
    call(server.ma3_undo_change, again["change_id"])
    assert everything(show) == before
    assert error(server.ma3_undo_change, r["change_id"]).code == "already_undone"


def test_undo_stops_when_somebody_changed_the_same(show):
    r = clone("1", "11", CUE)
    put(show, 1, {(9, "Pan"): 3})
    now = everything(show)
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "changed" and CUE in str(e) and everything(show) == now
    call(server.ma3_undo_change, r["change_id"], override=True)
    assert (11, "Dimmer") not in show.cue_values(1, 1)


def test_undo_says_when_it_cannot(show):
    r = clone("1", "11", CUE)
    call(server.ma3_set_cue_values, "1", {"Dimmer": 11}, 20)
    now = everything(show)
    e = error(server.ma3_undo_change, r["change_id"], override=True)
    assert e.code == "cannot_undo" and "tour_2026" in str(e) and r["saved"]["at"] in str(e) and everything(show) == now


@pytest.mark.usefixtures("careful")
def test_undo_does_not_change_the_stage(show):
    r = clone("1", "11", CUE)
    play(show, "Goto Sequence 1 Cue 1")
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "would_change_stage" and by_agent(show) == []


def test_the_plugin_is_ended_in_the_middle(show, impatient):
    before = everything(show)
    show.after("^Clone", show.kill)
    assert error(server.ma3_clone, "1", "11").ran == "unknown"
    show.wait(lambda: not show.calls)
    show.call()
    change = call(server.ma3_get_change_log)["changes"][0]["id"]
    assert error(server.ma3_undo_change, change).code == "changed"
    call(server.ma3_undo_change, change, override=True)
    assert everything(show) == before


def test_backups_are_left_alone(show):
    r = call(server.ma3_set_cue_values, "1", {"Pan": 11}, 1, override=True)
    backup = state(show, 9900)
    out = clone("1", "11")
    assert state(show, 9900) == backup and out["changed"] and "9900" not in show.sent("^Clone")[0]
    call(server.ma3_undo_change, r["cues"][0]["change_id"], override=True)


def test_backups_of_groups_presets_and_sequences_are_left_alone(show):
    """Or the undo of what was done before does not find them any more."""
    from area_groups import LOOK
    changes = [call(server.ma3_store_group, "2", "1", override=True)["change_id"],
               call(server.ma3_store_preset, "4.1", LOOK, override=True)["change_id"]]
    gone = call(server.ma3_delete_sequence, 5, override=True)
    kept = [set(show._find("Group 9001").fids), rows_of(show, show._find("Preset 4.9001")), state(show, gone["backup"]["sequence"])]
    r = clone("1", "11", override=True)
    text = show.sent("^Clone")[0]
    assert "9001" not in text and "99" not in text and " Thru " in text
    assert kept == [set(show._find("Group 9001").fids), rows_of(show, show._find("Preset 4.9001")), state(show, gone["backup"]["sequence"])]
    assert 11 in show._find("Group 2").fids and "differences" not in r
    assert error(server.ma3_clone, "1", "12", "Preset 4.9001").code == "backup"
    call(server.ma3_undo_change, r["change_id"])
    for change in (gone["change_id"], *reversed(changes)):
        call(server.ma3_undo_change, change)


def test_a_deleted_preset_that_is_still_used(show):
    with show.lock:
        for v in show.sequence(1).cue(2).part(0).values.values():
            v.preset = show._find("Preset 21.1") if v.preset else None
        specials = show._find("Preset 21.1")
        specials.data = {show.ui(1, "Dimmer"): (next(iter(show.sequence(1).cue(1).part(0).values.values())), 1)}
        show.sequence(1).cue(2).part(0).values[show.ui(1, "Dimmer")] = next(
            iter(show.sequence(1).cue(2).part(0).values.values())).__class__(80.0, active=False, preset=specials)
    call(server.ma3_delete_object, "preset", "21.1", override=True)
    r = clone("1", "11", "Sequence 1 Cue 2", dry_run=True)
    assert "Preset 21.9001 was deleted here" in str(r["warnings"])


def test_undo_stops_when_somebody_renamed_a_cue(show):
    """Oops would take that back as well."""
    r = clone("1", "11", CUE)
    show.sequence(1).cue(1).part(0).own_name = "Renamed"
    e = error(server.ma3_undo_change, r["change_id"])
    assert e.code == "changed" and CUE in str(e) and show.sequence(1).cue(1).name == "Renamed"
    call(server.ma3_undo_change, r["change_id"], override=True)
    assert show.sequence(1).cue(1).name != "Renamed"  # the trap


@pytest.mark.usefixtures("careful")
def test_a_group_master(show):
    show._find("Group 1")._props["mode"] = "Positive"
    e = error(server.ma3_clone, "1", "11", "Group 1")
    assert e.code == "would_change_stage" and "group master" in str(e) and show.sent("^Clone") == []


def test_the_redo_asks_again_before_it_replaces(show):
    put(show, 1, {(11, "Dimmer"): 5})
    undone = call(server.ma3_undo_change, clone("1", "11", CUE, "Overwrite", override=True)["change_id"])["change_id"]
    assert error(server.ma3_undo_change, undone).code == "would_overwrite"
    call(server.ma3_undo_change, undone, override=True)


# ---- what stops it --------------------------------------------------------------------


def test_locked(show):
    show.global_vars.data["MCP_SETUP"] = "no"
    before = everything(show)
    e = error(server.ma3_clone, "1", "11")
    assert e.code == "locked" and everything(show) == before and show.saves == 0


def test_the_show_is_saved_first(show):
    clone("1", "11", CUE)
    texts = show.sent("^(SaveShow|Clone)")
    assert texts[0].startswith("SaveShow") and texts[1] == "Clone Fixture 1 At Fixture 11 If Sequence 1 Cue 1 /MergeLowPriority /NoConfirmation"
    r = clone("1", "12", CUE, save_show=False)
    assert show.saves == 1 and "saved" not in r and "was not saved" in r["undo"]


def test_the_show_cannot_be_saved(show):
    show.answer("^SaveShow", "OK")
    e = error(server.ma3_clone, "1", "11")
    assert e.code == "not_saved" and show.sent("^Clone") == []


def test_ma3_does_something_else(show):
    """The answer names what is not as expected."""
    show.after("^Clone", lambda: show.sequence(1).cue(3)._kids[0].values.pop(show.ui(11, "Dimmer")))
    r = clone("1", "11", "Sequence 1")
    assert r["differences"] == ["Sequence 1 Cue 3 Part 0: 1 value is not as expected"] and "differences" in str(r["warnings"])


def test_locked_objects(show):
    show.sequence(1).cue(3)._locked = True
    e = error(server.ma3_clone, "1", "11")
    assert e.code == "object_locked" and show.sent("^Clone") == []


@pytest.mark.parametrize("args, code", [
    (("1 Thru 3", "3 Thru 5"), "bad_argument"),  # overlap
    (("201", "201.2"), "bad_argument"),
    (("1 + 2", "11"), "bad_argument"),  # one would have no target
    (("1", "99"), "not_found"),
    (("Group 77", "11"), "not_found"),
    (("", "11"), "bad_argument"),
    (("1", "11; Delete Sequence 1"), "bad_argument"),
    (("1", "11", "Sequence 99"), "not_found"),
    (("1", "11", "Sequence 1 Cue 9"), "not_found"),
    (("1", "11", "Preset 4.99"), "not_found"),
    (("1", "11", "Preset 2 + Preset 9"), "not_found"),
    (("1", "11", "Group 9"), "not_found"),
    (("1", "11", "Page 1"), "bad_argument"),
    (("1", "11", "Sequence 1 /Overwrite"), "bad_argument"),
    (("1", "11", "Sequence 5 Thru 1"), "bad_argument"),
    (("1", "11", "Sequence 1 +"), "bad_argument"),
])
def test_bad_arguments(show, args, code):
    assert error(server.ma3_clone, *args, dry_run=True).code == code
    assert show.sent("^(Clone|SaveShow)") == []


def test_the_answer_is_json(show):
    json.loads(server.ma3_clone("1", "11", "Preset 2 Thru 21 + Group 1 + 40", dry_run=True))
