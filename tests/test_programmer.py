"""The live programmer: what is in it, whose it is, and storing it."""

import pytest
from conftest import call, change_log, error, state

from ma3_mcp import server


def rows(r):
    """[(fixtures, owner, attributes)] of ma3_list_programmer_detailed"""
    return [(v["fixtures"], v["owner"], v["attributes"]) for v in r["values"]]


# ---- listing --------------------------------------------------------------------


def test_values_are_listed_when_nothing_is_selected(console):
    call(server.ma3_select, "1 Thru 3")
    call(server.ma3_set_attribute, "Dimmer", 50)
    call(server.ma3_select, "Clear")
    r = call(server.ma3_list_programmer)
    assert [f["fid"] for f in r["fixtures"]] == [1, 2, 3]
    assert r["selection_count"] == 0
    r = call(server.ma3_list_programmer_detailed)
    assert rows(r) == [("1 Thru 3", "ours", {"Dimmer": 50})]


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("fixtures, text", [("1 Thru 3", "all 3 values that you set are still visible"), ("1", "the value that you set is still visible")])
def test_a_clear_that_does_nothing(console, fixtures, text, stored):
    """MA3 says OK, but the values are still there and on stage. After a store they are not active any more, but still there."""
    look(50, fixtures)
    if stored:
        call(server.ma3_store_cue, 20)
    console.quirks.clear_fails = True
    r = call(server.ma3_clear_programmer)
    assert r["cleared"] == "unknown" and r["still_visible"] == len(console.agent.live) and text in r["warnings"][0]
    assert call(server.ma3_list_programmer)["owners"]["ours"] == len(console.agent.live)
    console.quirks.clear_fails = False
    assert call(server.ma3_clear_programmer) == {"cleared": True, "still_visible": 0}


def test_an_empty_programmer_is_empty(console):
    r = call(server.ma3_list_programmer)
    assert (r["fixtures"], r["fixture_count"], r["active"]) == ([], 0, 0)
    assert r["channels_scanned"] == len(console.channels)
    assert "note" not in r


def test_cells_are_listed(console):
    call(server.ma3_set_attribute_single, 201, "ColorRGB_R", 40)
    r = call(server.ma3_list_programmer_detailed)
    # The console switches the other colors on by itself.
    assert rows(r) == [("201.1 Thru 201.4", "ours", {"ColorRGB_R": 40, "ColorRGB_G": 100, "ColorRGB_B": 100})]
    assert call(server.ma3_list_programmer)["fixture_count"] == 4


def test_values_of_the_operator_are_told_apart(console):
    """GetProgPhaser showed values of the other user, and they survived our ClearAll."""
    console.quirks.leak = "under"
    console.operator.cmd("Fixture 101 Thru 104 At 30")
    call(server.ma3_select, "1 Thru 2")
    call(server.ma3_set_attribute, "Dimmer", 50)

    # Before we ever cleared, nobody can say whose the others are.
    r = call(server.ma3_list_programmer_detailed)
    assert rows(r) == [("1 + 2", "ours", {"Dimmer": 50}), ("101 Thru 104", "unknown", {"Dimmer": 30})]
    assert "does not tell whose value it is" in r["note"]

    # What is still there after our ClearAll is not ours.
    r = call(server.ma3_clear_programmer)
    assert r["still_visible"] == 4
    assert console.operator.live == {(f, "Dimmer"): 30 for f in range(101, 105)}
    r = call(server.ma3_list_programmer_detailed)
    assert rows(r) == [("101 Thru 104", "not ours", {"Dimmer": 30})]

    # When the operator changes a value, it could be anybody's again.
    console.operator.cmd("Fixture 101 At 60")
    r = call(server.ma3_list_programmer_detailed)
    assert ("101", "unknown", {"Dimmer": 60}) in rows(r)


def test_a_value_of_the_operator_on_our_channel_is_not_called_ours(console):
    console.quirks.leak = "over"
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    console.operator.cmd("Fixture 1 At 70")
    r = call(server.ma3_list_programmer_detailed)
    assert rows(r) == [("1", "unknown", {"Dimmer": 70})]


def test_a_value_set_with_a_raw_command_is_ours(console):
    call(server.ma3_command, "Fixture 1 Thru 4 At 25")
    r = call(server.ma3_list_programmer_detailed)
    assert rows(r) == [("1 Thru 4", "ours", {"Dimmer": 25})]


# ---- selecting and setting ----------------------------------------------------------


@pytest.mark.parametrize("spec, fixtures", [
    ("1", [1]),
    ("1 Thru 3 + 5", [1, 2, 3, 5]),
    ("Fixture 1 Thru 3", [1, 2, 3]),
    ("1 thru 5 - 2", [1, 3, 4, 5]),
    ("Group 2", [101, 102, 103, 104]),
    ("Group 40 + Group 2 Thru 3", [1, 101, 102, 103, 104, 201]),
    ("Group 2 + Fixture 5", [101, 102, 103, 104, 5]),
    ('Group "PARs"', [101, 102, 103, 104]),
    ("Group Far away", [1]),
    ("201.2", ["201.2"]),
])
def test_selections(console, spec, fixtures):
    call(server.ma3_select, spec)
    r = call(server.ma3_get_selection)
    assert [f.get("fid") or f"{f['cell_of']}.{f['cell']}" for f in r["fixtures"]] == fixtures


@pytest.mark.parametrize("spec", [
    "1 ; Go+ Sequence 1", "1 At 100", "1, 2", "$x", "Sequence 1", "1 /nc", 'Group "x" ; ClearAll', "Lua", '"', "1 Thru 3 Delete",
    "1\nGo+ Sequence 1", "Group 1 At Preset 4.1", "Group $x", "Group x ; Go+ Sequence 1", "Group a/nc", 'Group "$x"', 'Group "a;b"',
])
def test_a_selection_can_not_run_anything_else(console, spec):
    e = error(server.ma3_select, spec)
    assert e.code == "bad_argument", str(e)
    assert console.commands == []


@pytest.mark.parametrize("spec", ["999", "Group 99", 'Group "Nobody"', "1 + 999"])
def test_a_selection_of_nothing_is_an_error(console, spec):
    assert error(server.ma3_select, spec).code == "not_found"


def test_setting_values(console):
    call(server.ma3_select, "Group 1 + Group 2")
    r = call(server.ma3_set_position, 20, 80)
    assert r["fixtures_set"] == 10  # the PARs have no pan and tilt
    assert console.agent.live[(1, "Pan")] == 20 and console.agent.live[(10, "Tilt")] == 80
    r = call(server.ma3_set_color, 100, 50, 0)
    assert console.agent.live[(3, "ColorRGB_G")] == 50
    assert "ma3_clear_programmer" in r["warnings"][0]


def test_selecting_after_values_were_set(console):
    """The console starts a new selection with every command as soon as values are active."""
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    assert call(server.ma3_select, "3 + 5 + 201.1 + Group 2")["count"] == 7
    call(server.ma3_set_attribute, "Dimmer", 20)
    assert console.agent.live == {(1, "Dimmer"): 50, **{(f, "Dimmer"): 20 for f in (3, 5, 101, 102, 103, 104)}}
    console.quirks.plus_replaces = True
    e = error(server.ma3_select, "6 + 7")
    assert e.code == "not_applied" and "Fixture 7" in str(e)


def test_a_selection_that_does_not_get_empty(console):
    """Otherwise the next values would go to more fixtures than those that were asked for."""
    call(server.ma3_select, "1 Thru 3")
    console.answer("^ClearSelection$", "OK")
    for spec in ("Clear", "5"):
        e = error(server.ma3_select, spec)
        assert e.code == "not_applied" and "the old selection is still there" in str(e)
    assert call(server.ma3_get_selection)["count"] == 3


def test_a_part_of_a_selection_that_adds_nothing(console):
    r = call(server.ma3_select, "Group 1 + Fixture 1 Thru 3")
    assert r["count"] == 10
    assert r["warnings"] == ["Fixture 1 Thru 3 added no fixtures to the selection. Either there are none, or they were selected already."]
    assert "warnings" not in call(server.ma3_select, "Group 1 + Group 2")
    console.answer(r"^\+ Group 2$", "OK")  # an empty group
    r = call(server.ma3_set_cue_values, "1 + Group 2", {"Dimmer": 20}, 20)
    assert r["cues"][0]["values"] == 1 and r["warnings"][0].startswith("Group 2 added no fixtures")


def test_setting_one_fixture(console):
    call(server.ma3_set_attribute_single, 7, "Dimmer", 33.3)
    assert console.agent.live == {(7, "Dimmer"): 33.3}
    r = call(server.ma3_get_fixture_value, 7, "Dimmer")
    assert (r["in_programmer"], r["value"], r["owner"]) == (True, 33.3, "ours")


def test_a_value_on_top_of_a_phaser(console):
    """The console puts the value into the first step of the phaser, so the fixture goes on moving."""
    console.add_preset("21.5", "Rainbow", {"ColorRGB_R": (0, 100)})
    call(server.ma3_command, "Fixture 201")
    call(server.ma3_command, "At Preset 21.5")
    e = error(server.ma3_set_attribute_single, 201, "ColorRGB_R", 40)
    assert (e.code, e.ran) == ("not_applied", "yes") and "phaser" in str(e)


@pytest.mark.parametrize("args, code", [
    (("Dimmer", 101), "bad_argument"), (("Dimmer", -1), "bad_argument"), (("Dimmer", float("nan")), "bad_argument"),
    (("Nope", 50), "not_found"), (('Dimmer" At 100 ; Go+', 50), "bad_argument"),
])
def test_bad_values(console, args, code):
    call(server.ma3_select, "1")
    assert error(server.ma3_set_attribute, *args).code == code
    assert console.agent.live == {}


def test_nothing_selected(console):
    assert error(server.ma3_set_attribute, "Dimmer", 50).code == "nothing_selected"
    call(server.ma3_select, "Group 2")
    e = error(server.ma3_set_attribute, "Pan", 50)
    assert e.code == "nothing_applied"


# ---- storing --------------------------------------------------------------------


def look(level=50, fixtures="1 Thru 3"):
    call(server.ma3_select, fixtures)
    call(server.ma3_set_attribute, "Dimmer", level)


def test_store(console):
    look()
    r = call(server.ma3_store_cue, 20, name="New", fade_in=2.5, fade_out=4, delay_in=1, sequence=1)
    cue = r["cue"], r["action"], r["values"], r["name"]
    assert cue == (20, "created", 3, "New")
    assert console.cue_values(1, 20) == {(f, "Dimmer"): 50 for f in (1, 2, 3)}
    assert console.sequence(1).cue(20).part(0).times == {"cueinfade": 2.5, "cueoutfade": 4, "cueindelay": 1}
    assert "ma3_clear_programmer" in " ".join(r["warnings"])


@pytest.mark.parametrize("mask", [64, 0])
def test_a_second_store_is_refused(console, mask):
    """After a store the values are not active any more. MA3 would say OK and write an empty cue."""
    console.quirks.phaser_mask = mask
    look()
    call(server.ma3_store_cue, 20)
    e = error(server.ma3_store_cue, 21)
    assert (e.code, e.ran) == ("programmer_empty", "no")
    assert "stored already" in str(e)
    assert console.sequence(1).cue(21) is None
    r = call(server.ma3_list_programmer_detailed)
    assert r["active"] == 0 and r["values"][0]["active"] is False


def test_a_value_that_was_changed_after_a_preset(console):
    """The programmer goes on showing the preset, but the cue does not hold that link."""
    call(server.ma3_command, "Fixture 1")
    call(server.ma3_command, "At Preset 4.1")
    call(server.ma3_set_attribute, "ColorRGB_G", 30)
    r = call(server.ma3_store_cue, 20)
    assert r["values"] == 3 and "preset" not in " ".join(r["warnings"])
    assert console.cue_links(1, 20) == {"4.1", ""}


def test_the_store_settings_of_the_user_do_not_matter(console):
    """Settings that people really have. Without the options of our Store they would decide what gets into the cue."""
    console.agent.profile.StorePreferences._props.update(storesource="Output", channelfilter="Active For Selected", cueonly="On")
    look(40, "1")
    look(60, "2")
    call(server.ma3_store_cue, 1, override=True)
    assert console.cue_values(1, 1) == {(f, "Dimmer"): {1: 40, 2: 60}.get(f, 80) for f in range(1, 11)}
    assert console.cue_links(1, 2) == {"4.1"}


def test_storing_an_empty_programmer_is_refused(console):
    e = error(server.ma3_store_cue, 20)
    assert (e.code, e.ran) == ("programmer_empty", "no")
    assert console.sent("^Store") == []


def test_storing_only_values_of_the_operator_is_refused(console):
    console.quirks.leak = "under"
    console.operator.cmd("Fixture 101 At 30")
    call(server.ma3_clear_programmer)
    e = error(server.ma3_store_cue, 20)
    assert (e.code, e.ran) == ("programmer_empty", "no")
    assert "another user" in str(e)


def test_an_overwrite_with_only_values_of_somebody_else(console):
    """Our programmer is empty, but the console shows a value that the operator just set. MA3 would empty the cue."""
    console.quirks.leak = "under"
    call(server.ma3_clear_programmer)
    console.operator.cmd("Fixture 101 At 30")
    before = state(console)
    e = error(server.ma3_store_cue, 3, overwrite=True, override=True)
    assert (e.code, e.ran) == ("programmer_empty", "no") and "none of the 1 visible values was set through this server" in str(e)
    assert state(console) == before


@pytest.mark.parametrize("cue, overwrite", [(3, True), (3, False), (21, False)])
def test_a_second_store_while_somebody_else_has_values(console, cue, overwrite):
    """The value of the operator is active, but ours are not any more, and only ours would be stored."""
    console.quirks.leak = "under"
    look()
    call(server.ma3_store_cue, 20)
    console.operator.cmd("Fixture 101 At 30")
    before = state(console)
    e = error(server.ma3_store_cue, cue, overwrite=overwrite, override=True)
    assert (e.code, e.ran) == ("programmer_empty", "no") and "your 3 values were stored already" in str(e)
    assert state(console) == before


def test_somebody_switches_to_preview_right_before_the_store(console):
    """The programmer is empty there, so this overwrite would empty the cue."""
    look()
    before = state(console)
    console.after("^Copy", lambda: console.agent.cmd("Preview On"))
    e = error(server.ma3_store_cue, 3, overwrite=True, override=True)
    assert (e.code, e.ran) == ("in_preview", "no")
    assert state(console) == before and console.sent("^Store Sequence 1 ") == []


def test_a_store_that_saves_nothing_is_reported(console):
    console.quirks.store_nothing = True
    look()
    e = error(server.ma3_store_cue, 20, name="Empty")
    assert (e.code, e.ran) == ("stored_empty", "yes")
    assert "holds no values" in str(e)
    call(server.ma3_undo_change, e.change_id)
    assert console.sequence(1).cue(20) is None


def test_a_store_with_values_of_the_operator_is_reported(console):
    console.quirks.store_foreign = True
    console.operator.cmd("Fixture 101 At 30")
    look()
    e = error(server.ma3_store_cue, 20)
    assert e.code == "stored_wrong"
    assert "1 values are in it that do not belong to this edit" in str(e)


def test_visible_values_of_the_operator_do_not_disturb_a_store(console):
    console.quirks.leak = "under"
    console.operator.cmd("Fixture 101 At 30")
    look()
    r = call(server.ma3_store_cue, 20)
    assert r["values"] == 3 and r["not_stored"] == 1
    assert console.cue_values(1, 20) == {(f, "Dimmer"): 50 for f in (1, 2, 3)}


def test_when_the_console_does_not_hand_out_values_it_says_so(console):
    look()
    console.quirks.values_unreadable = True
    r = call(server.ma3_store_cue, 20)
    assert "could not be checked" in " ".join(r["warnings"])


def test_zero_is_a_time(console):
    """fade_in=0 was ignored before."""
    look()
    call(server.ma3_get_cue_values, 1)
    call(server.ma3_store_cue, 1, fade_in=0, merge=True)
    assert console.sequence(1).cue(1).part(0).times["cueinfade"] == 0
    r = call(server.ma3_set_cue_timing, 2, fade_in=0, override=True)
    assert r["fade_in"] == 0 and console.sequence(1).cue(2).part(0).times["cueinfade"] == 0


def test_times_that_are_not_given_are_not_changed(console):
    look()
    call(server.ma3_store_cue, 1, merge=True, override=True)
    assert console.sequence(1).cue(1).part(0).times == {"cueinfade": 3}


@pytest.mark.parametrize("name, kept", [
    ('50% "Blackout"', "50% Blackout"), ("%s %d 100%", "%s %d 100%"), ("Für Åsa à Ölands", "Für Åsa à Ölands"),
    ("Voilà", "Voilà"), ("Å", "Å"), ("日本", "日本"), ("a;b", "ab"), ("x\ny", "x y"),
])
def test_names(console, name, kept):
    look()
    r = call(server.ma3_store_cue, 20, name=name)
    assert r["name"] == kept
    assert console.sequence(1).cue(20).name == kept
    assert console.sent('Property "Name"') == [f'Set Sequence 1 Cue 20 Part 0 Property "Name" "{kept}"']
    assert call(server.ma3_get_cue_contents, 20)["name"] == kept
    assert change_log(console)[-1]["targets"][0]["after"]["props"]["name"] == kept


def test_merge_and_overwrite(console):
    look(40, "1 Thru 2")
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_store_cue, 3, merge=True)
    assert r["action"] == "merged"
    assert console.cue_values(1, 3)[(1, "Dimmer")] == 40 and console.cue_values(1, 3)[(3, "Dimmer")] == 100
    look(60, "1 Thru 2")
    r = call(server.ma3_store_cue, 3, overwrite=True)
    assert r["action"] == "overwritten"
    assert console.cue_values(1, 3) == {(1, "Dimmer"): 60, (2, "Dimmer"): 60}


def test_without_a_mode_an_existing_cue_is_merged(console):
    look(40, "1")
    assert call(server.ma3_store_cue, 3, override=True)["action"] == "merged"
    assert len(console.cue_values(1, 3)) == 10


def test_merge_and_overwrite_together_make_no_sense(console):
    e = error(server.ma3_store_cue, 3, merge=True, overwrite=True)
    assert (e.code, e.ran) == ("bad_argument", "no")


@pytest.mark.parametrize("duplicates", [False, True])
def test_store_a_part(console, duplicates):
    """MA3 takes the values out of the other parts of the cue, unless the cue allows duplicates."""
    console.sequence(1).cue(3).allow_duplicates = duplicates
    look(40, "1 Thru 2")
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_store_cue_part, 3, 1, name="Slow", fade_in=8)
    assert (r["part"], r["name"], r["action"], r["values"]) == (1, "Slow", "part added", 2)
    assert console.cue_values(1, 3, 1) == {(1, "Dimmer"): 40, (2, "Dimmer"): 40}
    assert console.sequence(1).cue(3).name == "Chorus"
    assert console.sequence(1).cue(3).part(1).times == {"cueinfade": 8}
    assert len(console.cue_values(1, 3)) == (10 if duplicates else 8)
    assert ("MA3 took 2 values out of other parts of cue 3" in " ".join(r["warnings"])) is not duplicates


def test_store_in_a_new_sequence(console):
    look()
    r = call(server.ma3_store_cue, 1, sequence=77)
    assert (r["sequence"], r["new_sequence"]) == (77, True)
    assert len(console.cue_values(77, 1)) == 3


def test_the_selected_sequence_is_named_in_the_result(console):
    look()
    r = call(server.ma3_store_cue, 20)
    assert (r["sequence"], r["sequence_name"], r["selected_sequence"]) == (1, "Main", True)


def test_no_sequence_selected(console):
    look()
    console.agent.profile.selected_sequence = None
    assert error(server.ma3_store_cue, 20).code == "no_sequence"


def test_the_look_preference_would_store_other_fixtures_too(console):
    look()
    console.agent.profile.StorePreferences._props["storelook"] = "Yes"
    e = error(server.ma3_store_cue, 20)
    assert (e.code, e.ran) == ("store_settings", "no")


def test_a_locked_sequence(console):
    look()
    console.sequence(1)._locked = True
    for e in (error(server.ma3_store_cue, 20), error(server.ma3_set_cue_timing, 1, fade_in=1, override=True), error(server.ma3_delete_cue, 1, override=True)):
        assert (e.code, e.ran) == ("object_locked", "no")


def test_a_store_that_the_console_refuses(console):
    look()
    console.answer("^Store", "Cannot Create Object")
    e = error(server.ma3_store_cue, 20)
    assert e.code == "ma3_refused"
    assert "Cannot Create Object" in str(e)


def test_dry_run_of_a_store(console):
    look()
    r = call(server.ma3_store_cue, 3, overwrite=True, dry_run=True)
    assert (r["dry_run"], r["exists"], r["values"], r["removes"]) == (True, True, 3, 7)
    assert "not read" in r["would_stop"]
    assert console.sent("^Store") == [] and change_log(console) == []


def test_live_tools_do_nothing_in_preview(console):
    console.agent.cmd("Preview On")
    for e in (error(server.ma3_select, "1"), error(server.ma3_set_attribute, "Dimmer", 1), error(server.ma3_store_cue, 20),
              error(server.ma3_clear_programmer), error(server.ma3_command, "At 50")):
        assert (e.code, e.ran) == ("in_preview", "no")
