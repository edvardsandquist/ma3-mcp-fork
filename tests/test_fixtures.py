"""The patch: adding and deleting fixtures."""

import pytest
from area_fixtures import look, unlock
from area_patch import add_multipatch
from conftest import call, change_log, error, look_of, state

from ma3_mcp import server


def everything(console):
    return look(console), state(console), state(console, 5), console.saves


@pytest.fixture
def rig(console):
    """The console with the permission for the setup."""
    unlock(console)
    return console


def add(amount=12, first=301, address="3", **more):
    return call(server.ma3_add_fixtures, "Aura", amount, first, address, **{"mode": "Standard"} | more)


def test_lists_types_and_the_library(console):
    r = call(server.ma3_list_fixture_types)
    aura = next(t for t in r["types"] if t["name"] == "Aura")
    assert [(m["name"], m["addresses"]) for m in aura["modes"]] == [("Standard", 14), ("Extended", 25)]
    assert "library" not in r and next(t for t in r["types"] if t["name"] == "Spot")["used"] == 10
    assert call(server.ma3_list_fixture_types, "ALIEN")["library"] == ["ayrton@alienpix.xml"]


def test_adds_twelve_from_universe_three(rig):
    before, stage = everything(rig), rig.stage()
    r = add(name="Wash 1", layer="floor", class_name="Wash")
    assert [f["fid"] for f in r["added"]] == list(range(301, 313))
    new = [rig.fixture(fid) for fid in range(301, 313)]
    assert [f.name for f in new] == [f"Wash {i}" for i in range(1, 13)]
    assert [f.patch for f in new] == [f"3.{1 + 14 * i:03d}" for i in range(12)]
    assert {f._props["layer"] for f in new} == {"Floor"} and {f._props["class"] for f in new} == {"Wash"}
    # The show was saved first, nobody has the patch open any more, and nothing else is different
    assert rig.saves == before[3] + 1 and r["saved_show"] and rig.rig.owner is None
    assert (look(rig)[0][:len(before[0][0])], state(rig), rig.stage()) == (before[0][0], before[1], stage)
    # Undo takes out exactly these, and redo brings them back
    after = look(rig)
    undone = call(server.ma3_undo_change, r["change_id"])
    assert look(rig) == before[0] and state(rig) == before[1]
    call(server.ma3_undo_change, undone["change_id"])
    assert look(rig) == after


def test_an_address_that_does_not_fit_goes_to_the_next_universe(rig):
    r = add(2, address="30.490")
    assert [f["address"] for f in r["added"]] == ["30.490", "31.001"] == [rig.fixture(fid).patch for fid in (301, 302)]
    assert add(2, 401, address="")["added"] == [{"fid": 401, "name": "Aura 401"}, {"fid": 402, "name": "Aura 402"}]
    # With only the universe, what is taken is skipped
    assert add(1, 501, address="30")["added"][0]["address"] == "30.001"
    assert add(1, 502, address="30")["added"][0]["address"] == "30.015"


@pytest.mark.parametrize("args, code, text", [
    (dict(first=9), "occupied", "9 (Spot 9), 10 (Spot 10)"),
    (dict(first=201), "occupied", "201 (Bar 201)"),
    (dict(address="1.003"), "occupied", "belongs to fixture"),
    (dict(address="3.513"), "bad_argument", "The address must be like"),
    (dict(address="1024.500"), "bad_argument", "beyond universe 1024"),
    (dict(amount=0), "bad_argument", "amount"),
    (dict(amount=201), "bad_argument", "amount"),
    (dict(mode=""), "bad_argument", "Standard"),
    (dict(mode="Wide"), "not_found", "Extended"),
    (dict(layer="Roof"), "not_found", "Floor"),
])
def test_stops_before_anything_is_in_the_way(rig, args, code, text):
    before = everything(rig)
    e = error(add, **args)
    assert (e.code, e.ran) == (code, "no") and text in str(e), str(e)
    assert everything(rig) == before and not rig.sent("ShowData|Delete")


CHANGES = {
    "add": lambda **more: add(**more),
    "import": lambda **more: call(server.ma3_import_fixture_type, "ayrton@alienpix.xml", **more),
    "delete": lambda **more: call(server.ma3_delete_fixtures, "1 + 104", **more),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_dry_run_changes_nothing_and_needs_no_permission(console, name):
    before = everything(console)
    assert CHANGES[name](dry_run=True)["dry_run"] is True
    assert everything(console) == before and not change_log(console) and not console.sent("ShowData")
    console.global_vars.data["MCP_SETUP"] = "no"
    e = error(CHANGES[name])
    assert (e.code, e.ran) == ("locked", "no"), str(e)
    assert everything(console) == before and not console.sent("ShowData")


@pytest.mark.parametrize("name", CHANGES)
def test_only_one_user_can_have_the_patch_open(rig, name):
    rig.rig.go(rig.operator, '"ShowData"."Patch"')
    before = look(rig), state(rig)
    more = {"override": True} if name == "delete" else {}
    e = error(CHANGES[name], **more)
    assert e.code == "busy" and "only one user" in str(e), str(e)
    assert (look(rig), state(rig)) == before and rig.rig.owner is rig.operator


@pytest.mark.parametrize("name", CHANGES)
def test_values_in_a_programmer_stop_it(rig, name):
    """MA3 activates more of them when the patch changes, and the next store takes that along."""
    rig.operator.cmd("Fixture 7 At 50")
    before = look(rig)
    more = {"override": True} if name == "delete" else {}
    e = error(CHANGES[name], **more)
    assert e.code == "programmer_in_use" and "LD" in str(e), str(e)
    assert look(rig) == before
    CHANGES[name](allow_live=True, **more)
    assert look(rig) != before


def test_the_undo_of_added_fixtures_stops_when_they_are_used(rig):
    change = add(2)["change_id"]
    rig.add_group(9, "New", [302])
    before = look(rig)
    e = error(server.ma3_undo_change, change)
    assert e.code == "changed" and "1 group" in str(e), str(e)
    assert look(rig) == before
    call(server.ma3_undo_change, change, override=True)
    assert rig.fixture(301) is None and rig.fixture(302) is None


def test_the_undo_of_added_fixtures_stops_when_somebody_changed_them(rig):
    change = add(2)["change_id"]
    rig.fixture(302).patch = "3.017"  # it was 3.015, and as numbers they are almost the same
    e = error(server.ma3_undo_change, change)
    assert e.code == "changed" and "Address of fixture 302" in str(e), str(e)
    assert rig.fixture(301) and rig.fixture(302)


def test_deleting_says_who_uses_them(rig):
    before = everything(rig)
    e = error(server.ma3_delete_fixtures, "1 Thru 3")
    assert (e.code, e.ran) == ("in_use", "no") and everything(rig) == before, str(e)
    used = call(server.ma3_delete_fixtures, "1 Thru 3", dry_run=True)["used_by"]
    assert [(g["no"], g["fixtures_used"]) for g in used["groups"]] == [(1, 3), (40, 1)]
    assert used["sequences"] == [{"sequence": 1, "sequence_name": "Main", "in_cues": "1, 2, 3, 4.5"}]
    assert any("Specials" in p for p in used["presets"])
    assert used["layouts"] == [{"no": 1, "name": "Stage", "elements": 2}]


def test_deleting_leaves_the_others_as_they_are(rig):
    looks = {cue: look_of(rig, cue) for cue in (1, 2, 3)}
    rest = [f for f in look(rig)[0] if f[0] not in (1, 2, 3)]
    r = call(server.ma3_delete_fixtures, "Group 1 - Fixture 4 Thru 10", override=True)
    assert [f["fid"] for f in r["deleted"]] == [1, 2, 3] and look(rig)[0] == rest
    for cue, was in looks.items():
        assert look_of(rig, cue) == {key: v for key, v in was.items() if key[0] not in (1, 2, 3)}
    # There is no way back but the file
    text = " ".join(r["warnings"])
    assert r["saved_show"] in text and "only way back" in text and rig.saves == 1
    e = error(server.ma3_undo_change, r["change_id"], override=True)
    assert e.code == "cannot_undo" and r["saved_show"] in str(e), str(e)
    assert look(rig)[0] == rest


@pytest.mark.parametrize("text, code", [("77", "not_found"), ("201.2", "bad_argument"), ("Group 77", "not_found"), ("1 - 1", "bad_argument"), ("", "bad_argument")])
def test_deletes_only_whole_fixtures_that_exist(rig, text, code):
    before = everything(rig)
    assert error(server.ma3_delete_fixtures, text, override=True).code == code
    assert everything(rig) == before


@pytest.mark.parametrize("override", [False, True])
def test_an_older_change_of_a_cue_never_goes_to_other_fixtures(rig, override):
    """All channels behind a deleted fixture get other numbers, and the backup of the cue was made with the old ones."""
    call(server.ma3_get_cue_values, 3)
    change = call(server.ma3_set_cue_values, "9", {"Dimmer": 20}, 3)["cues"][0]["change_id"]
    call(server.ma3_delete_fixtures, "2", override=True)
    before = state(rig)
    e = error(server.ma3_undo_change, change, override=override)
    assert e.ran == "no" and e.code in ("changed", "no_backup"), str(e)
    assert state(rig) == before


def test_the_agent_goes_on_with_the_new_channels(rig):
    call(server.ma3_get_cue_values, 3)
    call(server.ma3_delete_fixtures, "2", override=True)
    was = look_of(rig, 3)
    call(server.ma3_get_cue_values, 3)
    change = call(server.ma3_set_cue_values, "9", {"Dimmer": 20}, 3)["cues"][0]["change_id"]
    assert look_of(rig, 3) == was | {(9, "Dimmer"): 20}
    call(server.ma3_undo_change, change)
    assert look_of(rig, 3) == was


def test_imports_a_type_and_takes_it_out_again(rig):
    before = look(rig)
    r = call(server.ma3_import_fixture_type, "ayrton@alienpix.xml")
    assert [t["name"] for t in r["imported"]] == ["Alienpix"]
    assert error(server.ma3_import_fixture_type, "ayrton@alienpix").code == "occupied"
    added = call(server.ma3_add_fixtures, "Alienpix", 1, 301, "3.001")
    assert error(server.ma3_undo_change, r["change_id"]).code == "changed"
    call(server.ma3_undo_change, added["change_id"])
    undone = call(server.ma3_undo_change, r["change_id"])
    assert look(rig) == before
    call(server.ma3_undo_change, undone["change_id"])
    assert look(rig)[1] == [*before[1], "Alienpix"]


@pytest.mark.parametrize("file", ["nobody@nothing.xml", 'x" /y "', "../ayrton@alienpix.xml", ""])
def test_imports_only_what_the_library_has(rig, file):
    assert error(server.ma3_import_fixture_type, file).code == "not_found"
    assert not rig.sent("Import")


def test_the_show_is_saved_under_its_own_name(rig):
    """Without the name in quotes, MA3 goes on working in a new show "NoConfirmation"."""
    assert add(1)["saved_show"] == "tour_2026" == call(server.ma3_status)["showfile"]
    assert rig.sent("SaveShow") == ['SaveShow "tour_2026" /NoConfirmation']


def test_nothing_is_changed_when_the_show_cannot_be_saved(rig, monkeypatch):
    before = look(rig)
    rig.lua.globals()["NeedShowSave"] = lambda: True
    for change in (lambda: add(), lambda: call(server.ma3_delete_fixtures, "2", override=True)):
        assert error(change).code == "not_saved"
    assert look(rig) == before
    assert "saved_show" not in add(save_show=False)


def test_multipatch_fixtures_go_along(rig):
    for no, main in ((1, 104), (2, 104), (3, 103)):
        add_multipatch(rig, no, rig.fixture(main), f"12.{no}01")
    asked = call(server.ma3_delete_fixtures, "102 + 104", dry_run=True)
    assert [(m["of"], m["address"]) for m in asked["used_by"]["multipatch"]] == [(104, "12.101"), (104, "12.201")] and "2 multipatch fixtures of them" in asked["would_stop"]
    r = call(server.ma3_delete_fixtures, "102 + 104", override=True)
    assert [f["fid"] for f in r["deleted"]] == [102, 104]
    assert [f.fid for f in rig.fixtures if not f._parent][-5:] == [10, 101, 103, 201, None]
    assert rig.fixtures[-1]._props["multipatchmain"] is rig.fixture(103)


def test_the_undo_of_a_failed_add_leaves_the_fixtures_of_others_alone(rig):
    """Somebody took the numbers a moment earlier, with the same type and mode."""
    rig.lua.globals()["CheckFIDCollision"] = lambda *_: False
    assert error(server.ma3_add_fixtures, "Aura", 2, 301, "3", "Standard").code == "occupied"
    failed = call(server.ma3_get_change_log)["changes"][0]["id"]
    rig.lua.globals()["CheckFIDCollision"] = lambda fid, *_: rig.fixture(fid) is None
    add(2)
    e = error(server.ma3_undo_change, failed, override=True)
    assert e.code == "cannot_undo" and "did not add" in str(e) and rig.fixture(301) and rig.fixture(302)


def test_other_data_pools_count_as_well(rig):
    pool = type(rig.pool)(rig, 2, "Festival")
    pool.Groups = type(rig.pool)(rig, 5, "Groups", pool)
    rig.data_pools._kids.append(pool)
    here, rig.pool.Groups = rig.pool.Groups, pool.Groups
    rig.add_group(7, "Theirs", [102])
    rig.pool.Groups = here
    before = everything(rig)
    e = error(server.ma3_delete_fixtures, "102 Thru 103")
    assert e.code == "in_use" and everything(rig) == before
    groups = call(server.ma3_delete_fixtures, "102", dry_run=True)["used_by"]["groups"]
    assert {"no": 7, "name": "Theirs", "data_pool": "Festival", "fixtures_used": 1} in groups
