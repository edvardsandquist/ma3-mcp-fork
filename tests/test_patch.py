"""The patch of fixtures that exist: reading it, free addresses, changes and their undo."""

import pytest
from area_patch import SWAP, add_multipatch, edits, mode, open_patch, unlock
from conftest import call, error

from ma3_mcp import server


@pytest.fixture
def rig(console):
    """Fixtures 1 to 4 need 54 channels in universe 1, 5 has two addresses, and 10 is not patched. The operator has unlocked it."""
    for i in range(1, 5):
        mode(console, console.fixture(i), 54, address=f"1.{1 + 54 * (i - 1):03d}")
    mode(console, console.fixture(5), 3, 2, address="2.001,3.001")
    for i in range(6, 11):
        mode(console, console.fixture(i), 20, address=f"4.{1 + 20 * (i - 6):03d}" if i < 10 else "")
    for i, f in enumerate((101, 102, 103, 104, 201)):
        mode(console, console.fixture(f), 5, address=f"5.{1 + 5 * i:03d}")
    unlock(console)
    return console


def addresses(console, *fids):
    return [console.fixture(fid).patch for fid in fids]


def patch(*items, **options):
    return call(server.ma3_set_patch, edits(*items), **options)


def refused(*items, **options):
    return error(server.ma3_set_patch, edits(*items), **options)


# ---- reading ----


def test_overview(rig):
    r = call(server.ma3_get_patch)
    assert r["universes"][0] == {"universe": 1, "fixtures": 4, "used_channels": 216, "free_channels": 296}
    assert [u["universe"] for u in r["universes"]] == [1, 2, 3, 4, 5]
    assert (r["unpatched"], r["conflicts"]) == ([10], [])


def test_fixtures(rig):
    rig.fixture(1)._props |= {"dmxinvertpan": True, "offsettilt": -45.5, "note": "Left"}
    one, five = call(server.ma3_get_patch, "1 + 5")["patched"]
    assert one == {"fixture": 1, "name": "Spot 1", "type": "Spot", "mode": "Default", "address": "1.001", "channels": 54,
                   "dmx_invert_pan": True, "offset_tilt": -45.5, "note": "Left"}
    assert (five["address"], five["channels"]) == ("2.001,3.001", [3, 2])


def test_universe(rig):
    rig.command(rig.operator, 'Set Fixture 2 Property "Break1" "1.050"')
    r = call(server.ma3_get_patch, universe=1)
    assert r["used"][1] == {"addresses": "1.050 to 1.103", "fixture": 2, "name": "Spot 2"}
    assert r["free"] == ["1.104 to 1.108", "1.217 to 1.512"]
    assert r["conflicts"] == [{"addresses": "1.050 to 1.054", "fixtures": "1 + 2"}]
    assert r["used_channels"] + r["free_channels"] == 512
    assert call(server.ma3_get_patch, universe=9)["free"] == ["9.001 to 9.512"]


@pytest.mark.parametrize("spec, fixtures", [
    ("1 Thru 3", [1, 2, 3]), ("3 Thru 1", [3, 2, 1]), ("Group 2", [101, 102, 103, 104]), ('Group "PARs" - Fixture 102', [101, 103, 104]),
    ("Group 5", [3, 101, 1]), ("104 Thru", [104, 201]), ("5 + 1", [5, 1]), ("Group 2 Thru 3", [101, 102, 103, 104, 201]),
])
def test_which_fixtures(rig, spec, fixtures):
    rig.add_group(5, "Mixed", [3, 101, 1])  # a group keeps the order in which its fixtures were selected
    assert [r["fixture"] for r in call(server.ma3_get_patch, spec)["patched"]] == fixtures


@pytest.mark.parametrize("spec, code", [("99", "not_found"), ("201.1", "bad_argument"), ("Group 99", "not_found"), ("1; ClearAll", "bad_argument"),
                                        ("Multipatch 7", "not_found")])
def test_wrong_fixtures(rig, spec, code):
    assert error(server.ma3_get_patch, spec).code == code


def test_free_addresses(rig):
    find = server.ma3_find_addresses
    assert call(find, channels=54)["address"] == "1.217"
    r = call(find, channels=100, amount=2)
    assert r["addresses"] == ["1.217", "1.317"] and r["last_channel"] == "1.416"
    # The third would have to go on at 2.001, where fixture 5 is.
    assert call(find, channels=100, amount=3)["addresses"] == ["2.004", "2.104", "2.204"]
    assert call(find, "1 Thru 2")["address"] == "1.001"  # their own addresses count as free
    assert call(find, channels=512)["address"] == "6.001"
    assert call(find, channels=3, universe=5)["address"] == "5.026"
    assert error(find, channels=512, amount=2000).code == "not_found"
    assert error(find).code == error(find, "1", channels=5).code == "bad_argument"


# ---- changing ----


def test_addresses_one_after_the_other(rig):
    r = patch({"fixtures": "1 Thru 3", "address": "7.401"})
    assert addresses(rig, 1, 2, 3) == ["7.401", "7.455", "8.001"]  # the third does not fit into universe 7
    assert r["changes"][0] == {"fixture": 1, "name": "Spot 1", "before": {"address": "1.001"}, "after": {"address": "7.401"}}
    # What was found can be used as it is.
    start = call(server.ma3_find_addresses, "1 Thru 4", universe=4)["address"]
    patch({"fixtures": "1 Thru 4", "address": start})
    assert call(server.ma3_get_patch)["conflicts"] == []


def test_names_and_notes_need_no_setup(rig):
    rig.global_vars.data["MCP_SETUP"] = "no"
    patch({"fixtures": "1 Thru 2", "name": "Front, left"}, {"fixtures": "3 Thru 4", "name": "Back 11", "note": "100% new"}, {"fixtures": "5", "name": "Solo"})
    assert [rig.fixture(i).name for i in range(1, 6)] == ["Front left 1", "Front left 2", "Back 11", "Back 12", "Solo"]
    assert rig.fixture(4)._props["note"] == "100% new"
    for item in ({"address": "9.001"}, {"address": "none"}, {"dmx_invert_pan": True}, {"offset_tilt": 5}):
        e = refused({"fixtures": "1", **item})
        assert (e.code, e.ran) == ("locked", "no") and "MCP_SETUP" in str(e)


def test_inverts_and_offsets(rig):
    given = {"dmx_invert_tilt": True, "offset_pan": 12.345, "invert_3d_pan": True}
    change = patch({"fixtures": "1", **given})["change_id"]
    assert call(server.ma3_get_patch, "1")["patched"][0].items() >= given.items()
    assert patch({"fixtures": "1", **given})["unchanged"] is True
    call(server.ma3_undo_change, change)
    assert not call(server.ma3_get_patch, "1")["patched"][0].keys() & given.keys()


def test_a_fixture_with_two_addresses(rig):
    patch({"fixtures": "5", "address": "9.001"})
    assert addresses(rig, 5) == ["9.001,3.001"]
    r = patch({"fixtures": "5", "address": ",9.101"})
    assert addresses(rig, 5) == ["9.001,9.101"] and r["changes"][0]["after"] == {"address_2": "9.101"}
    assert patch({"fixtures": "5", "address": "none"})["changes"][0]["after"] == {"address": "none", "address_2": "none"}
    assert addresses(rig, 5) == [","]
    assert refused({"fixtures": "1", "address": "9.001,9.101"}).code == "bad_argument"


@pytest.mark.usefixtures("careful")
def test_multipatch(rig):
    add_multipatch(rig, 1, rig.fixture(1), "12.001")
    assert call(server.ma3_get_patch, "Multipatch 1")["patched"][0]["multipatch_of"] == 1
    change = patch({"fixtures": "Multipatch 1", "address": "12.101"})["change_id"]
    assert (rig.fixtures[-1].patch, addresses(rig, 1)) == ("12.101", ["1.001"])
    call(server.ma3_undo_change, change)
    assert rig.fixtures[-1].patch == "12.001"
    rig.operator.cmd("Fixture 1 At 50")  # it follows fixture 1
    assert refused({"fixtures": "Multipatch 1", "address": "12.101"}).code == "would_change_stage"


@pytest.mark.parametrize("item", [
    {"address": "9.513"}, {"address": "1025.001"}, {"address": "7"}, {"address": "0.001"}, {"address": "abc"}, {"address": "9.500"},
    {"address": "1024.500"}, {"offset_pan": 1000}, {"name": '"'}, {"note": 'a "b"'}, {},
])
def test_bad_arguments_change_nothing(rig, item):
    e = refused({"fixtures": "2", "name": "X"}, {"fixtures": "1", **item})
    assert (e.code, e.ran) == ("bad_argument", "no") and rig.sent("^Set") == []


def test_a_fixture_twice(rig):
    assert refused({"fixtures": "1", "name": "A"}, {"fixtures": "1 Thru 2", "name": "B"}).code == "bad_argument"


def test_addresses_that_are_taken(rig):
    e = refused({"fixtures": "10", "address": "1.050"})
    assert (e.code, e.ran) == ("occupied", "no")
    assert "fixture 1 (Spot 1)" in str(e) and "1.050 to 1.054" in str(e) and "fixture 2 (Spot 2)" in str(e)
    assert addresses(rig, 10) == [""]
    r = patch({"fixtures": "10", "address": "1.050"}, override=True)
    assert addresses(rig, 10) == ["1.050"] and len(r["collisions"]) == 2
    patch({"fixtures": "10", "name": "Not about the address"})  # what overlaps already does not matter
    assert refused({"fixtures": "1", "address": "8.001"}, {"fixtures": "2", "address": "8.010"}).code == "occupied"


@pytest.mark.usefixtures("careful")
def test_dry_run(rig):
    rig.global_vars.data["MCP_SETUP"] = "no"
    rig.operator.cmd("Fixture 1 At 50")
    r = patch({"fixtures": "1", "address": "1.060"}, dry_run=True)
    assert r["dry_run"] and r["needs_setup"] and r["on_stage_now"] == [1]
    assert "taken" in r["would_stop"] and "allow_live" in r["would_stop"]
    assert rig.sent("^Set") == [] and call(server.ma3_get_change_log)["changes"] == []
    assert "would_stop" not in patch({"fixtures": "1", "address": "8.001"}, dry_run=True, allow_live=True)


@pytest.mark.usefixtures("careful")
def test_what_is_on_stage(rig):
    """A cue counts as well as a programmer."""
    rig.operator.cmd("Go+ Sequence 5")
    rig.wait(lambda: rig.stage())
    e = refused({"fixtures": "101 Thru 102", "address": "8.001"})
    assert (e.code, e.ran) == ("would_change_stage", "no") and "101" in str(e) and "102" not in str(e)
    # The fixture that is there already counts too.
    assert refused({"fixtures": "10", "address": "5.001"}, override=True).code == "would_change_stage"
    patch({"fixtures": "101", "name": "Any time"})
    assert patch({"fixtures": "101 Thru 102", "address": "8.001"}, allow_live=True)["on_stage_now"] == [101]


@pytest.mark.parametrize("by_us", [True, False])
def test_the_patch_menu_is_open(rig, by_us):
    open_patch(rig, by_us)
    e = refused({"fixtures": "1", "name": "Lost"}, override=True, allow_live=True)
    assert (e.code, e.ran) == ("busy", "no") and rig.fixture(1).name == "Spot 1"
    assert "patch menu" in call(server.ma3_get_patch)["warnings"][0]


# ---- undo ----


def test_swap_and_undo_and_redo(rig):
    items = [{"fixtures": "1", "address": "1.055"}, {"fixtures": "2", "address": "1.001"}]
    change = patch(*items)["change_id"]
    assert addresses(rig, 1, 2) == ["1.055", "1.001"]
    r = call(server.ma3_undo_change, change, dry_run=True)
    assert r["dry_run"] and "would_stop" not in r and addresses(rig, 1, 2) == ["1.055", "1.001"]
    undo = call(server.ma3_undo_change, change)
    assert undo["undone"] == change and addresses(rig, 1, 2) == ["1.001", "1.055"]
    call(server.ma3_undo_change, undo["change_id"])
    assert addresses(rig, 1, 2) == ["1.055", "1.001"]
    assert call(server.ma3_get_change_log)["changes"][0]["summary"].startswith("Redid: Patch of 1 + 2")


def test_undo_after_somebody_changed_it(rig):
    change = patch({"fixtures": "1 Thru 2", "address": "8.001"})["change_id"]
    rig.command(rig.operator, 'Set Fixture 1 Property "Break1" "8.301"')
    e = error(server.ma3_undo_change, change)
    assert (e.code, e.ran) == ("changed", "no") and "8.301" in str(e)
    # 1.001 and 1.005 are close as numbers, but they are different addresses.
    rig.command(rig.operator, 'Set Fixture 1 Property "Break1" "8.004"')
    assert error(server.ma3_undo_change, change).code == "changed"
    call(server.ma3_undo_change, change, override=True)
    assert addresses(rig, 1, 2) == ["1.001", "1.055"]


def test_undo_when_the_old_address_is_taken(rig):
    change = patch({"fixtures": "1", "address": "8.001"})["change_id"]
    rig.command(rig.operator, 'Set Fixture 10 Property "Break1" "1.010"')
    e = error(server.ma3_undo_change, change)
    assert e.code == "occupied" and "fixture 10" in str(e) and addresses(rig, 1) == ["8.001"]


def test_an_undo_names_everything_that_override_accepts(rig):
    change = patch({"fixtures": "1", "address": "8.001"})["change_id"]
    rig.command(rig.operator, 'Set Fixture 1 Property "Break1" "8.301"')
    rig.command(rig.operator, 'Set Fixture 10 Property "Break1" "1.010"')
    e = error(server.ma3_undo_change, change)
    assert e.code == "changed" and "8.301" in str(e) and "taken" in str(e) and "fixture 10" in str(e)


@pytest.mark.usefixtures("careful")
def test_undo_needs_the_same_permissions(rig):
    change = patch({"fixtures": "1", "address": "8.001"})["change_id"]
    rig.operator.cmd("Fixture 1 At 50")
    assert error(server.ma3_undo_change, change).code == "would_change_stage"
    rig.global_vars.data["MCP_SETUP"] = "no"
    assert error(server.ma3_undo_change, change, allow_live=True).code == "locked"
    unlock(rig)
    call(server.ma3_undo_change, change, allow_live=True)
    assert addresses(rig, 1) == ["1.001"]


def test_a_refusal_in_the_middle_can_be_undone(rig):
    rig.answer('^Set Fixture 2 .*"Break1"', "Not possible at the moment")
    e = refused({"fixtures": "1 Thru 3", "address": "8.001"})
    assert e.ran == "yes" and addresses(rig, 1, 2, 3) == ["8.001", "1.055", "1.109"]
    rig._answers.clear()
    call(server.ma3_undo_change, call(server.ma3_get_change_log)["changes"][0]["id"])
    assert addresses(rig, 1, 2, 3) == ["1.001", "1.055", "1.109"]


def test_nothing_happens_when_somebody_is_faster(rig):
    """The operator changes an address between the plan and the commands."""
    lua = rig.lua.globals()
    real, left = lua["GetUIChannels"], [1]

    def read(sf, handles):
        if left[0]:
            left[0] = 0
            rig.command(rig.operator, 'Set Fixture 2 Property "Break1" "9.001"')
        return real(sf, handles)

    lua["GetUIChannels"] = read
    e = refused({"fixtures": "1", "address": "9.010"})
    assert (e.code, e.ran) == ("changed", "no") and addresses(rig, 1, 2) == ["1.001", "9.001"]


def test_swap_in_the_plain_show(console):
    unlock(console)
    patch(*SWAP)
    assert addresses(console, 1, 2) == ["1.002", "1.001"]
