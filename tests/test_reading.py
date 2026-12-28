"""Tools that only read."""

import pytest
from conftest import call, error, play
from fake_ma3 import Value

from ma3_mcp import server

RED = {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0}


@pytest.fixture(autouse=True)
def nothing_is_sent(console):
    """Reading never runs a command at the console."""
    yield
    assert console.sent() == []


# ---- who and what --------------------------------------------------------------------------


def test_whoami(console):
    r = call(server.ma3_whoami)
    assert {k: r[k] for k in ("user", "profile", "station", "session", "showfile", "environment", "mode")} == {
        "user": "MCP", "profile": "MCP", "station": "FOH-2", "session": "Tour", "showfile": "tour_2026", "environment": "Normal", "mode": "program"}
    assert {"name": "LD", "profile": "LD"} in r["users"]
    assert r["profile_shared_with"] == [] and r["unavailable"] == []


def test_whoami_names_what_the_console_does_not_tell(console):
    del console.socket._props["session"]
    r = call(server.ma3_whoami)
    assert r["unavailable"] == ["session"] and "session" not in r


def test_whoami_does_not_guess_who_shares_the_profile(console):
    console.lua.globals()["CurrentProfile"] = None
    r = call(server.ma3_whoami)
    assert r["unavailable"] == ["profile", "profile_shared_with"] and "profile_shared_with" not in r


def test_status(console):
    r = call(server.ma3_status)
    assert (r["connected"], r["mode"], r["showfile"], r["environment"]) == (True, "program", "tour_2026", "Normal")
    assert "needs_recovery" not in r and "last_change" not in r


# ---- patch ------------------------------------------------------------------------------------


def test_fixtures(console):
    r = call(server.ma3_list_fixtures)
    assert r["total_count"] == 15
    assert r["fixtures"][0] == {"fid": 1, "name": "Spot 1", "patch": "1.001"}
    assert r["fixtures"][-1] == {"fid": 201, "name": "Bar 201", "patch": "1.201", "cells": 4}


def test_attributes(console):
    r = call(server.ma3_list_attributes, 1)
    assert [a["name"] for a in r["attributes"]] == ["Dimmer", "Pan", "Tilt", "ColorRGB_R", "ColorRGB_G", "ColorRGB_B", "Zoom"]
    r = call(server.ma3_list_attributes, 201)
    assert r["attributes"][1] == {"name": "ColorRGB_R", "cells": 4}
    # The fixture ID is not the place in the patch: 101 is the eleventh fixture.
    assert [a["name"] for a in call(server.ma3_list_attributes, 101)["attributes"]] == ["Dimmer"]


def test_one_fixture(console):
    play(console, "Goto Sequence 1 Cue 1")
    r = call(server.ma3_get_fixture_status, 2)
    assert (r["name"], r["selected"], r["in_programmer"]) == ("Spot 2", False, False)
    assert r["output_values"]["Dimmer"] == 80 and "warnings" not in r
    r = call(server.ma3_get_attribute, 2, "Dimmer")
    assert (r["dmx_output_percent"], r["in_programmer"]) == (80, False)
    assert call(server.ma3_get_fixture_value, 2, "Dimmer") == {"fixture": 2, "attribute": "Dimmer", "in_programmer": False}


def test_a_fixture_that_the_operator_works_with(console):
    console.operator.cmd("Fixture 2 At 55")
    r = call(server.ma3_get_fixture_status, 2)
    assert (r["selected"], r["in_programmer"], r["programmer_values"]) == (False, True, {"Dimmer": 55})
    assert r["output_values"]["Dimmer"] == 55 and r["warnings"] == ["Some of the programmer values belong to another user: LD."]
    r = call(server.ma3_get_attribute, 2, "Dimmer")
    assert (r["dmx_output_percent"], r["in_programmer"]) == (55, True)
    r = call(server.ma3_get_fixture_value, 2, "Dimmer")
    assert (r["in_programmer"], r["value"], r["owner"], r["user"]) == (True, 55, "not ours", "LD")


@pytest.mark.parametrize("tool, args", [
    (server.ma3_list_attributes, (11,)), (server.ma3_get_fixture_status, (11,)), (server.ma3_get_attribute, (11, "Dimmer")),
    (server.ma3_get_attribute, (101, "Pan")), (server.ma3_get_fixture_value, (1, "Nope")), (server.ma3_get_fixture_value, (101, "Pan")),
])
def test_what_does_not_exist_is_an_error(console, tool, args):
    assert error(tool, *args).code == "not_found"


def test_groups(console):
    """Group 40 comes after a gap of more than ten numbers. The old search stopped there."""
    r = call(server.ma3_list_groups)
    assert r["groups"] == [{"no": 1, "name": "Spots"}, {"no": 2, "name": "PARs"}, {"no": 3, "name": "Bars"}, {"no": 40, "name": "Far away"}]


# ---- presets ---------------------------------------------------------------------------------------


def test_presets(console):
    r = call(server.ma3_list_presets)
    assert [p["preset"] for p in r["presets"]] == ["1.1", "2.1", "4.1", "4.2", "21.1"]
    for pool in ("4", "color", "Color"):
        assert [p["name"] for p in call(server.ma3_list_presets, pool)["presets"]] == ["Red", "Blue"]


def test_where_a_preset_is_used(console):
    red = console._find("Preset 4.1")
    console.sequence(5).cue(1).part(0).values[console.ui(3, "ColorRGB_R")] = Value(100, red, False)
    r = call(server.ma3_get_preset_usage, "Red")
    assert r["used_in"] == [
        {"sequence": 1, "sequence_name": "Main", "cue": 2, "part": 0, "cue_name": "Verse", "fixtures": "1 Thru 10", "values": 30},
        {"sequence": 5, "sequence_name": "Busking", "cue": 1, "part": 0, "cue_name": "Front", "fixtures": "3", "values": 1}]
    assert [u["sequence"] for u in call(server.ma3_get_preset_usage, "4.1", sequence=0)["used_in"]] == [1]
    assert call(server.ma3_get_preset_usage, "4.2")["used_in"] == []
    assert error(server.ma3_get_preset_usage, "4.9").code == "not_found"


@pytest.fixture
def phaser(console):
    """Sequence 5 has a phaser that goes from preset to preset, and one with a relative preset on top of a value."""
    red, blue = console._find("Preset 4.1"), console._find("Preset 4.2")
    wobble = console.add_preset("21.7", "Wobble", {"Tilt relative": 12})
    values = console.sequence(5).cue(1).part(0).values
    values[console.ui(3, "ColorRGB_R")] = Value(100, None, False, (100, 0), step_presets=(red, blue))
    values[console.ui(4, "Tilt")] = Value(50, console._find("Preset 2.1"), False)
    values[console.ui(4, "Tilt relative")] = Value(12, wobble, False)
    return console


def test_a_preset_inside_of_a_phaser_is_used_too(phaser):
    """Deleting it would break the phaser, so it must not look unused."""
    for preset, fixtures in (("4.1", "3"), ("4.2", "3"), ("21.7", "4"), ("2.1", "4")):
        used = call(server.ma3_get_preset_usage, preset, sequence=5)["used_in"]
        assert [(u["cue"], u["fixtures"], u["values"]) for u in used] == [(1, fixtures, 1)], preset


def test_values_show_every_preset(phaser):
    looks = {v["fixtures"]: v for v in call(server.ma3_get_cue_values, 1, sequence=5)["parts"][0]["values"]}
    assert looks["3"]["attributes"]["ColorRGB_R"] == {"steps": [{"value": 100, "preset": "4.1 Red"}, {"value": 0, "preset": "4.2 Blue"}]}
    assert (looks["4"]["preset"], looks["4"]["relative_preset"]) == ("2.1 Center", "21.7 Wobble")
    assert looks["4"]["attributes"] == {"Tilt": {"value": 50, "relative": 12}}


# ---- cues ---------------------------------------------------------------------------------------------


def test_values_of_a_cue(console):
    r = call(server.ma3_get_cue_values, 2)
    assert (r["sequence"], r["sequence_name"], r["cue"], r["name"], r["value_count"]) == (1, "Main", 2, "Verse", 30)
    assert r["parts"] == [{"part": 0, "readable": True, "values": [{"fixtures": "1 Thru 10", "preset": "4.1 Red", "attributes": RED}]}]


def test_values_of_a_cue_with_different_looks(console):
    cue = console.sequence(1).cue(3)
    cue.part(0).values[console.ui(4, "Dimmer")] = Value(20, None, False)
    cue.add_part(1).values = {console.ui("201.2", "ColorRGB_R"): Value(12.345, None, False)}
    r = call(server.ma3_get_cue_values, 3)
    assert r["parts"][0]["values"] == [{"fixtures": "1 Thru 3 + 5 Thru 10", "attributes": {"Dimmer": 100}}, {"fixtures": "4", "attributes": {"Dimmer": 20}}]
    assert r["parts"][1]["values"] == [{"fixtures": "201.2", "attributes": {"ColorRGB_R": 12.35}}]
    r = call(server.ma3_get_cue_values, 3, part=1)
    assert [p["part"] for p in r["parts"]] == [1]
    assert error(server.ma3_get_cue_values, 3, part=5).code == "not_found"


def test_tracked_values(console):
    r = call(server.ma3_get_cue_values, 3, tracked=True)
    assert r["tracked_values"] == [{"fixtures": "1 Thru 10", "preset": "4.1 Red", "from_cue": 2, "attributes": RED}]
    r = call(server.ma3_get_cue_values, 4.5, tracked=True)
    assert [(v["from_cue"], v["fixtures"]) for v in r["tracked_values"]] == [(3, "1 Thru 10"), (2, "1 Thru 10")]
    assert r["parts"][0]["values"] == [{"fixtures": "1", "attributes": {"Pan": 10}}]


def test_where_tracking_ends(console):
    main = console.sequence(1)
    main.cue(3).release = True
    r = call(server.ma3_get_cue_values, 4.5, tracked=True)
    assert [(v["from_cue"], v["fixtures"]) for v in r["tracked_values"]] == [(3, "1 Thru 10")]
    main.cue(3).release = False
    main.tracking = "No"
    assert call(server.ma3_get_cue_values, 4.5, tracked=True)["tracked_values"] == []


@pytest.mark.parametrize("distance, tracks", [("2", False), ("3", False), ("4.5", True), ("Δ+1", False), ("Δ+2.5", True)])
def test_tracking_distance(console, distance, tracks):
    """"3" means up to cue 3, and "Δ+1" one more than its own number."""
    console.sequence(1).cue(2).part(0).tracking_distance = distance
    r = call(server.ma3_get_cue_values, 4.5, tracked=True)
    assert any(look["from_cue"] == 2 for look in r["tracked_values"]) is tracks and "warnings" not in r
    assert call(server.ma3_get_cue_contents, 2)["tracking_distance"] == distance.replace("Δ", "Δ ")


def test_the_value_before_comes_back_after_the_tracking_distance(console):
    console.sequence(1).cue(3).part(0).tracking_distance = "3"
    looks = call(server.ma3_get_cue_values, 4.5, tracked=True)["tracked_values"]
    assert {"fixtures": "1 Thru 10", "from_cue": 1, "attributes": {"Dimmer": 80}} in looks


def test_a_tracking_distance_that_makes_no_sense(console):
    console.sequence(1).cue(2).part(0).tracking_distance = "Auto"
    r = call(server.ma3_get_cue_values, 4.5, tracked=True)
    assert "Cue 2 has a tracking distance that I cannot read" in r["warnings"][0]
    assert any(look["from_cue"] == 2 for look in r["tracked_values"])
    assert "warnings" not in call(server.ma3_get_cue_values, 2, tracked=True)


def test_values_from_a_recipe_and_phasers(console):
    values = console.sequence(1).cue(3).part(0).values
    for fid in range(1, 11):
        values[console.ui(fid, "Dimmer")] = Value(100, console._find("Preset 1.1"), False, cooked=True)
    values[console.ui(2, "Zoom")] = Value(10, None, False, (10, 90))
    r = call(server.ma3_get_cue_values, 3)
    assert r["parts"][0]["values"] == [
        {"fixtures": "1 Thru 10", "preset": "1.1 Half", "recipe": True, "attributes": {"Dimmer": 100}},
        {"fixtures": "2", "attributes": {"Zoom": {"steps": [{"value": 10}, {"value": 90}]}}}]


def test_values_that_the_console_does_not_hand_out(console):
    console.quirks.values_unreadable = True
    r = call(server.ma3_get_cue_values, 2)
    assert r["parts"][0]["readable"] is False
    assert "does not hand them out" in r["warnings"][0]


def test_a_cue_that_cannot_be_read_makes_tracking_uncertain(console):
    """What it holds is not known, so nobody can say what tracks through it."""
    real = console._preset_data
    hidden = console.sequence(1).cue(2).part(0)
    console.lua.globals()["GetPresetData"] = lambda h, *args: None if h is hidden else real(h, *args)
    r = call(server.ma3_get_cue_values, 3, tracked=True)
    assert "Cue 2 holds values that the console does not hand out" in r["warnings"][0]
    assert [v["from_cue"] for v in r["tracked_values"]] == []
    r = call(server.ma3_get_cue_contents, 2)
    assert "does not hand them out" in r["note"]


def test_contents_of_a_cue(console):
    r = call(server.ma3_get_cue_contents, 2)
    assert (r["name"], r["fade_in"], r["fade_out"], r["value_count"], r["trigger_type"], r["has_parts"]) == ("Verse", 2, 5, 30, "Go", False)
    console.sequence(1).cue(2).add_part(1).times = {"cueinfade": 9}
    r = call(server.ma3_get_cue_contents, 2)
    assert r["part_count"] == 2 and r["parts"][1]["fade_in"] == 9
    assert call(server.ma3_get_cue_contents, 2, part=1)["fade_in"] == 9


def test_what_ends_the_tracking_is_shown(console):
    main = console.sequence(1)
    r = call(server.ma3_get_sequence_overview)
    # Cue 1 only releases because it is the first one. That is the normal case.
    assert "release" not in str(r) and "tracking" not in r
    main.cue(3).release, main.cue(3).breaks, main.cue(3).asserts = True, console.everything, "X-Assert"
    main.tracking = "No"
    r = call(server.ma3_get_sequence_overview)
    assert [c.get("release") for c in r["cues"]] == [None, None, "Yes", None] and r["tracking"] is False
    r = call(server.ma3_get_cue_contents, 3)
    assert (r["release"], r["break"], r["assert"]) == ("Yes", "Filter 1 'All'", "X-Assert")


def test_a_cue_without_values(console):
    console.sequence(1).add_cue(7, {}, "Marker")
    assert "no values of its own" in call(server.ma3_get_cue_contents, 7)["note"]
    assert call(server.ma3_get_cue_values, 7)["parts"][0]["values"] == []


def test_the_selected_sequence_is_the_default(console):
    """Before, storing used the selected sequence, but reading back used sequence 1."""
    console.agent.profile.selected_sequence = console.sequence(5)
    for r in (call(server.ma3_get_cue_values, 1), call(server.ma3_get_cue_contents, 1), call(server.ma3_get_sequence_overview),
              call(server.ma3_get_sequence_status), call(server.ma3_get_current_cue)):
        assert (r["sequence"], r["sequence_name"]) == (5, "Busking")


# ---- sequences --------------------------------------------------------------------------------------------


def test_overview(console):
    r = call(server.ma3_get_sequence_overview)
    assert (r["sequence"], r["cue_count"], r["shown"], r["is_playing"]) == (1, 4, 4, False)
    assert r["cues"][0] == {"cue": 1, "name": "Intro", "trigger": "Go", "fade_in": 3, "has_values": True}
    assert [c["cue"] for c in r["cues"]] == [1, 2, 3, 4.5]


@pytest.mark.parametrize("range_, cues", [
    ({"from_cue": 2}, [2, 3, 4.5]), ({"to_cue": 2}, [1, 2]), ({"from_cue": 2, "to_cue": 3}, [2, 3]), ({"from_cue": 4, "to_cue": 5}, [4.5]),
    ({"from_cue": 4.5, "to_cue": 4.5}, [4.5]), ({"from_cue": 50}, []),
])
def test_overview_of_a_range(console, range_, cues):
    r = call(server.ma3_get_sequence_overview, 1, **range_)
    assert [c["cue"] for c in r["cues"]] == cues
    assert (r["cue_count"], r["shown"]) == (4, len(cues))


def test_overview_of_a_range_that_makes_no_sense(console):
    assert error(server.ma3_get_sequence_overview, 1, from_cue=3, to_cue=2).code == "bad_argument"


def test_sequence_that_does_not_exist(console):
    assert error(server.ma3_get_sequence_overview, 99).code == "not_found"


# ---- objects -----------------------------------------------------------------------------------------------


def test_objects(console):
    assert call(server.ma3_query, "Sequence 1") == {"name": "Main", "addr": "1.6.1", "child_count": 6, "class": "Sequence"}
    r = call(server.ma3_list_children, "Sequence 1")
    assert [(c["no"], c["name"]) for c in r["children"][2:]] == [(1, "Intro"), (2, "Verse"), (3, "Chorus"), (4.5, "Bridge")]
    assert call(server.ma3_get_property, "Sequence 1 Cue 1", "CueInFade") == {
        "address": "Sequence 1 Cue 1", "from": "Part 0", "property": "CueInFade", "value": "3.00"}
    r = call(server.ma3_get_all_properties, "Sequence 1 Cue 1")
    assert r["properties"]["TRIGTYPE"] == "Go" and r["part_0"]["CUEINFADE"] == "3.00"
    assert error(server.ma3_query, "Sequence 99").code == "not_found"
    assert error(server.ma3_get_property, "Sequence 1", "Nope").code == "not_found"


@pytest.mark.parametrize("address", [
    "Page 1 Thru 3", "Executor 1 thru 5", "Page 1 + 2", "Sequence *", "", "Page 1.101 THRU 1.201", "Page 1.201 T 205", "Page 1.201 th 205",
    "Executor 201 Thr 205", "Page 1.201T205", "Page 1.201 - 1.205", "Page 1.201, 1.205", "Page 1 ; Go+", "Page 1.201\tThru 205", 'Page "A" T "B"',
])
def test_ranges_can_hang_the_console(console, address):
    """ObjectList on a range of pages or executors hangs onPC 2.5.1 for good. Thru has short forms."""
    for tool in (server.ma3_query, server.ma3_list_children, server.ma3_get_all_properties):
        assert error(tool, address).code == "bad_argument"


def test_names_in_quotes_can_contain_anything(console):
    console.sequence(5).name = "Thru + T"
    assert call(server.ma3_query, 'Sequence "Thru + T"')["class"] == "Sequence"
    assert call(server.ma3_query, "Sequence 'Thru + T'")["class"] == "Sequence"


# ---- big shows ----------------------------------------------------------------------------------------------


def test_a_big_show_does_not_block_the_console(console):
    """The plugin hands back control after a limited amount of work."""
    for fid in range(1000, 1600):
        console.add_fixture(fid)
    r = call(server.ma3_list_programmer)
    assert r["channels_scanned"] > 4000
    assert 0 < console.most_reads <= 1000


def test_a_slow_console_gets_its_frames_too(console):
    """What counts is the time: the picture on the desk should not stop for longer than a frame or two."""
    console.seconds_per_read = 0.002
    call(server.ma3_list_programmer)
    assert 0.008 <= console.longest_frame < 0.012
